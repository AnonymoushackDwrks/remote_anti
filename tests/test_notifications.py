"""Tests for Layer C NotificationEngine, filtering, dedup, backoff retries, and providers."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from unittest import mock

from antigravity_companion.adapter.hook_handler import write_spool_record
from antigravity_companion.config import CompanionConfig
from antigravity_companion.engine.monitor_loop import MonitorLoop
from antigravity_companion.models import (
    AgentPlatform,
    ChecklistCounts,
    CompatibilityReport,
    ConversationState,
    NormalizedEvent,
    NotificationCategory,
    NotificationMessage,
    QuietHoursConfig,
    StateConfidence,
    SurfaceCapability,
    TrackedConversation,
    UserPreferences,
)
from antigravity_companion.notifications import (
    DEFAULT_RETRY_DELAYS,
    DeliveryResult,
    LocalTestProvider,
    NotificationEngine,
    WindowsToastProvider,
    is_quiet_hours_active,
    sanitize_short_text,
    should_notify,
)
from antigravity_companion.storage.db import CompanionStore
from tests.fixtures.builders import (
    create_conversation_db,
    create_summaries_db,
    make_hook_payload,
    write_transcript_jsonl,
)


def _make_conv(
    cid: str = "cid-1",
    *,
    state: ConversationState = ConversationState.RESPONSE_COMPLETED,
    confidence: StateConfidence = StateConfidence.CONFIRMED,
    title: str = "Implement auth",
    workspace_name: str = "sample_repo",
    checklist: ChecklistCounts | None = None,
    bg_status: str = "none",
    parent_cid: str | None = None,
    baseline: bool = False,
    elapsed: float | None = 3.5,
) -> TrackedConversation:
    return TrackedConversation(
        conversation_id=cid,
        title=title,
        workspace_name=workspace_name,
        workspace_uri="file:///c:/work/sample_repo",
        agent_platform=AgentPlatform.ANTIGRAVITY_CLI,
        state=state,
        state_confidence=confidence,
        checklist_counts=checklist,
        background_task_status=bg_status,
        parent_conversation_id=parent_cid,
        is_historical_baseline=baseline,
        elapsed_execution_sec=elapsed,
    )


def _make_event(
    event_type: str,
    *,
    cid: str = "cid-1",
    turn_anchor: str = "1",
    sequence_key: str = "seq-1",
    payload_summary: dict | None = None,
    source: str = "hook",
) -> NormalizedEvent:
    return NormalizedEvent(
        event_id=f"ev-{event_type}-{cid}-{turn_anchor}-{sequence_key}",
        source=source,
        event_type=event_type,
        conversation_id=cid,
        workspace_name="sample_repo",
        workspace_uri="file:///c:/work/sample_repo",
        agent_platform="antigravity_cli",
        occurred_at="2026-12-01T12:00:00Z",
        turn_anchor=turn_anchor,
        sequence_key=sequence_key,
        payload_summary=payload_summary or {},
    )


def test_all_seven_categories_mapping_and_minimal_metadata(
    companion_store: CompanionStore,
    tmp_path: Path,
) -> None:
    jsonl_path = tmp_path / "captured_notifications.jsonl"
    provider = LocalTestProvider(record_path=jsonl_path)
    engine = NotificationEngine(companion_store, providers=[provider])

    # A1: Response completed (background still running)
    conv_bg = _make_conv(
        cid="cid-a1",
        state=ConversationState.BACKGROUND_TASK_RUNNING,
        bg_status="running",
    )
    ev_bg = _make_event(
        "response_completed",
        cid="cid-a1",
        turn_anchor="1",
        payload_summary={"background_active": True, "fully_idle": False},
    )
    engine.on_event(ev_bg, conv_bg)
    engine.on_state_change(None, conv_bg, ev_bg)  # Must deduplicate with on_event

    # A2: Response completed (unfinished checklist)
    chk_incomplete = ChecklistCounts(total=3, done=1, in_progress=1, pending=1)
    conv_inc = _make_conv(cid="cid-a2", checklist=chk_incomplete)
    ev_inc = _make_event(
        "response_completed",
        cid="cid-a2",
        turn_anchor="1",
        payload_summary={"background_active": False, "checklist_counts": chk_incomplete.to_dict()},
    )
    engine.on_event(ev_inc, conv_inc)

    # B: Task completed (verified checklist)
    chk_done = ChecklistCounts(total=3, done=3)
    conv_done = _make_conv(
        cid="cid-b",
        state=ConversationState.TASK_COMPLETED,
        checklist=chk_done,
    )
    ev_done = _make_event(
        "task_completed",
        cid="cid-b",
        turn_anchor="5",
        payload_summary={
            "background_active": False,
            "completion_basis": "checklist_all_finished",
            "checklist_counts": chk_done.to_dict(),
        },
    )
    engine.on_event(ev_done, conv_done)

    # Guard: task_completed event with background_active=True must NEVER emit Category B
    ev_bad_b = _make_event(
        "task_completed",
        cid="cid-bad-b",
        turn_anchor="1",
        payload_summary={"background_active": True, "fully_idle": False},
    )
    engine.on_event(ev_bad_b, _make_conv(cid="cid-bad-b", state=ConversationState.TASK_COMPLETED))

    # C: User input required
    conv_c = _make_conv(cid="cid-c", state=ConversationState.WAITING_FOR_USER_INPUT)
    ev_c = _make_event("user_input_required", cid="cid-c", turn_anchor="step:4")
    engine.on_event(ev_c, conv_c)

    # D1: Approval required (confirmed)
    conv_d1 = _make_conv(
        cid="cid-d1",
        state=ConversationState.WAITING_FOR_APPROVAL,
        confidence=StateConfidence.CONFIRMED,
    )
    ev_d1 = _make_event(
        "approval_required",
        cid="cid-d1",
        turn_anchor="2",
        payload_summary={"attention_level": "confirmed", "step_count": 4},
    )
    engine.on_event(ev_d1, conv_d1)

    # D2: Approval required (uncertain -> possible_attention_required)
    conv_d2 = _make_conv(
        cid="cid-d2",
        state=ConversationState.WAITING_FOR_APPROVAL,
        confidence=StateConfidence.UNCERTAIN,
    )
    ev_d2 = _make_event(
        "approval_required",
        cid="cid-d2",
        turn_anchor="2",
        payload_summary={"attention_level": "possible_attention_required", "stall_sec": 16.0, "step_count": 5},
    )
    engine.on_event(ev_d2, conv_d2)

    # E: Terminal error
    conv_e = _make_conv(cid="cid-e", state=ConversationState.ERROR)
    ev_e = _make_event(
        "execution_error",
        cid="cid-e",
        turn_anchor="1",
        payload_summary={
            "severity": "terminal",
            "termination_reason": "ERROR",
            "error": "SECRET_STDOUT_DUMP def leak_code(): password=12345",
        },
    )
    engine.on_event(ev_e, conv_e)

    # F: Cancellation
    conv_f = _make_conv(cid="cid-f", state=ConversationState.CANCELLED)
    ev_f = _make_event("execution_cancelled", cid="cid-f", turn_anchor="1")
    engine.on_event(ev_f, conv_f)

    # G: Connection / Health warning
    report = CompatibilityReport(
        overall_status="incompatible",
        surfaces=[SurfaceCapability("antigravity_cli", "antigravity-cli", True, "1.5.20", "incompatible")],
        unsupported_reasons=["conversation_summaries missing column status"],
    )
    engine.on_health_warning(report)

    cats = [m.category for m in provider.sent]
    assert cats == [
        NotificationCategory.RESPONSE_COMPLETED,
        NotificationCategory.RESPONSE_COMPLETED,
        NotificationCategory.TASK_COMPLETED,
        NotificationCategory.USER_INPUT_REQUIRED,
        NotificationCategory.APPROVAL_REQUIRED,
        NotificationCategory.APPROVAL_REQUIRED,
        NotificationCategory.ERROR,
        NotificationCategory.CANCELLATION,
        NotificationCategory.CONNECTION_LOST,
    ]

    assert "Background tasks still running" in provider.sent[0].short_description
    assert provider.sent[0].metadata["background_active"] is True
    assert "Checklist: 1/3 done" in provider.sent[1].short_description
    assert provider.sent[1].metadata["checklist_incomplete"] is True
    assert "3/3" in provider.sent[2].short_description
    assert provider.sent[2].metadata["checklist_verified"] is True
    assert provider.sent[4].metadata["attention_confidence"] == "confirmed"
    assert provider.sent[5].metadata["attention_confidence"] == "possible_attention_required"
    assert provider.sent[6].metadata["error_kind"] == "terminal"
    assert provider.sent[6].priority == "high"

    # Minimal metadata check: raw error stdout / code must not leak into sent notifications
    serialized_all = json.dumps([m.to_dict() for m in provider.sent])
    assert "SECRET_STDOUT_DUMP" not in serialized_all
    assert "leak_code" not in serialized_all
    for msg in provider.sent:
        assert len(msg.short_description) <= 160

    # JSONL capture file matches in-memory list
    lines = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == len(provider.sent)


def test_recoverable_vs_terminal_error_filtering_and_dedup(
    companion_store: CompanionStore,
) -> None:
    provider = LocalTestProvider()
    engine = NotificationEngine(companion_store, providers=[provider])
    conv = _make_conv(cid="cid-err", state=ConversationState.RUNNING)

    ev_rec1 = _make_event(
        "tool_error_recoverable",
        cid="cid-err",
        turn_anchor="step:2",
        sequence_key="PostToolUse:step:2:2",
        payload_summary={"severity": "recoverable", "tool_name": "run_command", "error": "exit code 1"},
    )
    # Default: notify_recoverable_errors=False -> suppressed
    engine.on_event(ev_rec1, conv)
    assert provider.count() == 0
    assert engine.last_suppressed_reason == "recoverable_error_suppressed"
    assert companion_store.list_notifications() == []

    # Enable recoverable errors
    prefs = companion_store.get_user_preferences()
    prefs.notify_recoverable_errors = True
    companion_store.set_user_preferences(prefs)

    engine.on_event(ev_rec1, conv)
    assert provider.count() == 1
    assert provider.sent[0].metadata["error_kind"] == "recoverable"
    assert "exit code 1" not in provider.sent[0].short_description

    # Duplicate recoverable error event for same step -> deduplicated
    engine.on_event(ev_rec1, conv)
    assert provider.count() == 1


def test_quiet_hours_same_day_and_midnight_wraparound(
    companion_store: CompanionStore,
) -> None:
    # Overnight wraparound: 22:00 - 07:00
    prefs_overnight = UserPreferences(
        quiet_hours=QuietHoursConfig(enabled=True, start_hhmm="22:00", end_hhmm="07:00")
    )
    assert is_quiet_hours_active(prefs_overnight, dt.datetime(2026, 12, 1, 21, 59)) is False
    assert is_quiet_hours_active(prefs_overnight, dt.datetime(2026, 12, 1, 22, 0)) is True
    assert is_quiet_hours_active(prefs_overnight, dt.datetime(2026, 12, 1, 23, 45)) is True
    assert is_quiet_hours_active(prefs_overnight, dt.datetime(2026, 12, 2, 0, 0)) is True
    assert is_quiet_hours_active(prefs_overnight, dt.datetime(2026, 12, 2, 6, 59)) is True
    assert is_quiet_hours_active(prefs_overnight, dt.datetime(2026, 12, 2, 7, 0)) is False

    # Same-day window: 09:00 - 17:00
    prefs_day = UserPreferences(
        quiet_hours=QuietHoursConfig(enabled=True, start_hhmm="09:00", end_hhmm="17:00")
    )
    assert is_quiet_hours_active(prefs_day, dt.datetime(2026, 12, 1, 8, 59)) is False
    assert is_quiet_hours_active(prefs_day, dt.datetime(2026, 12, 1, 9, 0)) is True
    assert is_quiet_hours_active(prefs_day, dt.datetime(2026, 12, 1, 16, 59)) is True
    assert is_quiet_hours_active(prefs_day, dt.datetime(2026, 12, 1, 17, 0)) is False

    # Engine respects quiet hours
    companion_store.set_user_preferences(prefs_overnight)
    provider = LocalTestProvider()
    engine = NotificationEngine(companion_store, providers=[provider])
    msg = NotificationMessage(
        notification_id="n-qh-1",
        dedup_key="dk-qh-1",
        category=NotificationCategory.RESPONSE_COMPLETED,
        priority="default",
        workspace_name="repo",
        conversation_title="Title",
        short_description="Response completed",
        timestamp="2026-12-01T23:30:00Z",
        execution_duration_sec=1.0,
        conversation_id="cid-qh",
    )
    assert engine.dispatch_notification(msg, now=dt.datetime(2026, 12, 1, 23, 30, tzinfo=dt.timezone.utc)) is False
    assert engine.last_suppressed_reason == "quiet_hours_active"
    assert provider.count() == 0

    assert engine.dispatch_notification(msg, now=dt.datetime(2026, 12, 2, 7, 1, tzinfo=dt.timezone.utc)) is True
    assert provider.count() == 1


def test_category_toggle_and_subagent_filtering(
    companion_store: CompanionStore,
) -> None:
    provider = LocalTestProvider()
    engine = NotificationEngine(companion_store, providers=[provider])

    prefs = UserPreferences(notify_subagents=False)
    prefs.categories[NotificationCategory.CANCELLATION.value] = False
    companion_store.set_user_preferences(prefs)

    # Subagent notification suppressed when notify_subagents=False
    sub_conv = _make_conv(cid="cid-sub", parent_cid="cid-parent")
    sub_ev = _make_event("response_completed", cid="cid-sub", turn_anchor="1")
    engine.on_event(sub_ev, sub_conv)
    assert provider.count() == 0
    assert engine.last_suppressed_reason == "subagent_suppressed"

    # Disabled category suppressed
    root_conv = _make_conv(cid="cid-root", state=ConversationState.CANCELLED)
    cancel_ev = _make_event("execution_cancelled", cid="cid-root", turn_anchor="1")
    engine.on_event(cancel_ev, root_conv)
    assert provider.count() == 0
    assert engine.last_suppressed_reason == "category_disabled:cancellation"

    # Enabled category for root conversation allowed
    done_ev = _make_event("task_completed", cid="cid-root", turn_anchor="2")
    engine.on_event(done_ev, _make_conv(cid="cid-root", state=ConversationState.TASK_COMPLETED))
    assert provider.count() == 1

    # Direct should_notify check
    allowed, reason = should_notify(provider.sent[0], UserPreferences())
    assert allowed is True and reason == "allowed"


def test_dedup_across_restart_and_distinct_turns(
    tmp_companion_config: CompanionConfig,
) -> None:
    msg_t1 = NotificationMessage(
        notification_id="n-t1",
        dedup_key="response_completed:cid-r:1:IDLE",
        category=NotificationCategory.RESPONSE_COMPLETED,
        priority="default",
        workspace_name="repo",
        conversation_title="Multi-turn",
        short_description="Response completed",
        timestamp="2026-12-01T10:00:00Z",
        execution_duration_sec=2.0,
        conversation_id="cid-r",
    )
    msg_t1_dup = NotificationMessage(
        notification_id="n-t1-other-id",
        dedup_key="response_completed:cid-r:1:IDLE",
        category=NotificationCategory.RESPONSE_COMPLETED,
        priority="default",
        workspace_name="repo",
        conversation_title="Multi-turn",
        short_description="Response completed",
        timestamp="2026-12-01T10:00:05Z",
        execution_duration_sec=2.0,
        conversation_id="cid-r",
    )
    msg_t2 = NotificationMessage(
        notification_id="n-t2",
        dedup_key="response_completed:cid-r:3:IDLE",
        category=NotificationCategory.RESPONSE_COMPLETED,
        priority="default",
        workspace_name="repo",
        conversation_title="Multi-turn",
        short_description="Response completed",
        timestamp="2026-12-01T10:01:00Z",
        execution_duration_sec=1.5,
        conversation_id="cid-r",
    )

    p1 = LocalTestProvider()
    with CompanionStore(tmp_companion_config.db_path) as store1:
        eng1 = NotificationEngine(store1, providers=[p1])
        assert eng1.dispatch_notification(msg_t1) is True
        assert eng1.dispatch_notification(msg_t1_dup) is False
    assert p1.count() == 1

    # Restart with fresh store and engine -> Turn 1 duplicate blocked, Turn 2 notifies
    p2 = LocalTestProvider()
    with CompanionStore(tmp_companion_config.db_path) as store2:
        eng2 = NotificationEngine(store2, providers=[p2])
        assert eng2.dispatch_notification(msg_t1_dup) is False
        assert eng2.dispatch_notification(msg_t2) is True
    assert p2.count() == 1
    assert p2.sent[0].notification_id == "n-t2"


def test_exponential_backoff_retries_and_dead_letter(
    companion_store: CompanionStore,
) -> None:
    attempts_counter = {"n": 0}
    fail_until = {"target": 3}

    def _flaky_send(_msg: NotificationMessage) -> DeliveryResult:
        attempts_counter["n"] += 1
        if attempts_counter["n"] < fail_until["target"]:
            return DeliveryResult(ok=False, retryable=True, error="network timeout")
        return DeliveryResult(ok=True)

    flaky = LocalTestProvider(name="flaky_remote", on_send=_flaky_send)
    engine = NotificationEngine(companion_store, providers=[flaky])
    assert engine.retry_delays == DEFAULT_RETRY_DELAYS

    t0 = dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
    msg_recover = NotificationMessage(
        notification_id="n-retry-ok",
        dedup_key="dk-retry-ok",
        category=NotificationCategory.TASK_COMPLETED,
        priority="default",
        workspace_name="repo",
        conversation_title="Retry test",
        short_description="Task completed",
        timestamp="2026-12-01T12:00:00Z",
        execution_duration_sec=1.0,
        conversation_id="cid-retry",
    )

    assert engine.dispatch_notification(msg_recover, now=t0) is True
    statuses = companion_store.get_delivery_statuses("n-retry-ok")
    assert len(statuses) == 1
    assert statuses[0]["status"] == "failed"
    assert statuses[0]["attempt_count"] == 1
    assert statuses[0]["next_retry_at"] == "2026-12-01T12:00:02.000000Z"  # +2s

    # Too early (+1s): nothing due
    assert engine.process_retries(now=t0 + dt.timedelta(seconds=1)) == 0

    # At +2s -> attempt 2 fails, next retry at +5s
    assert engine.process_retries(now=t0 + dt.timedelta(seconds=2)) == 1
    statuses = companion_store.get_delivery_statuses("n-retry-ok")
    assert statuses[0]["status"] == "failed"
    assert statuses[0]["attempt_count"] == 2
    assert statuses[0]["next_retry_at"] == "2026-12-01T12:00:07.000000Z"  # +2s + 5s

    # At +7s -> attempt 3 succeeds -> "sent"
    assert engine.process_retries(now=t0 + dt.timedelta(seconds=7)) == 1
    statuses = companion_store.get_delivery_statuses("n-retry-ok")
    assert statuses[0]["status"] == "sent"
    assert statuses[0]["attempt_count"] == 3
    assert statuses[0]["next_retry_at"] is None
    assert flaky.count() == 1

    # Permanent dead_letter after 6 consecutive retryable failures (exact backoff: 2, 5, 15, 30, 60)
    always_fail = LocalTestProvider(
        name="always_fail",
        on_send=lambda _m: DeliveryResult(ok=False, retryable=True, error="503 unavailable"),
    )
    engine2 = NotificationEngine(companion_store, providers=[always_fail])
    msg_dl = NotificationMessage(
        notification_id="n-dead-letter",
        dedup_key="dk-dead-letter",
        category=NotificationCategory.ERROR,
        priority="high",
        workspace_name="repo",
        conversation_title="Dead letter",
        short_description="Execution failed",
        timestamp="2026-12-01T13:00:00Z",
        execution_duration_sec=1.0,
        conversation_id="cid-dl",
    )
    base = dt.datetime(2026, 12, 1, 13, 0, 0, tzinfo=dt.timezone.utc)
    engine2.dispatch_notification(msg_dl, now=base)  # Attempt 1 -> +2s
    cursor = base
    for expected_delay in (2, 5, 15, 30, 60):
        cursor = cursor + dt.timedelta(seconds=expected_delay)
        assert engine2.process_retries(now=cursor) == 1

    dl_status = companion_store.get_delivery_statuses("n-dead-letter")
    assert dl_status[0]["attempt_count"] == 6
    assert dl_status[0]["status"] == "dead_letter"
    assert dl_status[0]["next_retry_at"] is None
    assert engine2.process_retries(now=cursor + dt.timedelta(seconds=500)) == 0


def test_windows_toast_provider_disabled_and_safe_fallback() -> None:
    # Disabled by default
    toast_default = WindowsToastProvider()
    assert toast_default.enabled is False
    msg = NotificationMessage(
        notification_id="n-toast",
        dedup_key="dk-toast",
        category=NotificationCategory.TASK_COMPLETED,
        priority="default",
        workspace_name="repo",
        conversation_title="Toast test",
        short_description="Task completed",
        timestamp="2026-12-01T12:00:00Z",
        execution_duration_sec=1.0,
        conversation_id="cid-toast",
    )
    res_disabled = toast_default.send(msg)
    assert res_disabled.ok is False
    assert res_disabled.retryable is False

    # Enabled with mocked winotify raising exception -> never crashes
    toast_enabled = WindowsToastProvider(enabled=True)
    with mock.patch("os.name", "nt"), mock.patch(
        "winotify.Notification", side_effect=RuntimeError("headless session")
    ):
        res_err = toast_enabled.send(msg)
    assert res_err.ok is False
    assert res_err.retryable is False
    assert "headless session" in (res_err.error or "")

    # Enabled with working mocked winotify
    mock_toast = mock.MagicMock()
    with mock.patch("os.name", "nt"), mock.patch(
        "winotify.Notification", return_value=mock_toast
    ) as ctor:
        res_ok = toast_enabled.send(msg)
    assert res_ok.ok is True
    ctor.assert_called_once()
    mock_toast.show.assert_called_once()


def test_sanitize_short_text_redacts_secrets_and_bounds_length() -> None:
    raw = "Error token=supersecret123 sk-abcdefghijklmnop " + ("x" * 200)
    cleaned = sanitize_short_text(raw, max_len=160)
    assert "supersecret123" not in cleaned
    assert "sk-abcdefghijklmnop" not in cleaned
    assert "[REDACTED]" in cleaned
    assert len(cleaned) <= 160


def test_monitor_loop_and_notification_engine_end_to_end(
    tmp_companion_config: CompanionConfig,
) -> None:
    """End-to-end M1 MonitorLoop -> M2 NotificationEngine -> LocalTestProvider."""
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    cid_hist = "cid-hist-e2e"
    cid_live = "cid-live-e2e"

    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {"conversation_id": cid_hist, "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2},
        ],
    )

    provider = LocalTestProvider()
    with CompanionStore(tmp_companion_config.db_path) as store1:
        engine1 = NotificationEngine(store1, providers=[provider])
        loop1 = MonitorLoop(tmp_companion_config, store1, sinks=[engine1])
        loop1.run_once()
        # Historical baseline must not notify
        assert provider.count() == 0

        # Live turn: SessionStart -> Stop(fullyIdle=False) -> PostToolUse(error) -> Stop(fullyIdle=True)
        write_transcript_jsonl(
            app_dir / "brain" / cid_live / ".system_generated" / "logs" / "transcript.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "status": "DONE",
                    "content": "Background running",
                    "tool_calls": [
                        {
                            "name": "update_steps",
                            "args": {
                                "steps": [
                                    {"status": "done", "title": "Step 1"},
                                    {"status": "done", "title": "Step 2"},
                                ]
                            },
                        }
                    ],
                },
            ],
        )
        create_conversation_db(
            app_dir / "conversations" / f"{cid_live}.db",
            steps=[{"idx": 0, "step_type": 14, "status": 3}, {"idx": 1, "step_type": 15, "status": 3}],
        )
        create_summaries_db(
            app_dir / "conversation_summaries.db",
            rows=[
                {"conversation_id": cid_hist, "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2},
                {"conversation_id": cid_live, "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2},
            ],
        )

        write_spool_record(
            tmp_companion_config.spool_dir,
            make_hook_payload("SessionStart", cid_live, last_user_input="Run tests please"),
        )
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop1.run_once()

        write_spool_record(
            tmp_companion_config.spool_dir,
            make_hook_payload("PreInvocation", cid_live, initial_num_steps=1, invocation_num=0),
        )
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop1.run_once()

        create_summaries_db(
            app_dir / "conversation_summaries.db",
            rows=[
                {"conversation_id": cid_hist, "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2},
                {"conversation_id": cid_live, "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 1, "step_count": 3},
            ],
        )
        write_spool_record(
            tmp_companion_config.spool_dir,
            make_hook_payload("Stop", cid_live, fully_idle=False, termination_reason="NO_TOOL_CALL"),
        )
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop1.run_once()

        write_spool_record(
            tmp_companion_config.spool_dir,
            make_hook_payload("PostToolUse", cid_live, tool_name="run_command", step_idx=3, error="transient error"),
        )
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop1.run_once()

        create_summaries_db(
            app_dir / "conversation_summaries.db",
            rows=[
                {"conversation_id": cid_hist, "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2},
                {"conversation_id": cid_live, "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 4},
            ],
        )
        write_spool_record(
            tmp_companion_config.spool_dir,
            make_hook_payload("Stop", cid_live, fully_idle=True, termination_reason="NO_TOOL_CALL"),
        )
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="unlocked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop1.run_once()

    # Should have emitted A (background still running) and B (task completed), suppressing recoverable error
    assert [m.category for m in provider.sent] == [
        NotificationCategory.RESPONSE_COMPLETED,
        NotificationCategory.TASK_COMPLETED,
    ]
    assert "Background tasks still running" in provider.sent[0].short_description
    assert "2/2" in provider.sent[1].short_description
    assert "Run tests please" not in provider.sent[0].short_description

    # Restart MonitorLoop + NotificationEngine -> zero duplicate notifications
    provider2 = LocalTestProvider()
    with CompanionStore(tmp_companion_config.db_path) as store2:
        engine2 = NotificationEngine(store2, providers=[provider2])
        loop2 = MonitorLoop(tmp_companion_config, store2, sinks=[engine2])
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="unlocked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop2.run_once()
    assert provider2.count() == 0
