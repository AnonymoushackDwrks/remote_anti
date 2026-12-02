"""Application-owned SQLite WAL persistent store for Antigravity Companion."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

from antigravity_companion.adapter.transcript_reader import TranscriptCheckpoint
from antigravity_companion.models import (
    NormalizedEvent,
    NotificationMessage,
    TrackedConversation,
    UserPreferences,
    normalize_rfc3339_utc,
    utc_now_iso,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    source TEXT NOT NULL,
    event_type TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_cid_occurred
    ON events(conversation_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_events_created_at
    ON events(created_at);

CREATE TABLE IF NOT EXISTS conversation_states (
    conversation_id TEXT PRIMARY KEY,
    record_json TEXT NOT NULL,
    state TEXT NOT NULL,
    state_confidence TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    is_baseline INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_conv_states_updated
    ON conversation_states(updated_at DESC);

CREATE TABLE IF NOT EXISTS notification_history (
    notification_id TEXT PRIMARY KEY,
    dedup_key TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    workspace_name TEXT NOT NULL,
    conversation_title TEXT NOT NULL,
    summary TEXT NOT NULL,
    priority TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    duration_sec REAL,
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notif_occurred
    ON notification_history(occurred_at DESC);
CREATE INDEX IF NOT EXISTS idx_notif_created
    ON notification_history(created_at);

CREATE TABLE IF NOT EXISTS delivery_status (
    delivery_id TEXT PRIMARY KEY,
    notification_id TEXT NOT NULL,
    provider_name TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(notification_id) REFERENCES notification_history(notification_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_delivery_due
    ON delivery_status(status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_delivery_notif
    ON delivery_status(notification_id);

CREATE TABLE IF NOT EXISTS user_preferences (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS monitoring_checkpoints (
    checkpoint_key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class CompanionStore:
    """Thread-safe SQLite WAL persistence owned strictly by Antigravity Companion."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=5.0,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(SCHEMA_SQL)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> CompanionStore:
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def insert_event(self, event: NormalizedEvent) -> bool:
        now = utc_now_iso()
        payload_json = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO events
                    (event_id, conversation_id, source, event_type, occurred_at, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.conversation_id,
                    event.source,
                    event.event_type,
                    event.occurred_at,
                    payload_json,
                    now,
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def insert_events_batch(self, events: list[NormalizedEvent]) -> int:
        if not events:
            return 0
        now = utc_now_iso()
        rows = [
            (
                ev.event_id,
                ev.conversation_id,
                ev.source,
                ev.event_type,
                ev.occurred_at,
                json.dumps(ev.to_dict(), ensure_ascii=False, separators=(",", ":")),
                now,
            )
            for ev in events
        ]
        inserted = 0
        with self._lock:
            with self._conn:
                for row in rows:
                    cur = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO events
                            (event_id, conversation_id, source, event_type, occurred_at, payload_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        row,
                    )
                    inserted += cur.rowcount
        return inserted

    def list_events(
        self,
        *,
        conversation_id: str | None = None,
        limit: int = 100,
    ) -> list[NormalizedEvent]:
        with self._lock:
            if conversation_id:
                rows = self._conn.execute(
                    "SELECT payload_json FROM events WHERE conversation_id = ? "
                    "ORDER BY occurred_at DESC, rowid DESC LIMIT ?",
                    (conversation_id, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload_json FROM events ORDER BY occurred_at DESC, rowid DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        out: list[NormalizedEvent] = []
        for r in rows:
            try:
                out.append(NormalizedEvent.from_dict(json.loads(r["payload_json"])))
            except Exception:
                continue
        return out

    # ------------------------------------------------------------------
    # Conversation States
    # ------------------------------------------------------------------

    def upsert_conversation(self, conv: TrackedConversation) -> None:
        record_json = json.dumps(conv.to_dict(), ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO conversation_states
                    (conversation_id, record_json, state, state_confidence, updated_at, is_baseline)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    record_json = excluded.record_json,
                    state = excluded.state,
                    state_confidence = excluded.state_confidence,
                    updated_at = excluded.updated_at,
                    is_baseline = excluded.is_baseline
                """,
                (
                    conv.conversation_id,
                    record_json,
                    conv.state.value,
                    conv.state_confidence.value,
                    conv.updated_at,
                    1 if conv.is_historical_baseline else 0,
                ),
            )
            self._conn.commit()

    def upsert_conversations_batch(self, convs: list[TrackedConversation]) -> None:
        if not convs:
            return
        rows = [
            (
                c.conversation_id,
                json.dumps(c.to_dict(), ensure_ascii=False, separators=(",", ":")),
                c.state.value,
                c.state_confidence.value,
                c.updated_at,
                1 if c.is_historical_baseline else 0,
            )
            for c in convs
        ]
        with self._lock:
            with self._conn:
                self._conn.executemany(
                    """
                    INSERT INTO conversation_states
                        (conversation_id, record_json, state, state_confidence, updated_at, is_baseline)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        record_json = excluded.record_json,
                        state = excluded.state,
                        state_confidence = excluded.state_confidence,
                        updated_at = excluded.updated_at,
                        is_baseline = excluded.is_baseline
                    """,
                    rows,
                )

    def get_conversation(self, conversation_id: str) -> TrackedConversation | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT record_json FROM conversation_states WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        if not row:
            return None
        return TrackedConversation.from_dict(json.loads(row["record_json"]))

    def list_conversations(
        self,
        *,
        include_baseline: bool = True,
        limit: int = 500,
    ) -> list[TrackedConversation]:
        with self._lock:
            if include_baseline:
                rows = self._conn.execute(
                    "SELECT record_json FROM conversation_states ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT record_json FROM conversation_states WHERE is_baseline = 0 "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        out: list[TrackedConversation] = []
        for r in rows:
            try:
                out.append(TrackedConversation.from_dict(json.loads(r["record_json"])))
            except Exception:
                continue
        return out

    # ------------------------------------------------------------------
    # Monitoring Checkpoints
    # ------------------------------------------------------------------

    def get_checkpoint(self, checkpoint_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM monitoring_checkpoints WHERE checkpoint_key = ?",
                (checkpoint_key,),
            ).fetchone()
        if not row:
            return None
        try:
            loaded = json.loads(row["value_json"])
            return loaded if isinstance(loaded, dict) else None
        except json.JSONDecodeError:
            return None

    def set_checkpoint(self, checkpoint_key: str, value: dict[str, Any]) -> None:
        now = utc_now_iso()
        value_json = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO monitoring_checkpoints (checkpoint_key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(checkpoint_key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (checkpoint_key, value_json, now),
            )
            self._conn.commit()

    @staticmethod
    def transcript_checkpoint_key(app_data_dir: str, cid: str, file_kind: str = "transcript") -> str:
        return f"transcript:{app_data_dir}:{cid}:{file_kind}"

    def get_transcript_checkpoint(
        self, app_data_dir: str, cid: str, file_kind: str = "transcript"
    ) -> TranscriptCheckpoint | None:
        raw = self.get_checkpoint(self.transcript_checkpoint_key(app_data_dir, cid, file_kind))
        if raw is None:
            return None
        return TranscriptCheckpoint.from_dict(raw)

    def set_transcript_checkpoint(
        self,
        app_data_dir: str,
        cid: str,
        checkpoint: TranscriptCheckpoint,
        file_kind: str = "transcript",
    ) -> None:
        self.set_checkpoint(
            self.transcript_checkpoint_key(app_data_dir, cid, file_kind),
            checkpoint.to_dict(),
        )

    # ------------------------------------------------------------------
    # Notifications & Delivery Status (for M2 / M3)
    # ------------------------------------------------------------------

    def has_notification_dedup(self, dedup_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM notification_history WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()
        return row is not None

    def record_notification(self, msg: NotificationMessage) -> bool:
        now = utc_now_iso()
        occurred_at = normalize_rfc3339_utc(msg.timestamp, fallback=msg.timestamp)
        meta_json = json.dumps(msg.metadata, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO notification_history
                    (notification_id, dedup_key, category, conversation_id, workspace_name,
                     conversation_title, summary, priority, occurred_at, duration_sec,
                     metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg.notification_id,
                    msg.dedup_key,
                    msg.category.value,
                    msg.conversation_id,
                    msg.workspace_name,
                    msg.conversation_title,
                    msg.short_description,
                    msg.priority,
                    occurred_at,
                    msg.execution_duration_sec,
                    meta_json,
                    now,
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_notifications(
        self,
        *,
        since: str | None = None,
        limit: int = 100,
    ) -> list[NotificationMessage]:
        with self._lock:
            if since:
                # Support either ISO timestamp or notification_id cursor
                row = self._conn.execute(
                    "SELECT occurred_at, rowid FROM notification_history WHERE notification_id = ?",
                    (since,),
                ).fetchone()
                if row:
                    since_ts = str(row["occurred_at"])
                    since_rowid = int(row["rowid"])
                    rows = self._conn.execute(
                        """
                        SELECT notification_id, dedup_key, category, conversation_id, workspace_name,
                               conversation_title, summary, priority, occurred_at, duration_sec, metadata_json
                        FROM notification_history
                        WHERE (occurred_at > ? OR (occurred_at = ? AND rowid > ?))
                        ORDER BY occurred_at ASC, rowid ASC
                        LIMIT ?
                        """,
                        (since_ts, since_ts, since_rowid, limit),
                    ).fetchall()
                else:
                    since_ts = normalize_rfc3339_utc(since, fallback=since)
                    rows = self._conn.execute(
                        """
                        SELECT notification_id, dedup_key, category, conversation_id, workspace_name,
                               conversation_title, summary, priority, occurred_at, duration_sec, metadata_json
                        FROM notification_history
                        WHERE occurred_at > ?
                        ORDER BY occurred_at ASC, rowid ASC
                        LIMIT ?
                        """,
                        (since_ts, limit),
                    ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT notification_id, dedup_key, category, conversation_id, workspace_name,
                           conversation_title, summary, priority, occurred_at, duration_sec, metadata_json
                    FROM notification_history
                    ORDER BY occurred_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        out: list[NotificationMessage] = []
        for r in rows:
            try:
                out.append(
                    NotificationMessage.from_dict(
                        {
                            "notification_id": r["notification_id"],
                            "dedup_key": r["dedup_key"],
                            "category": r["category"],
                            "conversation_id": r["conversation_id"],
                            "workspace_name": r["workspace_name"],
                            "conversation_title": r["conversation_title"],
                            "short_description": r["summary"],
                            "priority": r["priority"],
                            "timestamp": r["occurred_at"],
                            "execution_duration_sec": r["duration_sec"],
                            "metadata": json.loads(r["metadata_json"]),
                        }
                    )
                )
            except Exception:
                continue
        return out

    def get_notification(self, notification_id: str) -> NotificationMessage | None:
        with self._lock:
            r = self._conn.execute(
                """
                SELECT notification_id, dedup_key, category, conversation_id, workspace_name,
                       conversation_title, summary, priority, occurred_at, duration_sec, metadata_json
                FROM notification_history WHERE notification_id = ?
                """,
                (notification_id,),
            ).fetchone()
        if not r:
            return None
        return NotificationMessage.from_dict(
            {
                "notification_id": r["notification_id"],
                "dedup_key": r["dedup_key"],
                "category": r["category"],
                "conversation_id": r["conversation_id"],
                "workspace_name": r["workspace_name"],
                "conversation_title": r["conversation_title"],
                "short_description": r["summary"],
                "priority": r["priority"],
                "timestamp": r["occurred_at"],
                "execution_duration_sec": r["duration_sec"],
                "metadata": json.loads(r["metadata_json"]),
            }
        )

    def enqueue_delivery(
        self,
        delivery_id: str,
        notification_id: str,
        provider_name: str,
        *,
        status: str = "pending",
        attempt_count: int = 0,
        next_retry_at: str | None = None,
        last_error: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO delivery_status
                    (delivery_id, notification_id, provider_name, status, attempt_count,
                     next_retry_at, last_error, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    notification_id,
                    provider_name,
                    status,
                    attempt_count,
                    next_retry_at,
                    last_error,
                    now,
                ),
            )
            self._conn.commit()

    def update_delivery_status(
        self,
        delivery_id: str,
        status: str,
        attempt_count: int,
        *,
        next_retry_at: str | None = None,
        last_error: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE delivery_status
                SET status = ?, attempt_count = ?, next_retry_at = ?, last_error = ?, updated_at = ?
                WHERE delivery_id = ?
                """,
                (status, attempt_count, next_retry_at, last_error, now, delivery_id),
            )
            self._conn.commit()

    def ack_notification_deliveries(
        self, notification_id: str, provider_name: str | None = None
    ) -> int:
        now = utc_now_iso()
        with self._lock:
            if provider_name:
                cur = self._conn.execute(
                    """
                    UPDATE delivery_status
                    SET status = 'sent', next_retry_at = NULL, updated_at = ?
                    WHERE notification_id = ? AND provider_name = ?
                    """,
                    (now, notification_id, provider_name),
                )
            else:
                cur = self._conn.execute(
                    """
                    UPDATE delivery_status
                    SET status = 'sent', next_retry_at = NULL, updated_at = ?
                    WHERE notification_id = ?
                    """,
                    (now, notification_id),
                )
            self._conn.commit()
            return cur.rowcount

    def list_due_deliveries(
        self, now_iso: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        now_val = now_iso or utc_now_iso()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT delivery_id, notification_id, provider_name, status,
                       attempt_count, next_retry_at, last_error, updated_at
                FROM delivery_status
                WHERE status IN ('pending', 'failed')
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (now_val, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_delivery_statuses(self, notification_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT delivery_id, notification_id, provider_name, status,
                       attempt_count, next_retry_at, last_error, updated_at
                FROM delivery_status
                WHERE notification_id = ?
                ORDER BY provider_name ASC
                """,
                (notification_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # User Preferences
    # ------------------------------------------------------------------

    def get_preference(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value_json FROM user_preferences WHERE key = ?",
                (key,),
            ).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value_json"])
        except json.JSONDecodeError:
            return default

    def set_preference(self, key: str, value: Any) -> None:
        now = utc_now_iso()
        val_json = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO user_preferences (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, val_json, now),
            )
            self._conn.commit()

    def get_user_preferences(self) -> UserPreferences:
        raw = self.get_preference("notification_preferences")
        return UserPreferences.from_dict(raw if isinstance(raw, dict) else None)

    def set_user_preferences(self, prefs: UserPreferences) -> None:
        prefs.updated_at = utc_now_iso()
        self.set_preference("notification_preferences", prefs.to_dict())

    # ------------------------------------------------------------------
    # Bounded Retention
    # ------------------------------------------------------------------

    def prune_old_records(
        self,
        *,
        retention_days: int = 14,
        max_events: int = 20000,
        max_notifications: int = 5000,
    ) -> dict[str, int]:
        cutoff = (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=max(1, retention_days))
        ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        deleted_events = 0
        deleted_notifs = 0
        with self._lock:
            with self._conn:
                cur1 = self._conn.execute(
                    "DELETE FROM events WHERE created_at < ?",
                    (cutoff,),
                )
                deleted_events += cur1.rowcount

                total_ev = self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                if max_events >= 0 and total_ev > max_events:
                    excess = total_ev - max_events
                    cur2 = self._conn.execute(
                        """
                        DELETE FROM events WHERE rowid IN (
                            SELECT rowid FROM events ORDER BY occurred_at ASC, rowid ASC LIMIT ?
                        )
                        """,
                        (excess,),
                    )
                    deleted_events += cur2.rowcount

                total_nf = self._conn.execute("SELECT COUNT(*) FROM notification_history").fetchone()[0]
                if max_notifications >= 0 and total_nf > max_notifications:
                    excess_nf = total_nf - max_notifications
                    cur3 = self._conn.execute(
                        """
                        DELETE FROM notification_history WHERE rowid IN (
                            SELECT rowid FROM notification_history ORDER BY occurred_at ASC, rowid ASC LIMIT ?
                        )
                        """,
                        (excess_nf,),
                    )
                    deleted_notifs += cur3.rowcount

        return {
            "deleted_events": deleted_events,
            "deleted_notifications": deleted_notifs,
        }
