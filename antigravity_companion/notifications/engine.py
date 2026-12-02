"""Layer C NotificationEngine: EventSink mapping, dedup, filtering, and bounded retries."""

from __future__ import annotations

from collections.abc import Sequence
import datetime as dt
import hashlib
import threading
from typing import Any

from antigravity_companion.models import (
    ChecklistCounts,
    CompatibilityReport,
    ConversationState,
    NormalizedEvent,
    NotificationCategory,
    NotificationMessage,
    StateConfidence,
    TrackedConversation,
    utc_now_iso,
)
from antigravity_companion.notifications.base import (
    DeliveryResult,
    NotificationProvider,
    sanitize_short_text,
    should_notify,
)
from antigravity_companion.storage.db import CompanionStore

DEFAULT_RETRY_DELAYS: tuple[int, ...] = (2, 5, 15, 30, 60, 120)

_DEFAULT_NO_DB_MESSAGES = (
    "conversation_summaries.db not found yet",
    "No Antigravity data directories found",
)


def _format_utc_iso(ts: dt.datetime | None = None) -> str:
    current = ts if ts is not None else dt.datetime.now(dt.timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    else:
        current = current.astimezone(dt.timezone.utc)
    return current.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _hash_id(prefix: str, key: str, length: int = 20) -> str:
    digest = hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest()[:length]
    return f"{prefix}_{digest}"


def _extract_checklist(
    event: NormalizedEvent,
    conversation: TrackedConversation,
) -> ChecklistCounts | None:
    raw = event.payload_summary.get("checklist_counts")
    if isinstance(raw, dict):
        parsed = ChecklistCounts.from_dict(raw)
        if parsed is not None:
            return parsed
    return conversation.checklist_counts


class NotificationEngine:
    """Routes Layer B normalized events/states into minimal-metadata notifications."""

    def __init__(
        self,
        store: CompanionStore,
        providers: Sequence[NotificationProvider] | None = None,
        *,
        retry_delays: tuple[int, ...] = DEFAULT_RETRY_DELAYS,
        max_attempts: int = 6,
    ) -> None:
        self.store = store
        self.retry_delays: tuple[int, ...] = tuple(retry_delays) if retry_delays else DEFAULT_RETRY_DELAYS
        self.max_attempts = max(1, int(max_attempts))
        self._lock = threading.RLock()
        self._providers: list[NotificationProvider] = []
        self.health_warnings: list[CompatibilityReport] = []
        self.last_suppressed_reason: str | None = None

        if providers:
            for provider in providers:
                self.register_provider(provider)

    # ------------------------------------------------------------------
    # Provider management
    # ------------------------------------------------------------------

    def register_provider(self, provider: NotificationProvider) -> None:
        with self._lock:
            for idx, existing in enumerate(self._providers):
                if existing.name == provider.name:
                    self._providers[idx] = provider
                    return
            self._providers.append(provider)

    def unregister_provider(self, provider_name: str) -> bool:
        with self._lock:
            for idx, existing in enumerate(self._providers):
                if existing.name == provider_name:
                    self._providers.pop(idx)
                    return True
            return False

    def get_provider(self, provider_name: str) -> NotificationProvider | None:
        with self._lock:
            for provider in self._providers:
                if provider.name == provider_name:
                    return provider
            return None

    def list_providers(self) -> list[NotificationProvider]:
        with self._lock:
            return list(self._providers)

    # ------------------------------------------------------------------
    # EventSink implementation (attached directly by MonitorLoop)
    # ------------------------------------------------------------------

    def on_event(self, event: NormalizedEvent, conversation: TrackedConversation) -> None:
        if conversation.is_historical_baseline:
            return
        msg = self._map_to_notification(event, conversation)
        if msg is not None:
            self.dispatch_notification(msg)

    def on_state_change(
        self,
        previous: TrackedConversation | None,
        current: TrackedConversation,
        event: NormalizedEvent,
    ) -> None:
        if current.is_historical_baseline:
            return
        msg = self._map_to_notification(event, current, previous=previous)
        if msg is not None:
            self.dispatch_notification(msg)

    def on_health_warning(self, report: CompatibilityReport) -> None:
        with self._lock:
            self.health_warnings.append(report)
            if len(self.health_warnings) > 50:
                self.health_warnings = self.health_warnings[-50:]

        if not self._should_emit_health_notification(report):
            return

        reasons = report.unsupported_reasons or report.schema_warnings
        if not reasons:
            degraded_surfaces = [
                f"{s.surface_name}:{s.status}" for s in report.surfaces if s.status != "compatible"
            ]
            reasons = degraded_surfaces or [f"compatibility:{report.overall_status}"]

        summary_text = sanitize_short_text(
            f"Monitoring compatibility {report.overall_status}: {reasons[0]}",
            max_len=160,
        )
        reason_sig = "|".join(sorted(reasons))
        dedup_key = f"connection_lost:health:{report.overall_status}:{_hash_id('h', reason_sig, 12)}"
        msg = NotificationMessage(
            notification_id=_hash_id("notif", dedup_key),
            dedup_key=dedup_key,
            category=NotificationCategory.CONNECTION_LOST,
            priority="high",
            workspace_name="system",
            conversation_title="Compatibility & Health Warning",
            short_description=summary_text,
            timestamp=report.checked_at or utc_now_iso(),
            execution_duration_sec=None,
            conversation_id="__system__",
            metadata={
                "state": report.overall_status,
                "confidence": StateConfidence.CONFIRMED.value,
                "health_status": report.overall_status,
                "warning_count": len(reasons),
            },
        )
        self.dispatch_notification(msg)

    def notify_connection_lost(
        self,
        reason: str,
        *,
        dedup_key: str | None = None,
        priority: str = "high",
        metadata: dict[str, Any] | None = None,
        now: dt.datetime | None = None,
    ) -> bool:
        """Emit an explicit Category G connection/service warning notification."""
        ts_iso = _format_utc_iso(now) if now is not None else utc_now_iso()
        clean_reason = sanitize_short_text(reason, max_len=160) or "Monitoring connection lost"
        dk = dedup_key or f"connection_lost:manual:{_hash_id('g', clean_reason + ts_iso, 16)}"
        meta = dict(metadata or {})
        meta.setdefault("state", "CONNECTION_LOST")
        meta.setdefault("confidence", StateConfidence.CONFIRMED.value)
        msg = NotificationMessage(
            notification_id=_hash_id("notif", dk),
            dedup_key=dk,
            category=NotificationCategory.CONNECTION_LOST,
            priority=priority,
            workspace_name="system",
            conversation_title="Monitoring Service",
            short_description=clean_reason,
            timestamp=ts_iso,
            execution_duration_sec=None,
            conversation_id="__system__",
            metadata=meta,
        )
        return self.dispatch_notification(msg, now=now)

    # ------------------------------------------------------------------
    # Event -> Category A-G Mapping (strictly minimal metadata)
    # ------------------------------------------------------------------

    @staticmethod
    def _should_emit_health_notification(report: CompatibilityReport) -> bool:
        if report.overall_status == "incompatible":
            return True
        if report.overall_status != "degraded":
            return False
        if report.unsupported_reasons:
            return True
        if any(s.status in ("degraded", "incompatible") for s in report.surfaces):
            return True
        # Suppress benign startup warnings when Antigravity hasn't written a DB yet
        for warning in report.schema_warnings:
            if not any(marker in warning for marker in _DEFAULT_NO_DB_MESSAGES):
                return True
        return False

    def _map_to_notification(
        self,
        event: NormalizedEvent,
        conversation: TrackedConversation,
        *,
        previous: TrackedConversation | None = None,
    ) -> NotificationMessage | None:
        _ = previous
        ev_type = event.event_type
        summary = event.payload_summary or {}
        cid = conversation.conversation_id
        turn_anchor = event.turn_anchor or "0"
        ws_name = sanitize_short_text(conversation.workspace_name or event.workspace_name or "unknown", max_len=80)
        conv_title = sanitize_short_text(conversation.title or "Untitled conversation", max_len=100)
        ts = event.occurred_at or utc_now_iso()
        duration = conversation.elapsed_execution_sec

        base_meta: dict[str, Any] = {
            "state": conversation.state.value,
            "confidence": conversation.state_confidence.value,
            "parent_conversation_id": conversation.parent_conversation_id,
        }

        # Category A: response_completed
        if ev_type == "response_completed":
            bg_active = (
                bool(summary.get("background_active"))
                or conversation.state == ConversationState.BACKGROUND_TASK_RUNNING
                or conversation.background_task_status == "running"
            )
            checklist = _extract_checklist(event, conversation)
            incomplete_chk = checklist is not None and checklist.total > 0 and not checklist.is_all_finished

            if bg_active:
                transition_anchor = "BG_ACTIVE"
                if incomplete_chk and checklist is not None:
                    desc = (
                        f"Response completed — Background tasks still running "
                        f"(Checklist: {checklist.done}/{checklist.total} done)"
                    )
                else:
                    desc = "Response completed — Background tasks still running"
            elif incomplete_chk and checklist is not None:
                transition_anchor = "IDLE"
                desc = f"Response completed (Checklist: {checklist.done}/{checklist.total} done)"
            else:
                transition_anchor = "IDLE"
                desc = (
                    "Response completed (inferred)"
                    if conversation.state_confidence == StateConfidence.INFERRED
                    else "Response completed"
                )

            dedup_key = f"response_completed:{cid}:{turn_anchor}:{transition_anchor}"
            meta = {
                **base_meta,
                "background_active": bg_active,
                "checklist_counts": checklist.to_dict() if checklist is not None else None,
                "checklist_incomplete": incomplete_chk,
                "completion_basis": summary.get("completion_basis"),
            }
            return NotificationMessage(
                notification_id=_hash_id("notif", dedup_key),
                dedup_key=dedup_key,
                category=NotificationCategory.RESPONSE_COMPLETED,
                priority="default",
                workspace_name=ws_name,
                conversation_title=conv_title,
                short_description=sanitize_short_text(desc, max_len=160),
                timestamp=ts,
                execution_duration_sec=duration,
                conversation_id=cid,
                metadata=meta,
            )

        # Category B: task_completed (never on Stop(fullyIdle=False))
        if ev_type == "task_completed":
            if bool(summary.get("background_active")) or summary.get("fully_idle") is False:
                return None
            checklist = _extract_checklist(event, conversation)
            basis = str(summary.get("completion_basis") or "")
            verified_checklist = checklist is not None and checklist.total > 0 and checklist.is_all_finished
            if verified_checklist and checklist is not None:
                desc = f"Task completed — Checklist verified ({checklist.done}/{checklist.total} done)"
            elif basis == "background_task_finished":
                desc = "Task completed — Background task finished"
            elif basis == "multi_step_turn_finished":
                desc = "Task completed — Multi-step turn finished"
            else:
                desc = "Task completed"

            dedup_key = f"task_completed:{cid}:{turn_anchor}:IDLE"
            meta = {
                **base_meta,
                "background_active": False,
                "checklist_counts": checklist.to_dict() if checklist is not None else None,
                "checklist_verified": verified_checklist,
                "completion_basis": basis or None,
            }
            return NotificationMessage(
                notification_id=_hash_id("notif", dedup_key),
                dedup_key=dedup_key,
                category=NotificationCategory.TASK_COMPLETED,
                priority="default",
                workspace_name=ws_name,
                conversation_title=conv_title,
                short_description=sanitize_short_text(desc, max_len=160),
                timestamp=ts,
                execution_duration_sec=duration,
                conversation_id=cid,
                metadata=meta,
            )

        # Category C: user_input_required
        if ev_type == "user_input_required":
            step_marker = summary.get("step_idx") or summary.get("step_count") or ""
            if turn_anchor.startswith("step:") or step_marker == "":
                dedup_key = f"user_input_required:{cid}:{turn_anchor}"
            else:
                dedup_key = f"user_input_required:{cid}:{turn_anchor}:step:{step_marker}"
            return NotificationMessage(
                notification_id=_hash_id("notif", dedup_key),
                dedup_key=dedup_key,
                category=NotificationCategory.USER_INPUT_REQUIRED,
                priority="high",
                workspace_name=ws_name,
                conversation_title=conv_title,
                short_description="Agent is waiting for user input",
                timestamp=ts,
                execution_duration_sec=duration,
                conversation_id=cid,
                metadata=base_meta,
            )

        # Category D: approval_required (includes artifact review pause)
        if ev_type in ("approval_required", "artifact_review_required"):
            raw_att = str(summary.get("attention_level") or summary.get("attention_confidence") or "")
            if raw_att == "confirmed" or (
                not raw_att and conversation.state_confidence == StateConfidence.CONFIRMED
            ):
                attention_confidence = "confirmed"
            else:
                attention_confidence = "possible_attention_required"

            if ev_type == "artifact_review_required":
                desc = "Possible attention required: artifact review paused"
            elif attention_confidence == "confirmed":
                desc = "Approval required to continue execution"
            else:
                desc = "Possible attention required: tool execution stalled"

            step_marker = summary.get("step_idx") or summary.get("step_count") or ""
            step_part = f":step:{step_marker}" if (step_marker != "" and not turn_anchor.startswith("step:")) else ""
            dedup_key = f"approval_required:{cid}:{turn_anchor}{step_part}:{ev_type}:{attention_confidence}"
            meta = {
                **base_meta,
                "attention_confidence": attention_confidence,
                "attention_level": attention_confidence,
                "stall_sec": summary.get("stall_sec"),
            }
            return NotificationMessage(
                notification_id=_hash_id("notif", dedup_key),
                dedup_key=dedup_key,
                category=NotificationCategory.APPROVAL_REQUIRED,
                priority="high",
                workspace_name=ws_name,
                conversation_title=conv_title,
                short_description=sanitize_short_text(desc, max_len=160),
                timestamp=ts,
                execution_duration_sec=duration,
                conversation_id=cid,
                metadata=meta,
            )

        # Category E: error (distinguishes recoverable vs terminal, no terminal output leaked)
        if ev_type in ("tool_error_recoverable", "execution_error"):
            is_recoverable = ev_type == "tool_error_recoverable" or summary.get("severity") == "recoverable"
            if is_recoverable:
                error_kind = "recoverable"
                priority = "low"
                tool_name = sanitize_short_text(str(summary.get("tool_name") or "tool"), max_len=40)
                desc = f"Recoverable tool error in {tool_name}"
                seq = event.sequence_key or event.event_id
                dedup_key = f"error:recoverable:{cid}:{turn_anchor}:{seq}"
            else:
                error_kind = "terminal"
                priority = "high"
                term_reason = sanitize_short_text(str(summary.get("termination_reason") or ""), max_len=40)
                if term_reason and term_reason != "ERROR":
                    desc = f"Execution failed ({term_reason})"
                else:
                    desc = "Execution failed (terminal error)"
                dedup_key = f"error:terminal:{cid}:{turn_anchor}:ERROR"

            meta = {
                **base_meta,
                "error_kind": error_kind,
                "tool_name": summary.get("tool_name"),
                "termination_reason": summary.get("termination_reason"),
            }
            return NotificationMessage(
                notification_id=_hash_id("notif", dedup_key),
                dedup_key=dedup_key,
                category=NotificationCategory.ERROR,
                priority=priority,
                workspace_name=ws_name,
                conversation_title=conv_title,
                short_description=sanitize_short_text(desc, max_len=160),
                timestamp=ts,
                execution_duration_sec=duration,
                conversation_id=cid,
                metadata=meta,
            )

        # Category F: cancellation
        if ev_type == "execution_cancelled":
            dedup_key = f"cancellation:{cid}:{turn_anchor}:CANCELLED"
            meta = {
                **base_meta,
                "termination_reason": summary.get("termination_reason"),
            }
            return NotificationMessage(
                notification_id=_hash_id("notif", dedup_key),
                dedup_key=dedup_key,
                category=NotificationCategory.CANCELLATION,
                priority="default",
                workspace_name=ws_name,
                conversation_title=conv_title,
                short_description="Execution cancelled",
                timestamp=ts,
                execution_duration_sec=duration,
                conversation_id=cid,
                metadata=meta,
            )

        # Category G: explicit connection/service warning events
        if ev_type in ("connection_lost", "service_shutting_down", "health_warning"):
            dedup_key = f"connection_lost:{cid}:{turn_anchor}:{ev_type}"
            raw_msg = summary.get("reason") or summary.get("message") or (
                "Monitoring service shutting down"
                if ev_type == "service_shutting_down"
                else "Monitoring connection warning"
            )
            return NotificationMessage(
                notification_id=_hash_id("notif", dedup_key),
                dedup_key=dedup_key,
                category=NotificationCategory.CONNECTION_LOST,
                priority="high",
                workspace_name=ws_name,
                conversation_title=conv_title,
                short_description=sanitize_short_text(str(raw_msg), max_len=160),
                timestamp=ts,
                execution_duration_sec=duration,
                conversation_id=cid,
                metadata={
                    **base_meta,
                    "signal_type": ev_type,
                },
            )

        return None

    # ------------------------------------------------------------------
    # Dispatch & Bounded Exponential Backoff Retry Queue
    # ------------------------------------------------------------------

    def dispatch_notification(
        self,
        msg: NotificationMessage,
        *,
        now: dt.datetime | None = None,
    ) -> bool:
        """Persist, deduplicate, filter, and dispatch `msg` across enabled providers."""
        with self._lock:
            if self.store.has_notification_dedup(msg.dedup_key):
                self.last_suppressed_reason = "duplicate_dedup_key"
                return False

            prefs = self.store.get_user_preferences()
            allowed, reason = should_notify(msg, prefs, now=now)
            if not allowed:
                self.last_suppressed_reason = reason
                return False

            inserted = self.store.record_notification(msg)
            if not inserted:
                self.last_suppressed_reason = "duplicate_dedup_key"
                return False

            self.last_suppressed_reason = None
            providers = [p for p in self._providers if getattr(p, "enabled", True)]

        current_dt = now if now is not None else dt.datetime.now(dt.timezone.utc)
        for provider in providers:
            delivery_id = _hash_id("del", f"{msg.notification_id}:{provider.name}")
            self.store.enqueue_delivery(
                delivery_id,
                msg.notification_id,
                provider.name,
                status="pending",
                attempt_count=0,
            )
            self._attempt_delivery(
                delivery_id=delivery_id,
                provider=provider,
                msg=msg,
                attempt_count=1,
                now_dt=current_dt,
            )

        return True

    def process_retries(self, now: dt.datetime | None = None) -> int:
        """Process due retryable deliveries with bounded exponential backoff."""
        current_dt = now if now is not None else dt.datetime.now(dt.timezone.utc)
        now_iso = _format_utc_iso(current_dt)
        due_rows = self.store.list_due_deliveries(now_iso=now_iso, limit=50)
        processed = 0

        for row in due_rows:
            delivery_id = str(row["delivery_id"])
            notification_id = str(row["notification_id"])
            provider_name = str(row["provider_name"])
            attempt_count = int(row["attempt_count"]) + 1

            msg = self.store.get_notification(notification_id)
            if msg is None:
                self.store.update_delivery_status(
                    delivery_id,
                    "dead_letter",
                    attempt_count,
                    next_retry_at=None,
                    last_error="notification_not_found",
                )
                processed += 1
                continue

            provider = self.get_provider(provider_name)
            if provider is None or not getattr(provider, "enabled", True):
                if attempt_count >= self.max_attempts:
                    self.store.update_delivery_status(
                        delivery_id,
                        "dead_letter",
                        attempt_count,
                        next_retry_at=None,
                        last_error="provider_unavailable",
                    )
                else:
                    next_retry_iso = self._compute_next_retry_iso(attempt_count, current_dt)
                    self.store.update_delivery_status(
                        delivery_id,
                        "failed",
                        attempt_count,
                        next_retry_at=next_retry_iso,
                        last_error="provider_unavailable",
                    )
                processed += 1
                continue

            self._attempt_delivery(
                delivery_id=delivery_id,
                provider=provider,
                msg=msg,
                attempt_count=attempt_count,
                now_dt=current_dt,
            )
            processed += 1

        return processed

    def _attempt_delivery(
        self,
        *,
        delivery_id: str,
        provider: NotificationProvider,
        msg: NotificationMessage,
        attempt_count: int,
        now_dt: dt.datetime,
    ) -> DeliveryResult:
        res = self._safe_send(provider, msg)
        if res.ok:
            self.store.update_delivery_status(
                delivery_id,
                "sent",
                attempt_count,
                next_retry_at=None,
                last_error=None,
            )
            return res

        err_msg = sanitize_short_text(res.error or "delivery_failed", max_len=200)
        if not res.retryable or attempt_count >= self.max_attempts:
            self.store.update_delivery_status(
                delivery_id,
                "dead_letter",
                attempt_count,
                next_retry_at=None,
                last_error=err_msg,
            )
            return res

        next_retry_iso = self._compute_next_retry_iso(attempt_count, now_dt)
        self.store.update_delivery_status(
            delivery_id,
            "failed",
            attempt_count,
            next_retry_at=next_retry_iso,
            last_error=err_msg,
        )
        return res

    def _compute_next_retry_iso(self, attempt_count: int, now_dt: dt.datetime) -> str:
        idx = min(max(0, attempt_count - 1), len(self.retry_delays) - 1)
        delay_sec = min(120, max(1, int(self.retry_delays[idx])))
        if now_dt.tzinfo is None:
            base = now_dt.replace(tzinfo=dt.timezone.utc)
        else:
            base = now_dt.astimezone(dt.timezone.utc)
        return _format_utc_iso(base + dt.timedelta(seconds=delay_sec))

    @staticmethod
    def _safe_send(provider: NotificationProvider, msg: NotificationMessage) -> DeliveryResult:
        try:
            res = provider.send(msg)
            if isinstance(res, DeliveryResult):
                return res
            return DeliveryResult(ok=bool(res))
        except Exception as exc:
            return DeliveryResult(ok=False, retryable=True, error=str(exc)[:200])
