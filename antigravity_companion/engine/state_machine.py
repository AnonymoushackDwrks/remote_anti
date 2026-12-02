"""Deterministic per-conversation state reconciliation engine (Layer B).

Implements all 14 ConversationState values, StateConfidence levels,
turn-anchored deterministic event IDs, raw hook duplicate suppression,
startup baseline discovery, and all 14 Phase 0 critical rules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import time
from typing import Any

from antigravity_companion.adapter.antigravity_adapter import (
    AdapterScanBatch,
    ConversationDetailSnapshot,
    ConversationSummaryCandidate,
)
from antigravity_companion.adapter.paths import extract_workspace_name, normalize_workspace_uri
from antigravity_companion.models import (
    ACTIVE_STATES,
    AgentPlatform,
    ChecklistCounts,
    ConversationState,
    NormalizedEvent,
    StateConfidence,
    TrackedConversation,
    normalize_rfc3339_utc,
    parse_timestamp_utc,
    utc_now_iso,
)

TERMINAL_OUTCOME_STATES = frozenset(
    {
        ConversationState.RESPONSE_COMPLETED,
        ConversationState.TASK_COMPLETED,
        ConversationState.CANCELLED,
        ConversationState.ERROR,
    }
)


def _sha256_short(text: str, length: int = 24) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:length]


def _canonical_payload_hash(payload: dict[str, Any]) -> str:
    filtered = {
        k: v
        for k, v in payload.items()
        if k not in ("epoch_ms", "ts_utc", "ts_local", "pid", "ppid")
    }
    serialized = json.dumps(filtered, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8", errors="replace")).hexdigest()[:16]


def _extract_preview_title(payload: dict[str, Any]) -> str | None:
    raw = payload.get("lastUserInput")
    if isinstance(raw, dict) and raw.get("preview"):
        text = str(raw["preview"]).strip()
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        return None
    if not text:
        return None
    first_line = text.splitlines()[0].strip()
    return first_line[:80] if len(first_line) > 80 else first_line


def _compute_elapsed(start_time: str | None, end_time: str | None) -> float | None:
    s = parse_timestamp_utc(start_time)
    e = parse_timestamp_utc(end_time)
    if s is None or e is None:
        return None
    diff = (e - s).total_seconds()
    return round(max(0.0, diff), 3)


@dataclass(slots=True)
class ConversationContext:
    conversation: TrackedConversation
    turn_start_step_count: int = 0
    turn_start_time: str | None = None
    last_user_input_time: str | None = None
    background_active: bool = False
    saw_stop_in_turn: bool = False
    last_hook_dedup: dict[str, tuple[str, str]] = field(default_factory=dict)
    last_hook_epoch: float = 0.0
    step_count_at_last_hook: int = 0
    last_step_progress_monotonic: float = field(default_factory=time.monotonic)
    last_observed_step_count: int = 0
    last_observed_transcript_step: int | None = None
    last_summary_sig: tuple[Any, ...] | None = None
    pending_pretool_name: str | None = None
    pending_pretool_monotonic: float | None = None
    last_planner_has_artifact_write: bool = False
    last_planner_has_content: bool = False
    last_planner_tool_names: list[str] = field(default_factory=list)
    last_planner_status: str | None = None
    last_planner_step_index: int | None = None
    turn_planner_cleared: bool = False


@dataclass(slots=True)
class ReconciliationOutcome:
    conversation: TrackedConversation
    previous: TrackedConversation | None
    events: list[NormalizedEvent] = field(default_factory=list)
    state_changed: bool = False
    suppress_notifications: bool = False


class StateMachine:
    """Isolated per-conversation state reconciliation engine."""

    def __init__(
        self,
        *,
        approval_stall_sec: float = 15.0,
        hook_grace_sec: float = 3.0,
        service_start_utc: str | None = None,
    ) -> None:
        self.approval_stall_sec = approval_stall_sec
        self.hook_grace_sec = hook_grace_sec
        self.service_start_utc = service_start_utc or utc_now_iso()
        self.contexts: dict[str, ConversationContext] = {}

    def restore_conversations(self, persisted: list[TrackedConversation]) -> None:
        for conv in persisted:
            ctx = ConversationContext(
                conversation=conv,
                turn_start_time=conv.start_time,
                background_active=(conv.background_task_status == "running"),
                saw_stop_in_turn=(conv.state in TERMINAL_OUTCOME_STATES),
            )
            self.contexts[conv.conversation_id] = ctx

    def _get_or_create_context(
        self,
        cid: str,
        *,
        workspace_uri: str = "",
        workspace_name: str = "unknown",
        agent_platform: AgentPlatform = AgentPlatform.UNKNOWN,
        app_data_dir: str = "antigravity",
        title: str = "Untitled conversation",
    ) -> tuple[ConversationContext, TrackedConversation | None]:
        existing = self.contexts.get(cid)
        if existing is not None:
            prev_copy = TrackedConversation.from_dict(existing.conversation.to_dict())
            return existing, prev_copy

        conv = TrackedConversation(
            conversation_id=cid,
            title=title or "Untitled conversation",
            workspace_name=workspace_name or "unknown",
            workspace_uri=workspace_uri,
            agent_platform=agent_platform,
            app_data_dir=app_data_dir,
            state=ConversationState.UNKNOWN,
            state_confidence=StateConfidence.UNCERTAIN,
            state_reason="newly discovered",
        )
        ctx = ConversationContext(conversation=conv)
        self.contexts[cid] = ctx
        return ctx, None

    def preload_transcript_metadata(
        self,
        cid: str,
        *,
        checklist: ChecklistCounts | None = None,
        model_name: str | None = None,
        step_count: int | None = None,
    ) -> None:
        """Update non-state transcript metadata (e.g. update_steps checklist) prior to hook processing."""
        ctx, _ = self._get_or_create_context(cid)
        if checklist is not None:
            ctx.conversation.checklist_counts = checklist
        if model_name:
            ctx.conversation.model_name = model_name
        if step_count is not None and step_count > ctx.last_observed_step_count:
            ctx.last_observed_step_count = step_count

    # ------------------------------------------------------------------
    # Hook Processing
    # ------------------------------------------------------------------

    def process_hook_record(
        self,
        record: dict[str, Any],
        *,
        agent_platform: AgentPlatform = AgentPlatform.UNKNOWN,
        app_data_dir: str = "antigravity",
        now_monotonic: float | None = None,
    ) -> ReconciliationOutcome | None:
        mono_now = now_monotonic if now_monotonic is not None else time.monotonic()
        payload = record.get("payload")
        if not isinstance(payload, dict):
            payload = {}

        cid = str(record.get("conversation_id") or payload.get("conversationId") or "").strip()
        if not cid:
            return None

        hook_event = str(record.get("hook_event") or payload.get("hookEventName") or "Unknown")
        occurred_at = normalize_rfc3339_utc(record.get("ts_utc"))

        ws_candidates = payload.get("workspacePaths")
        raw_ws = ""
        if isinstance(ws_candidates, list) and ws_candidates:
            raw_ws = str(ws_candidates[0])
        elif payload.get("cwd"):
            raw_ws = str(payload.get("cwd"))
        ws_uri = normalize_workspace_uri(raw_ws)
        ws_name = extract_workspace_name(ws_uri) if ws_uri else "unknown"

        title_hint = _extract_preview_title(payload) or "Untitled conversation"
        ctx, prev_copy = self._get_or_create_context(
            cid,
            workspace_uri=ws_uri,
            workspace_name=ws_name,
            agent_platform=agent_platform,
            app_data_dir=app_data_dir,
            title=title_hint,
        )
        conv = ctx.conversation
        conv.is_historical_baseline = False
        if ws_uri:
            conv.workspace_uri = ws_uri
            conv.workspace_name = ws_name
        if agent_platform != AgentPlatform.UNKNOWN:
            conv.agent_platform = agent_platform
        if app_data_dir:
            conv.app_data_dir = app_data_dir
        if conv.title == "Untitled conversation" and title_hint != "Untitled conversation":
            conv.title = title_hint
        if payload.get("modelName"):
            conv.model_name = str(payload["modelName"])

        # Determine turn_anchor cleanly (handles executionNum/invocationNum=0 reset across turns)
        turn_anchor = self._resolve_hook_turn_anchor(ctx, hook_event, payload)
        payload_hash = _canonical_payload_hash(payload)

        # Raw hook duplicate suppression inside same turn_anchor
        if ctx.last_hook_dedup.get(hook_event) == (turn_anchor, payload_hash):
            return ReconciliationOutcome(
                conversation=conv,
                previous=prev_copy,
                events=[],
                state_changed=False,
                suppress_notifications=True,
            )
        ctx.last_hook_dedup[hook_event] = (turn_anchor, payload_hash)
        ctx.last_hook_epoch = time.time()
        ctx.step_count_at_last_hook = ctx.last_observed_step_count

        inv_or_exec = payload.get("invocationNum")
        if inv_or_exec is None:
            inv_or_exec = payload.get("executionNum")
        if inv_or_exec is None:
            inv_or_exec = ""
        step_idx = payload.get("stepIdx")
        step_idx_str = str(step_idx) if step_idx is not None else ""

        event_id = _sha256_short(
            f"hook|{cid}|{hook_event}|{turn_anchor}|{inv_or_exec}|{step_idx_str}|{payload_hash}"
        )

        # Update state & build normalized events
        events: list[NormalizedEvent] = []
        parse_error = record.get("parse_error")
        if parse_error:
            ev = NormalizedEvent(
                event_id=event_id,
                source="hook",
                event_type="hook_malformed_payload",
                conversation_id=cid,
                workspace_name=conv.workspace_name,
                workspace_uri=conv.workspace_uri,
                agent_platform=conv.agent_platform.value,
                occurred_at=occurred_at,
                turn_anchor=turn_anchor,
                sequence_key=f"{hook_event}:{turn_anchor}",
                payload_summary={"hook_event": hook_event, "parse_error": str(parse_error)[:120]},
            )
            conv.latest_event_id = ev.event_id
            conv.latest_event_type = ev.event_type
            conv.updated_at = utc_now_iso()
            return ReconciliationOutcome(
                conversation=conv,
                previous=prev_copy,
                events=[ev],
                state_changed=False,
                suppress_notifications=True,
            )

        conv.last_activity_time = occurred_at

        if hook_event == "SessionStart":
            ctx.turn_start_time = occurred_at
            ctx.saw_stop_in_turn = False
            ctx.background_active = False
            ctx.last_hook_dedup.clear()
            ctx.last_hook_dedup[hook_event] = (turn_anchor, payload_hash)
            ctx.last_step_progress_monotonic = mono_now
            self._clear_turn_planner_state(ctx)
            conv.start_time = occurred_at
            conv.state = ConversationState.RUNNING
            conv.state_confidence = StateConfidence.CONFIRMED
            conv.state_reason = "SessionStart hook received"
            conv.current_activity = "Session started"
            conv.background_task_status = "none"
            conv.latest_error = None
            events.append(
                self._make_hook_event(
                    event_id, "session_started", conv, occurred_at, turn_anchor,
                    f"SessionStart:{turn_anchor}", {"model_name": conv.model_name},
                )
            )

        elif hook_event == "PreInvocation":
            if ctx.turn_start_time is None or ctx.saw_stop_in_turn:
                ctx.turn_start_time = occurred_at
                conv.start_time = occurred_at
                ctx.last_hook_dedup = {hook_event: (turn_anchor, payload_hash)}
                self._clear_turn_planner_state(ctx)
            ctx.saw_stop_in_turn = False
            ctx.last_step_progress_monotonic = mono_now
            ctx.pending_pretool_name = None
            ctx.pending_pretool_monotonic = None
            conv.state = ConversationState.GENERATING_RESPONSE
            conv.state_confidence = StateConfidence.INFERRED
            conv.state_reason = f"PreInvocation hook (invocationNum={inv_or_exec})"
            conv.current_activity = "Generating response"
            conv.latest_error = None
            events.append(
                self._make_hook_event(
                    event_id, "model_invocation_started", conv, occurred_at, turn_anchor,
                    f"PreInvocation:{turn_anchor}:{inv_or_exec}",
                    {"invocation_num": inv_or_exec, "initial_num_steps": payload.get("initialNumSteps")},
                )
            )

        elif hook_event == "PreToolUse":
            tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            tool_name = str(tool_call.get("name") or "unknown_tool")
            ctx.last_step_progress_monotonic = mono_now
            ctx.pending_pretool_name = tool_name
            ctx.pending_pretool_monotonic = mono_now
            if tool_name == "ask_question":
                conv.state = ConversationState.WAITING_FOR_USER_INPUT
                conv.state_confidence = StateConfidence.INFERRED
                conv.state_reason = "PreToolUse(ask_question) invoked"
                conv.current_activity = "Waiting for user reply"
                ev_type = "user_input_required"
            else:
                conv.state = ConversationState.EXECUTING_TOOL
                conv.state_confidence = StateConfidence.CONFIRMED
                conv.state_reason = f"PreToolUse({tool_name}) started"
                conv.current_activity = f"Running tool: {tool_name}"
                ev_type = "tool_started"
            events.append(
                self._make_hook_event(
                    event_id, ev_type, conv, occurred_at, turn_anchor,
                    f"PreToolUse:{turn_anchor}:{step_idx_str}",
                    {"tool_name": tool_name, "step_idx": step_idx},
                )
            )

        elif hook_event == "PostToolUse":
            tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            tool_name = str(tool_call.get("name") or "unknown_tool")
            err_str = str(payload.get("error") or "").strip()
            ctx.last_step_progress_monotonic = mono_now
            ctx.pending_pretool_name = None
            ctx.pending_pretool_monotonic = None
            if err_str:
                # Phase 0 Rule: Recoverable tool error does NOT force terminal ERROR
                conv.state = ConversationState.RUNNING
                conv.state_confidence = StateConfidence.CONFIRMED
                conv.state_reason = f"PostToolUse({tool_name}) returned recoverable error"
                conv.current_activity = f"Recovering from tool error: {tool_name}"
                conv.latest_error = err_str[:200]
                events.append(
                    self._make_hook_event(
                        event_id, "tool_error_recoverable", conv, occurred_at, turn_anchor,
                        f"PostToolUse:{turn_anchor}:{step_idx_str}",
                        {
                            "tool_name": tool_name,
                            "step_idx": step_idx,
                            "severity": "recoverable",
                            "error": err_str[:160],
                        },
                    )
                )
            else:
                if ctx.background_active and ctx.saw_stop_in_turn:
                    conv.state = ConversationState.BACKGROUND_TASK_RUNNING
                    conv.state_confidence = StateConfidence.CONFIRMED
                    conv.state_reason = f"Background tool {tool_name} completed"
                    conv.current_activity = f"Background tool finished: {tool_name}"
                else:
                    conv.state = ConversationState.RUNNING
                    conv.state_confidence = StateConfidence.CONFIRMED
                    conv.state_reason = f"PostToolUse({tool_name}) completed"
                    conv.current_activity = f"Completed tool: {tool_name}"
                events.append(
                    self._make_hook_event(
                        event_id, "tool_finished", conv, occurred_at, turn_anchor,
                        f"PostToolUse:{turn_anchor}:{step_idx_str}",
                        {"tool_name": tool_name, "step_idx": step_idx},
                    )
                )

        elif hook_event == "PostInvocation":
            ctx.last_step_progress_monotonic = mono_now
            if conv.state not in (
                ConversationState.WAITING_FOR_USER_INPUT,
                ConversationState.WAITING_FOR_APPROVAL,
                ConversationState.CANCELLED,
                ConversationState.ERROR,
            ):
                conv.state = ConversationState.RUNNING
                conv.state_confidence = StateConfidence.INFERRED
                conv.state_reason = f"PostInvocation hook (invocationNum={inv_or_exec})"
                conv.current_activity = "Processing invocation result"
            events.append(
                self._make_hook_event(
                    event_id, "model_invocation_finished", conv, occurred_at, turn_anchor,
                    f"PostInvocation:{turn_anchor}:{inv_or_exec}",
                    {"invocation_num": inv_or_exec, "initial_num_steps": payload.get("initialNumSteps")},
                )
            )

        elif hook_event == "Stop":
            fully_idle = bool(payload.get("fullyIdle", True))
            term_reason = str(payload.get("terminationReason") or "").strip()
            err_str = str(payload.get("error") or "").strip()
            ctx.last_step_progress_monotonic = mono_now
            ctx.pending_pretool_name = None
            ctx.pending_pretool_monotonic = None
            conv.elapsed_execution_sec = _compute_elapsed(ctx.turn_start_time or conv.start_time, occurred_at)

            if term_reason == "USER_CANCELED":
                ctx.saw_stop_in_turn = True
                ctx.background_active = False
                conv.state = ConversationState.CANCELLED
                conv.state_confidence = StateConfidence.CONFIRMED
                conv.state_reason = "Stop hook terminationReason=USER_CANCELED"
                conv.current_activity = "Cancelled by user"
                conv.background_task_status = "none"
                events.append(
                    self._make_hook_event(
                        event_id, "execution_cancelled", conv, occurred_at, turn_anchor,
                        f"Stop:{turn_anchor}:CANCELLED", {"termination_reason": term_reason},
                    )
                )
            elif term_reason == "ERROR" or err_str:
                ctx.saw_stop_in_turn = True
                ctx.background_active = False
                conv.state = ConversationState.ERROR
                conv.state_confidence = StateConfidence.CONFIRMED
                conv.state_reason = f"Stop hook error ({term_reason or 'error field populated'})"
                conv.current_activity = "Execution failed"
                conv.latest_error = (err_str or term_reason)[:200]
                conv.background_task_status = "none"
                events.append(
                    self._make_hook_event(
                        event_id, "execution_error", conv, occurred_at, turn_anchor,
                        f"Stop:{turn_anchor}:ERROR",
                        {"severity": "terminal", "termination_reason": term_reason, "error": (err_str or term_reason)[:160]},
                    )
                )
            elif not fully_idle:
                # Phase 0 Rule 3: Stop(fullyIdle=false) MUST NOT trigger task completion
                ctx.background_active = True
                ctx.saw_stop_in_turn = True
                conv.state = ConversationState.BACKGROUND_TASK_RUNNING
                conv.state_confidence = StateConfidence.CONFIRMED
                conv.state_reason = "Stop hook with fullyIdle=False; background task still running"
                conv.current_activity = "Background task running"
                conv.background_task_status = "running"
                events.append(
                    self._make_hook_event(
                        event_id, "response_completed", conv, occurred_at, turn_anchor,
                        f"Stop:{turn_anchor}:BG_ACTIVE",
                        {"background_active": True, "termination_reason": term_reason, "fully_idle": False},
                    )
                )
            else:
                ctx.saw_stop_in_turn = True
                was_bg = ctx.background_active
                ctx.background_active = False
                checklist = conv.checklist_counts
                is_task_done, reason_tag = self._classify_completion(
                    checklist=checklist,
                    was_background=was_bg,
                    step_count=ctx.last_observed_step_count,
                )
                if was_bg:
                    conv.background_task_status = "completed"
                else:
                    conv.background_task_status = "none"

                if is_task_done:
                    conv.state = ConversationState.TASK_COMPLETED
                    conv.state_confidence = StateConfidence.CONFIRMED
                    conv.state_reason = f"Stop(fullyIdle=True) -> TASK_COMPLETED ({reason_tag})"
                    conv.current_activity = "Task completed"
                    ev_type = "task_completed"
                else:
                    conv.state = ConversationState.RESPONSE_COMPLETED
                    conv.state_confidence = StateConfidence.CONFIRMED
                    conv.state_reason = f"Stop(fullyIdle=True) -> RESPONSE_COMPLETED ({reason_tag})"
                    conv.current_activity = "Response completed"
                    ev_type = "response_completed"

                payload_sum: dict[str, Any] = {
                    "background_active": False,
                    "termination_reason": term_reason,
                    "fully_idle": True,
                    "completion_basis": reason_tag,
                }
                if checklist is not None:
                    payload_sum["checklist_counts"] = checklist.to_dict()
                    payload_sum["checklist_incomplete"] = not checklist.is_all_finished
                events.append(
                    self._make_hook_event(
                        event_id, ev_type, conv, occurred_at, turn_anchor,
                        f"Stop:{turn_anchor}:IDLE", payload_sum,
                    )
                )

        if events:
            conv.latest_event_id = events[-1].event_id
            conv.latest_event_type = events[-1].event_type
        conv.updated_at = utc_now_iso()

        state_changed = prev_copy is None or prev_copy.state != conv.state
        return ReconciliationOutcome(
            conversation=conv,
            previous=prev_copy,
            events=events,
            state_changed=state_changed,
            suppress_notifications=False,
        )

    def _resolve_hook_turn_anchor(
        self,
        ctx: ConversationContext,
        hook_event: str,
        payload: dict[str, Any],
    ) -> str:
        if hook_event == "SessionStart":
            ctx.turn_start_step_count = 1
            return "1"
        if hook_event in ("PreInvocation", "PostInvocation"):
            init_steps = payload.get("initialNumSteps")
            inv_num = payload.get("invocationNum")
            if init_steps is not None:
                init_int = int(init_steps)
                if hook_event == "PreInvocation" and (
                    ctx.saw_stop_in_turn or ctx.turn_start_step_count == 0 or inv_num == 0
                ):
                    ctx.turn_start_step_count = init_int
                return str(ctx.turn_start_step_count or init_int)
            return str(ctx.turn_start_step_count or ctx.last_observed_step_count or 0)
        if hook_event in ("PreToolUse", "PostToolUse"):
            step_idx = payload.get("stepIdx")
            if step_idx is not None:
                return f"step:{step_idx}"
            return str(ctx.turn_start_step_count or ctx.last_observed_step_count or 0)
        if hook_event == "Stop":
            if ctx.turn_start_step_count > 0:
                return str(ctx.turn_start_step_count)
            return str(ctx.last_observed_step_count or 0)
        return str(ctx.turn_start_step_count or ctx.last_observed_step_count or 0)

    def _make_hook_event(
        self,
        event_id: str,
        event_type: str,
        conv: TrackedConversation,
        occurred_at: str,
        turn_anchor: str,
        sequence_key: str,
        payload_summary: dict[str, Any],
    ) -> NormalizedEvent:
        return NormalizedEvent(
            event_id=event_id,
            source="hook",
            event_type=event_type,
            conversation_id=conv.conversation_id,
            workspace_name=conv.workspace_name,
            workspace_uri=conv.workspace_uri,
            agent_platform=conv.agent_platform.value,
            occurred_at=occurred_at,
            turn_anchor=turn_anchor,
            sequence_key=sequence_key,
            payload_summary=payload_summary,
        )

    @staticmethod
    def _clear_turn_planner_state(ctx: ConversationContext) -> None:
        ctx.last_planner_tool_names = []
        ctx.last_planner_has_artifact_write = False
        ctx.last_planner_status = None
        ctx.last_planner_step_index = None
        ctx.turn_planner_cleared = True

    @staticmethod
    def _classify_completion(
        *,
        checklist: ChecklistCounts | None,
        was_background: bool,
        step_count: int,
    ) -> tuple[bool, str]:
        """Return (is_task_completed, reason_tag) per Phase 0 Rule 4 & SPEC Section 3.3."""
        if checklist is not None and checklist.total > 0:
            if checklist.is_all_finished:
                return True, "checklist_all_finished"
            return False, "checklist_incomplete"
        if was_background:
            return True, "background_task_finished"
        if step_count > 2:
            return True, "multi_step_turn_finished"
        return False, "single_turn_response"

    # ------------------------------------------------------------------
    # DB + Transcript + Liveness Reconciliation
    # ------------------------------------------------------------------

    def reconcile_candidate(
        self,
        candidate: ConversationSummaryCandidate,
        details: ConversationDetailSnapshot | None,
        batch: AdapterScanBatch,
        *,
        is_startup_baseline: bool = False,
        now_monotonic: float | None = None,
    ) -> ReconciliationOutcome:
        mono_now = now_monotonic if now_monotonic is not None else time.monotonic()
        row = candidate.summary
        cid = row.conversation_id
        has_backend = batch.backend_summary.get("has_any_backend", False)

        existed_in_memory = cid in self.contexts
        title_fallback = (
            candidate.title
            or (details.annotation_title if details else None)
            or "Untitled conversation"
        )
        ctx, prev_copy = self._get_or_create_context(
            cid,
            workspace_uri=candidate.workspace_uri,
            workspace_name=candidate.workspace_name,
            agent_platform=candidate.agent_platform,
            app_data_dir=candidate.root.name,
            title=title_fallback,
        )
        conv = ctx.conversation

        # Update metadata from summary & transcript
        if candidate.workspace_uri:
            conv.workspace_uri = candidate.workspace_uri
            conv.workspace_name = candidate.workspace_name
        if candidate.agent_platform != AgentPlatform.UNKNOWN:
            conv.agent_platform = candidate.agent_platform
        conv.app_data_dir = candidate.root.name
        if candidate.title:
            conv.title = candidate.title
        elif details and details.annotation_title and conv.title == "Untitled conversation":
            conv.title = details.annotation_title
        if row.parent_conversation_id:
            conv.parent_conversation_id = row.parent_conversation_id

        # Track step progress and user-input turn rollover
        conv_db = details.conv_db_result.data if (details and details.conv_db_result.ok) else None
        transcript = details.transcript_result if details else None

        effective_steps = max(row.step_count, conv_db.total_steps if conv_db else 0)
        latest_t_step = transcript.checkpoint.last_step_index if transcript else None

        if effective_steps > ctx.last_observed_step_count or (
            latest_t_step is not None and latest_t_step != ctx.last_observed_transcript_step
        ):
            ctx.last_step_progress_monotonic = mono_now
        if effective_steps > ctx.last_observed_step_count:
            if ctx.saw_stop_in_turn and row.status == "CASCADE_RUN_STATUS_RUNNING":
                # New turn detected via DB even if PreInvocation hook didn't run
                ctx.turn_start_step_count = max(1, ctx.last_observed_step_count + 1)
                ctx.saw_stop_in_turn = False
                ctx.last_hook_dedup.clear()
                self._clear_turn_planner_state(ctx)
            ctx.last_observed_step_count = effective_steps
        if latest_t_step is not None:
            ctx.last_observed_transcript_step = latest_t_step

        if row.last_user_input_time and row.last_user_input_time != ctx.last_user_input_time:
            if ctx.last_user_input_time is not None:
                if ctx.saw_stop_in_turn:
                    ctx.turn_start_step_count = max(ctx.turn_start_step_count + 1, effective_steps)
                    ctx.saw_stop_in_turn = False
                    ctx.last_hook_dedup.clear()
                self._clear_turn_planner_state(ctx)
            ctx.last_user_input_time = row.last_user_input_time
            norm_ui_ts = normalize_rfc3339_utc(row.last_user_input_time, fallback="")
            if norm_ui_ts:
                ctx.turn_start_time = norm_ui_ts
                if not conv.start_time:
                    conv.start_time = norm_ui_ts

        if transcript:
            cp = transcript.checkpoint
            if cp.last_model:
                conv.model_name = cp.last_model
            if transcript.checklist is not None:
                conv.checklist_counts = transcript.checklist
            has_new_planner = any(s.step_type == "PLANNER_RESPONSE" for s in transcript.new_steps)
            planner_belongs_to_current_turn = (
                has_new_planner
                and (
                    cp.last_planner_step_index is None
                    or ctx.turn_start_step_count == 0
                    or cp.last_planner_step_index >= ctx.turn_start_step_count
                )
            )
            if planner_belongs_to_current_turn or not ctx.turn_planner_cleared:
                ctx.last_planner_has_artifact_write = cp.last_planner_has_artifact_write
                ctx.last_planner_has_content = cp.last_planner_has_content
                ctx.last_planner_tool_names = list(cp.last_planner_tool_names)
                ctx.last_planner_status = cp.last_planner_status
                ctx.last_planner_step_index = cp.last_planner_step_index
                ctx.turn_planner_cleared = False

        norm_mod = normalize_rfc3339_utc(row.last_modified_time, fallback="")
        if norm_mod:
            conv.last_activity_time = norm_mod
        elif not conv.last_activity_time:
            conv.last_activity_time = utc_now_iso()

        # Startup baseline handling for pre-existing unseen conversations (Scenario 23)
        if is_startup_baseline and not existed_in_memory:
            return self._apply_startup_baseline(ctx, candidate, conv_db, has_backend)

        # If a hook fired very recently and DB hasn't flipped yet, preserve hook state
        hook_age = time.time() - ctx.last_hook_epoch
        if (
            hook_age < self.hook_grace_sec
            and row.status == "CASCADE_RUN_STATUS_IDLE"
            and not row.not_fully_idle
            and not row.killed
            and not ctx.saw_stop_in_turn
            and row.step_count <= ctx.step_count_at_last_hook
            and prev_copy is not None
            and prev_copy.state in ACTIVE_STATES
        ):
            conv.updated_at = utc_now_iso()
            return ReconciliationOutcome(
                conversation=conv,
                previous=prev_copy,
                events=[],
                state_changed=False,
                suppress_notifications=False,
            )

        if (
            hook_age < self.hook_grace_sec
            and row.status == "CASCADE_RUN_STATUS_RUNNING"
            and not row.killed
            and ctx.saw_stop_in_turn
            and row.step_count <= ctx.step_count_at_last_hook
            and prev_copy is not None
            and prev_copy.state in (TERMINAL_OUTCOME_STATES | {ConversationState.BACKGROUND_TASK_RUNNING})
            and not (conv_db and conv_db.tail_steps and conv_db.tail_steps[-1].status in (6, 7))
        ):
            conv.updated_at = utc_now_iso()
            return ReconciliationOutcome(
                conversation=conv,
                previous=prev_copy,
                events=[],
                state_changed=False,
                suppress_notifications=False,
            )

        # Reconcile state using Phase 0 precedence rules
        target_state, target_conf, target_reason, target_activity, extra_meta = self._evaluate_db_state(
            ctx=ctx,
            candidate=candidate,
            conv_db=conv_db,
            has_backend=has_backend,
            mono_now=mono_now,
        )

        # Preserve terminal outcomes when conversation remains idle with no new turn
        if (
            target_state == ConversationState.IDLE
            and prev_copy is not None
            and prev_copy.state in TERMINAL_OUTCOME_STATES
            and not row.not_fully_idle
            and not row.killed
        ):
            # Stay at terminal outcome state rather than flickering to IDLE and losing visibility
            conv.updated_at = utc_now_iso()
            return ReconciliationOutcome(
                conversation=conv,
                previous=prev_copy,
                events=[],
                state_changed=False,
                suppress_notifications=False,
            )

        events: list[NormalizedEvent] = []
        state_changed = prev_copy is None or prev_copy.state != target_state

        if target_state == ConversationState.BACKGROUND_TASK_RUNNING:
            ctx.background_active = True
            conv.background_task_status = "running"
        elif target_state == ConversationState.TASK_COMPLETED:
            conv.background_task_status = "completed" if ctx.background_active else "none"
            ctx.background_active = False
        elif target_state in (ConversationState.CANCELLED, ConversationState.ERROR, ConversationState.IDLE):
            ctx.background_active = False
            conv.background_task_status = "none"

        if target_state == ConversationState.ERROR and extra_meta.get("error"):
            conv.latest_error = str(extra_meta["error"])[:200]
        elif target_state in ACTIVE_STATES:
            if target_state != ConversationState.ERROR:
                conv.latest_error = conv.latest_error if target_state == ConversationState.RUNNING else None

        if target_state in TERMINAL_OUTCOME_STATES:
            conv.elapsed_execution_sec = _compute_elapsed(
                ctx.turn_start_time or conv.start_time, conv.last_activity_time
            )

        conv.state = target_state
        conv.state_confidence = target_conf
        conv.state_reason = target_reason
        conv.current_activity = target_activity
        conv.is_historical_baseline = False
        conv.updated_at = utc_now_iso()

        if state_changed:
            turn_anchor = str(ctx.turn_start_step_count or effective_steps or 0)
            from_name = prev_copy.state.value if prev_copy else "NONE"
            tail_status = conv_db.tail_steps[-1].status if (conv_db and conv_db.tail_steps) else ""
            tail_idx = conv_db.tail_steps[-1].idx if (conv_db and conv_db.tail_steps) else ""

            if target_state in (ConversationState.ERROR, ConversationState.CANCELLED) and tail_idx != "":
                ev_id = _sha256_short(f"step|{cid}|{tail_idx}|{tail_status}|{turn_anchor}")
            else:
                ev_id = _sha256_short(
                    f"poll|{cid}|{from_name}->{target_state.value}|{turn_anchor}|{effective_steps}|{tail_status}"
                )

            ev_type = self._state_to_event_type(target_state)
            ev = NormalizedEvent(
                event_id=ev_id,
                source="reconciler",
                event_type=ev_type,
                conversation_id=cid,
                workspace_name=conv.workspace_name,
                workspace_uri=conv.workspace_uri,
                agent_platform=conv.agent_platform.value,
                occurred_at=conv.last_activity_time,
                turn_anchor=turn_anchor,
                sequence_key=f"poll:{from_name}->{target_state.value}:{turn_anchor}:{effective_steps}",
                payload_summary={
                    "from_state": from_name,
                    "to_state": target_state.value,
                    "confidence": target_conf.value,
                    "reason": target_reason,
                    "step_count": effective_steps,
                    **extra_meta,
                },
            )
            conv.latest_event_id = ev.event_id
            conv.latest_event_type = ev.event_type
            events.append(ev)

        return ReconciliationOutcome(
            conversation=conv,
            previous=prev_copy,
            events=events,
            state_changed=state_changed,
            suppress_notifications=False,
        )

    def _apply_startup_baseline(
        self,
        ctx: ConversationContext,
        candidate: ConversationSummaryCandidate,
        conv_db: Any,
        has_backend: bool,
    ) -> ReconciliationOutcome:
        row = candidate.summary
        conv = ctx.conversation
        lock_state = candidate.presence_lock
        tail_steps = conv_db.tail_steps if conv_db else []
        last_step = tail_steps[-1] if tail_steps else None

        is_live_running = (
            row.status == "CASCADE_RUN_STATUS_RUNNING"
            and lock_state == "locked"
            and has_backend
        )
        is_live_bg = (
            row.status == "CASCADE_RUN_STATUS_IDLE"
            and row.not_fully_idle
            and (lock_state == "locked" or has_backend)
        )

        if is_live_running:
            conv.state = ConversationState.RUNNING
            conv.state_confidence = StateConfidence.CONFIRMED
            conv.state_reason = "Active conversation discovered at startup"
            conv.current_activity = "Running"
            conv.is_historical_baseline = False
            conv.updated_at = utc_now_iso()
            return ReconciliationOutcome(
                conversation=conv,
                previous=None,
                events=[],
                state_changed=True,
                suppress_notifications=False,
            )

        if is_live_bg:
            ctx.background_active = True
            conv.state = ConversationState.BACKGROUND_TASK_RUNNING
            conv.state_confidence = StateConfidence.CONFIRMED
            conv.state_reason = "Active background conversation discovered at startup"
            conv.current_activity = "Background task running"
            conv.background_task_status = "running"
            conv.is_historical_baseline = False
            conv.updated_at = utc_now_iso()
            return ReconciliationOutcome(
                conversation=conv,
                previous=None,
                events=[],
                state_changed=True,
                suppress_notifications=False,
            )

        # Historical idle, historical error/cancelled, or stale RUNNING at startup -> baseline & suppress alerts
        if row.killed or (last_step and last_step.status == 6):
            conv.state = ConversationState.CANCELLED
            conv.state_confidence = StateConfidence.CONFIRMED
            conv.state_reason = "Historical cancelled conversation at startup"
        elif last_step and last_step.status == 7 and last_step.has_error_details:
            conv.state = ConversationState.ERROR
            conv.state_confidence = StateConfidence.CONFIRMED
            conv.state_reason = "Historical failed conversation at startup"
        elif row.status == "CASCADE_RUN_STATUS_RUNNING":
            conv.state = ConversationState.OFFLINE
            conv.state_confidence = StateConfidence.CONFIRMED
            conv.state_reason = "Stale RUNNING conversation reconciled to OFFLINE at startup"
        else:
            conv.state = ConversationState.IDLE
            conv.state_confidence = StateConfidence.CONFIRMED
            conv.state_reason = "Historical idle baseline at startup"

        conv.is_historical_baseline = True
        conv.updated_at = utc_now_iso()
        return ReconciliationOutcome(
            conversation=conv,
            previous=None,
            events=[],
            state_changed=False,
            suppress_notifications=True,
        )

    def _evaluate_db_state(
        self,
        *,
        ctx: ConversationContext,
        candidate: ConversationSummaryCandidate,
        conv_db: Any,
        has_backend: bool,
        mono_now: float,
    ) -> tuple[ConversationState, StateConfidence, str, str | None, dict[str, Any]]:
        row = candidate.summary
        lock_state = candidate.presence_lock
        prev_state = ctx.conversation.state
        active_steps = conv_db.active_steps if conv_db else []
        tail_steps = conv_db.tail_steps if conv_db else []
        last_step = tail_steps[-1] if tail_steps else None
        extra: dict[str, Any] = {}

        # 1. Explicit cancellation
        if row.killed:
            return (
                ConversationState.CANCELLED,
                StateConfidence.CONFIRMED,
                "conversation_summaries.killed=True",
                "Cancelled",
                extra,
            )
        if last_step is not None and last_step.status == 6:
            return (
                ConversationState.CANCELLED,
                StateConfidence.CONFIRMED,
                f"Trailing DB step {last_step.idx} has status=6 (CANCELLED)",
                "Cancelled",
                extra,
            )

        # 2. Terminal error (last DB step status == 7 with error_details, or headless denial)
        if (
            last_step is not None
            and last_step.status == 7
            and (last_step.has_error_details or row.status == "CASCADE_RUN_STATUS_IDLE" or lock_state != "locked")
        ):
            extra["severity"] = "terminal"
            extra["error"] = f"Step {last_step.idx} failed with status=ERROR"
            return (
                ConversationState.ERROR,
                StateConfidence.CONFIRMED,
                f"Trailing DB step {last_step.idx} ended with status=7 (ERROR)",
                "Execution failed",
                extra,
            )

        # 3. Stale RUNNING / crash detection -> OFFLINE
        if row.status == "CASCADE_RUN_STATUS_RUNNING":
            is_stale_lock = lock_state == "unlocked" or (
                lock_state == "missing" and not has_backend
            )
            if is_stale_lock:
                return (
                    ConversationState.OFFLINE,
                    StateConfidence.CONFIRMED,
                    f"Stale RUNNING state detected (presence_lock={lock_state}, has_backend={has_backend})",
                    "Backend offline",
                    extra,
                )

        # 4. Background task running
        if row.status == "CASCADE_RUN_STATUS_IDLE" and row.not_fully_idle:
            if lock_state == "locked" or has_backend:
                extra["background_active"] = True
                return (
                    ConversationState.BACKGROUND_TASK_RUNNING,
                    StateConfidence.CONFIRMED,
                    "status=IDLE with not_fully_idle=True and live backend",
                    "Background task running",
                    extra,
                )
            return (
                ConversationState.OFFLINE,
                StateConfidence.CONFIRMED,
                "not_fully_idle=True while backend absent and lock unlocked/missing",
                "Backend offline",
                extra,
            )

        # 5. Active RUNNING reconciliation
        if row.status == "CASCADE_RUN_STATUS_RUNNING":
            # 5a. Confirmed approval from DB permissions blob
            if any(s.has_permissions_blob for s in active_steps):
                extra["attention_level"] = "confirmed"
                return (
                    ConversationState.WAITING_FOR_APPROVAL,
                    StateConfidence.CONFIRMED,
                    "Active DB step carries permissions blob",
                    "Waiting for approval",
                    extra,
                )

            # 5b. Waiting for user input (ask_question without subsequent GENERIC result or newer turn step)
            is_stale_ask = (
                last_step is not None
                and (
                    last_step.step_type == 14
                    or (last_step.step_type == 132 and last_step.status == 3)
                    or (
                        ctx.last_planner_step_index is not None
                        and last_step.idx > ctx.last_planner_step_index + 1
                    )
                )
            )
            if "ask_question" in ctx.last_planner_tool_names and not is_stale_ask:
                return (
                    ConversationState.WAITING_FOR_USER_INPUT,
                    StateConfidence.CONFIRMED,
                    "status=RUNNING and latest PLANNER_RESPONSE invokes ask_question",
                    "Waiting for user reply",
                    extra,
                )

            # 5c. Generating response
            if ctx.last_planner_status == "RUNNING" or any(
                s.step_type == 15 and s.status in (1, 2, 8) for s in active_steps
            ):
                return (
                    ConversationState.GENERATING_RESPONSE,
                    StateConfidence.CONFIRMED,
                    "status=RUNNING with active PLANNER_RESPONSE step",
                    "Generating response",
                    extra,
                )

            stall_sec = mono_now - ctx.last_step_progress_monotonic
            is_live_locked = lock_state == "locked" or has_backend

            # 5d. Stalled active tool step -> possible_attention_required (WAITING_FOR_APPROVAL, uncertain)
            active_tool_steps = [s for s in active_steps if s.step_type == 132 and s.status in (1, 2)]
            if active_tool_steps and is_live_locked and stall_sec >= self.approval_stall_sec:
                extra["attention_level"] = "possible_attention_required"
                extra["stall_sec"] = round(stall_sec, 1)
                return (
                    ConversationState.WAITING_FOR_APPROVAL,
                    StateConfidence.UNCERTAIN,
                    f"possible_attention_required: tool step stalled {stall_sec:.1f}s while RUNNING",
                    "Possible approval required",
                    extra,
                )

            # Also check stalled PreToolUse hook even if DB hasn't shown active step yet
            if (
                ctx.pending_pretool_name
                and ctx.pending_pretool_name != "ask_question"
                and ctx.pending_pretool_monotonic is not None
                and (mono_now - ctx.pending_pretool_monotonic) >= self.approval_stall_sec
                and is_live_locked
            ):
                hook_stall = mono_now - ctx.pending_pretool_monotonic
                extra["attention_level"] = "possible_attention_required"
                extra["stall_sec"] = round(hook_stall, 1)
                return (
                    ConversationState.WAITING_FOR_APPROVAL,
                    StateConfidence.UNCERTAIN,
                    f"possible_attention_required: PreToolUse({ctx.pending_pretool_name}) stalled {hook_stall:.1f}s",
                    f"Possible approval required: {ctx.pending_pretool_name}",
                    extra,
                )

            # 5e. Artifact review pause (uncertain)
            if (
                ctx.last_planner_has_artifact_write
                and not active_tool_steps
                and is_live_locked
                and stall_sec >= self.approval_stall_sec
            ):
                extra["attention_level"] = "possible_attention_required"
                extra["stall_sec"] = round(stall_sec, 1)
                return (
                    ConversationState.WAITING_FOR_ARTIFACT_REVIEW,
                    StateConfidence.UNCERTAIN,
                    f"Artifact write step followed by {stall_sec:.1f}s pause while RUNNING",
                    "Possible artifact review required",
                    extra,
                )

            # 5f. Executing tool
            if active_tool_steps:
                return (
                    ConversationState.EXECUTING_TOOL,
                    StateConfidence.CONFIRMED,
                    f"Active tool step(s) {[s.idx for s in active_tool_steps]}",
                    "Executing tool",
                    extra,
                )

            return (
                ConversationState.RUNNING,
                StateConfidence.CONFIRMED,
                "conversation_summaries.status=CASCADE_RUN_STATUS_RUNNING",
                "Running",
                extra,
            )

        # 6. IDLE reconciliation (including missing-Stop fallback!)
        if row.status == "CASCADE_RUN_STATUS_IDLE":
            if (
                prev_state in ACTIVE_STATES
                and not ctx.saw_stop_in_turn
                and last_step is not None
                and last_step.status == 3
                and ctx.last_planner_has_content
            ):
                checklist = ctx.conversation.checklist_counts
                is_task_done, reason_tag = self._classify_completion(
                    checklist=checklist,
                    was_background=ctx.background_active,
                    step_count=max(row.step_count, conv_db.total_steps if conv_db else 0),
                )
                extra["missing_stop_fallback"] = True
                extra["completion_basis"] = reason_tag
                if checklist is not None:
                    extra["checklist_counts"] = checklist.to_dict()
                    extra["checklist_incomplete"] = not checklist.is_all_finished
                if is_task_done:
                    return (
                        ConversationState.TASK_COMPLETED,
                        StateConfidence.INFERRED,
                        f"Missing-Stop fallback: IDLE with step=3 and response content ({reason_tag})",
                        "Task completed",
                        extra,
                    )
                return (
                    ConversationState.RESPONSE_COMPLETED,
                    StateConfidence.INFERRED,
                    f"Missing-Stop fallback: IDLE with step=3 and response content ({reason_tag})",
                    "Response completed",
                    extra,
                )

            if lock_state == "missing" and not has_backend and prev_state in ACTIVE_STATES:
                return (
                    ConversationState.OFFLINE,
                    StateConfidence.CONFIRMED,
                    "Backend processes absent and presence lock missing after active state",
                    "Offline",
                    extra,
                )

            return (
                ConversationState.IDLE,
                StateConfidence.CONFIRMED,
                "status=CASCADE_RUN_STATUS_IDLE and not_fully_idle=False",
                None,
                extra,
            )

        if row.status == "" and not row.not_fully_idle:
            return (
                ConversationState.IDLE,
                StateConfidence.INFERRED,
                "legacy empty summary status with not_fully_idle=False",
                None,
                extra,
            )

        return (
            ConversationState.UNKNOWN,
            StateConfidence.UNCERTAIN,
            f"Unrecognized summary status {row.status!r}",
            None,
            extra,
        )

    @staticmethod
    def _state_to_event_type(state: ConversationState) -> str:
        mapping = {
            ConversationState.RUNNING: "state_running",
            ConversationState.GENERATING_RESPONSE: "generating_response",
            ConversationState.EXECUTING_TOOL: "executing_tool",
            ConversationState.WAITING_FOR_USER_INPUT: "user_input_required",
            ConversationState.WAITING_FOR_APPROVAL: "approval_required",
            ConversationState.WAITING_FOR_ARTIFACT_REVIEW: "artifact_review_required",
            ConversationState.BACKGROUND_TASK_RUNNING: "background_task_running",
            ConversationState.RESPONSE_COMPLETED: "response_completed",
            ConversationState.TASK_COMPLETED: "task_completed",
            ConversationState.CANCELLED: "execution_cancelled",
            ConversationState.ERROR: "execution_error",
            ConversationState.OFFLINE: "conversation_offline",
            ConversationState.IDLE: "state_idle",
            ConversationState.UNKNOWN: "state_unknown",
        }
        return mapping.get(state, "state_changed")
