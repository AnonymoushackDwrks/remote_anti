"""Tests for Layer B SQLite WAL persistent store (`CompanionStore`)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
import sqlite3

from antigravity_companion.adapter.transcript_reader import TranscriptCheckpoint
from antigravity_companion.models import (
    AgentPlatform,
    ChecklistCounts,
    ConversationState,
    NormalizedEvent,
    NotificationCategory,
    NotificationMessage,
    QuietHoursConfig,
    StateConfidence,
    TrackedConversation,
    UserPreferences,
)
from antigravity_companion.storage.db import CompanionStore


def test_store_creates_all_six_tables_in_wal_mode(tmp_path: Path) -> None:
    db_path = tmp_path / "companion.db"
    with CompanionStore(db_path) as store:
        assert store.db_path == db_path

    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(mode).lower() == "wal"
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        expected = {
            "events",
            "conversation_states",
            "notification_history",
            "delivery_status",
            "user_preferences",
            "monitoring_checkpoints",
        }
        assert expected.issubset(tables)
    finally:
        conn.close()


def test_idempotent_event_insertion_and_queries(companion_store: CompanionStore) -> None:
    ev = NormalizedEvent(
        event_id="ev-deterministic-1",
        source="hook",
        event_type="response_completed",
        conversation_id="cid-1",
        workspace_name="sample_repo",
        workspace_uri="file:///c:/work/sample_repo",
        agent_platform="antigravity_cli",
        occurred_at="2026-12-01T10:00:00Z",
        turn_anchor="1",
        sequence_key="Stop:1:IDLE",
        payload_summary={"fully_idle": True},
    )
    assert companion_store.insert_event(ev) is True
    assert companion_store.insert_event(ev) is False  # Duplicate event_id ignored

    events = companion_store.list_events(conversation_id="cid-1")
    assert len(events) == 1
    assert events[0].event_id == "ev-deterministic-1"


def test_conversation_states_and_checkpoints_persist_across_restart(tmp_path: Path) -> None:
    """Scenario 15 persistence verification across store close & reopen."""
    db_path = tmp_path / "companion.db"
    conv = TrackedConversation(
        conversation_id="cid-persist",
        title="Refactor auth",
        workspace_name="sample_repo",
        workspace_uri="file:///c:/work/sample_repo",
        agent_platform=AgentPlatform.ANTIGRAVITY_IDE,
        app_data_dir="antigravity",
        model_name="gemini-3.5-flash-lite",
        state=ConversationState.TASK_COMPLETED,
        state_confidence=StateConfidence.CONFIRMED,
        state_reason="Stop(fullyIdle=True)",
        checklist_counts=ChecklistCounts(total=2, done=2),
        is_historical_baseline=False,
    )
    cp = TranscriptCheckpoint(byte_offset=1024, file_size=1024, mtime_ns=999, last_step_index=5)

    with CompanionStore(db_path) as store1:
        store1.upsert_conversation(conv)
        store1.set_transcript_checkpoint("antigravity", "cid-persist", cp)

    with CompanionStore(db_path) as store2:
        restored = store2.get_conversation("cid-persist")
        assert restored is not None
        assert restored.state == ConversationState.TASK_COMPLETED
        assert restored.checklist_counts is not None
        assert restored.checklist_counts.done == 2
        restored_cp = store2.get_transcript_checkpoint("antigravity", "cid-persist")
        assert restored_cp is not None
        assert restored_cp.byte_offset == 1024
        assert restored_cp.last_step_index == 5


def test_notification_history_dedup_delivery_and_preferences(companion_store: CompanionStore) -> None:
    msg1 = NotificationMessage(
        notification_id="n-1",
        dedup_key="task_completed:cid-1:1:IDLE",
        category=NotificationCategory.TASK_COMPLETED,
        priority="default",
        workspace_name="sample_repo",
        conversation_title="Task A",
        short_description="Task completed (2/2 steps done)",
        timestamp="2026-12-01T10:00:00Z",
        execution_duration_sec=4.2,
        conversation_id="cid-1",
        metadata={"state": "TASK_COMPLETED"},
    )
    msg1_dup = NotificationMessage(
        notification_id="n-1-different-uuid",
        dedup_key="task_completed:cid-1:1:IDLE",
        category=NotificationCategory.TASK_COMPLETED,
        priority="default",
        workspace_name="sample_repo",
        conversation_title="Task A",
        short_description="Duplicate attempt",
        timestamp="2026-12-01T10:00:01Z",
        execution_duration_sec=4.2,
        conversation_id="cid-1",
    )
    msg2 = NotificationMessage(
        notification_id="n-2",
        dedup_key="error:cid-2:3:ERROR",
        category=NotificationCategory.ERROR,
        priority="high",
        workspace_name="sample_repo",
        conversation_title="Task B",
        short_description="Execution failed",
        timestamp="2026-12-01T10:05:00Z",
        execution_duration_sec=1.5,
        conversation_id="cid-2",
    )

    assert companion_store.record_notification(msg1) is True
    assert companion_store.record_notification(msg1_dup) is False  # dedup_key UNIQUE enforced
    assert companion_store.record_notification(msg2) is True

    since_list = companion_store.list_notifications(since="n-1")
    assert [m.notification_id for m in since_list] == ["n-2"]

    # Same-timestamp cursor pagination must never skip subsequent notifications
    msg_same_1 = NotificationMessage(
        notification_id="n-same-1",
        dedup_key="dk-same-1",
        category=NotificationCategory.RESPONSE_COMPLETED,
        priority="default",
        workspace_name="sample_repo",
        conversation_title="Same TS 1",
        short_description="First at exact timestamp",
        timestamp="2026-12-01T11:00:00Z",
        execution_duration_sec=1.0,
        conversation_id="cid-same",
    )
    msg_same_2 = NotificationMessage(
        notification_id="n-same-2",
        dedup_key="dk-same-2",
        category=NotificationCategory.RESPONSE_COMPLETED,
        priority="default",
        workspace_name="sample_repo",
        conversation_title="Same TS 2",
        short_description="Second at exact same timestamp",
        timestamp="2026-12-01T11:00:00.000000Z",
        execution_duration_sec=1.0,
        conversation_id="cid-same",
    )
    msg_same_3 = NotificationMessage(
        notification_id="n-same-3",
        dedup_key="dk-same-3",
        category=NotificationCategory.RESPONSE_COMPLETED,
        priority="default",
        workspace_name="sample_repo",
        conversation_title="Same TS 3",
        short_description="Third at fractional timestamp",
        timestamp="2026-12-01T11:00:00.500000Z",
        execution_duration_sec=1.0,
        conversation_id="cid-same",
    )
    assert companion_store.record_notification(msg_same_1) is True
    assert companion_store.record_notification(msg_same_2) is True
    assert companion_store.record_notification(msg_same_3) is True

    after_same_1 = companion_store.list_notifications(since="n-same-1")
    assert [m.notification_id for m in after_same_1] == ["n-same-2", "n-same-3"]

    after_iso = companion_store.list_notifications(since="2026-12-01T11:00:00Z")
    assert [m.notification_id for m in after_iso] == ["n-same-3"]

    companion_store.enqueue_delivery("del-1", "n-1", "local_test")
    due = companion_store.list_due_deliveries()
    assert len(due) == 1
    companion_store.update_delivery_status(
        "del-1", "failed", 1, next_retry_at="2026-12-01T10:00:02Z", last_error="timeout"
    )
    assert companion_store.ack_notification_deliveries("n-1", "local_test") == 1
    assert companion_store.list_due_deliveries() == []

    prefs = UserPreferences(
        notify_recoverable_errors=True,
        notify_subagents=False,
        quiet_hours=QuietHoursConfig(enabled=True, start_hhmm="22:30", end_hhmm="06:30"),
    )
    companion_store.set_user_preferences(prefs)
    loaded_prefs = companion_store.get_user_preferences()
    assert loaded_prefs.notify_recoverable_errors is True
    assert loaded_prefs.notify_subagents is False
    assert loaded_prefs.quiet_hours.enabled is True
    assert loaded_prefs.quiet_hours.start_hhmm == "22:30"


def test_bounded_retention_pruning(companion_store: CompanionStore) -> None:
    # Insert 10 events and 6 notifications, prune to max_events=4, max_notifications=2
    for i in range(10):
        companion_store.insert_event(
            NormalizedEvent(
                event_id=f"ev-{i:02d}",
                source="hook",
                event_type="tool_finished",
                conversation_id="cid-prune",
                workspace_name="repo",
                workspace_uri="file:///c:/work/repo",
                agent_platform="antigravity_cli",
                occurred_at=f"2026-12-01T10:{i:02d}:00Z",
                turn_anchor="1",
                sequence_key=f"s:{i}",
            )
        )
    for i in range(6):
        companion_store.record_notification(
            NotificationMessage(
                notification_id=f"nf-{i:02d}",
                dedup_key=f"dk-{i:02d}",
                category=NotificationCategory.RESPONSE_COMPLETED,
                priority="default",
                workspace_name="repo",
                conversation_title="Title",
                short_description="Done",
                timestamp=f"2026-12-01T10:{i:02d}:00Z",
                execution_duration_sec=1.0,
                conversation_id="cid-prune",
            )
        )

    # Also insert an old event with backdated created_at
    with companion_store._lock:
        old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)).isoformat().replace("+00:00", "Z")
        companion_store._conn.execute(
            "UPDATE events SET created_at = ? WHERE event_id = 'ev-00'",
            (old_ts,),
        )
        companion_store._conn.commit()

    # Keep active state & checkpoint
    companion_store.upsert_conversation(
        TrackedConversation(conversation_id="cid-prune", state=ConversationState.RUNNING)
    )
    companion_store.set_checkpoint("cp-keep", {"offset": 42})

    res = companion_store.prune_old_records(retention_days=14, max_events=4, max_notifications=2)
    assert res["deleted_events"] == 6
    assert res["deleted_notifications"] == 4
    assert len(companion_store.list_events(limit=50)) == 4
    assert len(companion_store.list_notifications(limit=50)) == 2
    assert companion_store.get_conversation("cid-prune") is not None
    assert companion_store.get_checkpoint("cp-keep") == {"offset": 42}
