"""Normalized domain models, enums, observer protocol, and notification schemas."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import datetime as dt
from enum import Enum
from typing import Any, Protocol, runtime_checkable


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_timestamp_utc(value: str | None) -> dt.datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.startswith("0001-01-01"):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Handle fractional seconds > 6 digits emitted by Go (e.g. 7 digits ".2548997+00:00")
    if "." in text:
        head, tail = text.split(".", 1)
        tz_idx = -1
        for sep in ("+", "-"):
            idx = tail.find(sep)
            if idx != -1:
                tz_idx = idx
                break
        if tz_idx != -1:
            frac = tail[:tz_idx][:6]
            tz = tail[tz_idx:]
            text = f"{head}.{frac}{tz}"
        else:
            text = f"{head}.{tail[:6]}"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def normalize_rfc3339_utc(value: str | None, fallback: str | None = None) -> str:
    parsed = parse_timestamp_utc(value)
    if parsed is not None:
        return parsed.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if fallback is not None:
        return fallback
    return utc_now_iso()


class ConversationState(str, Enum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    GENERATING_RESPONSE = "GENERATING_RESPONSE"
    EXECUTING_TOOL = "EXECUTING_TOOL"
    WAITING_FOR_USER_INPUT = "WAITING_FOR_USER_INPUT"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
    WAITING_FOR_ARTIFACT_REVIEW = "WAITING_FOR_ARTIFACT_REVIEW"
    BACKGROUND_TASK_RUNNING = "BACKGROUND_TASK_RUNNING"
    RESPONSE_COMPLETED = "RESPONSE_COMPLETED"
    TASK_COMPLETED = "TASK_COMPLETED"
    CANCELLED = "CANCELLED"
    ERROR = "ERROR"
    OFFLINE = "OFFLINE"
    UNKNOWN = "UNKNOWN"


ACTIVE_STATES = frozenset(
    {
        ConversationState.RUNNING,
        ConversationState.GENERATING_RESPONSE,
        ConversationState.EXECUTING_TOOL,
        ConversationState.WAITING_FOR_USER_INPUT,
        ConversationState.WAITING_FOR_APPROVAL,
        ConversationState.WAITING_FOR_ARTIFACT_REVIEW,
        ConversationState.BACKGROUND_TASK_RUNNING,
    }
)

ATTENTION_STATES = frozenset(
    {
        ConversationState.WAITING_FOR_USER_INPUT,
        ConversationState.WAITING_FOR_APPROVAL,
        ConversationState.WAITING_FOR_ARTIFACT_REVIEW,
        ConversationState.ERROR,
    }
)


class StateConfidence(str, Enum):
    CONFIRMED = "confirmed"
    INFERRED = "inferred"
    UNCERTAIN = "uncertain"


class AgentPlatform(str, Enum):
    ANTIGRAVITY_IDE = "antigravity_ide"
    ANTIGRAVITY_DESKTOP = "antigravity_desktop"
    ANTIGRAVITY_CLI = "antigravity_cli"
    UNKNOWN = "unknown"


class NotificationCategory(str, Enum):
    RESPONSE_COMPLETED = "response_completed"
    TASK_COMPLETED = "task_completed"
    USER_INPUT_REQUIRED = "user_input_required"
    APPROVAL_REQUIRED = "approval_required"
    ERROR = "error"
    CANCELLATION = "cancellation"
    CONNECTION_LOST = "connection_lost"


@dataclass(slots=True)
class ChecklistCounts:
    total: int = 0
    done: int = 0
    in_progress: int = 0
    pending: int = 0
    skipped: int = 0
    failed: int = 0

    @property
    def is_all_finished(self) -> bool:
        return (
            self.total > 0
            and self.pending == 0
            and self.in_progress == 0
            and self.failed == 0
            and (self.done + self.skipped) == self.total
        )

    def to_dict(self) -> dict[str, int]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ChecklistCounts | None:
        if not data:
            return None
        return cls(
            total=int(data.get("total", 0)),
            done=int(data.get("done", 0)),
            in_progress=int(data.get("in_progress", 0)),
            pending=int(data.get("pending", 0)),
            skipped=int(data.get("skipped", 0)),
            failed=int(data.get("failed", 0)),
        )


@dataclass(slots=True)
class TrackedConversation:
    conversation_id: str
    title: str = "Untitled conversation"
    workspace_name: str = "unknown"
    workspace_uri: str = ""
    agent_platform: AgentPlatform = AgentPlatform.UNKNOWN
    app_data_dir: str = "antigravity"
    model_name: str | None = None
    state: ConversationState = ConversationState.UNKNOWN
    state_confidence: StateConfidence = StateConfidence.UNCERTAIN
    state_reason: str = ""
    current_activity: str | None = None
    start_time: str | None = None
    last_activity_time: str = field(default_factory=utc_now_iso)
    elapsed_execution_sec: float | None = None
    background_task_status: str = "none"  # "none" | "running" | "completed"
    latest_event_id: str | None = None
    latest_event_type: str | None = None
    latest_error: str | None = None
    checklist_counts: ChecklistCounts | None = None
    parent_conversation_id: str | None = None
    is_historical_baseline: bool = False
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["agent_platform"] = self.agent_platform.value
        d["state"] = self.state.value
        d["state_confidence"] = self.state_confidence.value
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrackedConversation:
        return cls(
            conversation_id=str(data["conversation_id"]),
            title=str(data.get("title") or "Untitled conversation"),
            workspace_name=str(data.get("workspace_name") or "unknown"),
            workspace_uri=str(data.get("workspace_uri") or ""),
            agent_platform=AgentPlatform(data.get("agent_platform") or AgentPlatform.UNKNOWN.value),
            app_data_dir=str(data.get("app_data_dir") or "antigravity"),
            model_name=data.get("model_name"),
            state=ConversationState(data.get("state") or ConversationState.UNKNOWN.value),
            state_confidence=StateConfidence(data.get("state_confidence") or StateConfidence.UNCERTAIN.value),
            state_reason=str(data.get("state_reason") or ""),
            current_activity=data.get("current_activity"),
            start_time=data.get("start_time"),
            last_activity_time=str(data.get("last_activity_time") or utc_now_iso()),
            elapsed_execution_sec=data.get("elapsed_execution_sec"),
            background_task_status=str(data.get("background_task_status") or "none"),
            latest_event_id=data.get("latest_event_id"),
            latest_event_type=data.get("latest_event_type"),
            latest_error=data.get("latest_error"),
            checklist_counts=ChecklistCounts.from_dict(data.get("checklist_counts")),
            parent_conversation_id=data.get("parent_conversation_id"),
            is_historical_baseline=bool(data.get("is_historical_baseline", False)),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
        )


@dataclass(slots=True)
class NormalizedEvent:
    event_id: str
    source: str  # "hook" | "sqlite_poll" | "transcript_poll" | "liveness" | "reconciler"
    event_type: str
    conversation_id: str
    workspace_name: str
    workspace_uri: str
    agent_platform: str
    occurred_at: str
    turn_anchor: str
    sequence_key: str
    payload_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NormalizedEvent:
        return cls(
            event_id=str(data["event_id"]),
            source=str(data["source"]),
            event_type=str(data["event_type"]),
            conversation_id=str(data["conversation_id"]),
            workspace_name=str(data.get("workspace_name") or "unknown"),
            workspace_uri=str(data.get("workspace_uri") or ""),
            agent_platform=str(data.get("agent_platform") or AgentPlatform.UNKNOWN.value),
            occurred_at=str(data.get("occurred_at") or utc_now_iso()),
            turn_anchor=str(data.get("turn_anchor") or "0"),
            sequence_key=str(data.get("sequence_key") or ""),
            payload_summary=dict(data.get("payload_summary") or {}),
        )


@dataclass(slots=True)
class SurfaceCapability:
    surface_name: str
    app_data_dir: str
    installed: bool
    version: str | None = None
    status: str = "absent"  # "compatible" | "degraded" | "incompatible" | "absent"
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CompatibilityReport:
    overall_status: str  # "compatible" | "degraded" | "incompatible"
    surfaces: list[SurfaceCapability] = field(default_factory=list)
    schema_warnings: list[str] = field(default_factory=list)
    unsupported_reasons: list[str] = field(default_factory=list)
    checked_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status,
            "surfaces": [s.to_dict() for s in self.surfaces],
            "schema_warnings": list(self.schema_warnings),
            "unsupported_reasons": list(self.unsupported_reasons),
            "checked_at": self.checked_at,
        }


@dataclass(slots=True)
class NotificationMessage:
    notification_id: str
    dedup_key: str
    category: NotificationCategory
    priority: str  # "high" | "default" | "low"
    workspace_name: str
    conversation_title: str
    short_description: str
    timestamp: str
    execution_duration_sec: float | None
    conversation_id: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if len(self.short_description) > 160:
            self.short_description = self.short_description[:157] + "..."

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["category"] = self.category.value
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NotificationMessage:
        return cls(
            notification_id=str(data["notification_id"]),
            dedup_key=str(data["dedup_key"]),
            category=NotificationCategory(data["category"]),
            priority=str(data.get("priority") or "default"),
            workspace_name=str(data.get("workspace_name") or "unknown"),
            conversation_title=str(data.get("conversation_title") or "Untitled conversation"),
            short_description=str(data.get("short_description") or ""),
            timestamp=str(data.get("timestamp") or utc_now_iso()),
            execution_duration_sec=data.get("execution_duration_sec"),
            conversation_id=str(data["conversation_id"]),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(slots=True)
class QuietHoursConfig:
    enabled: bool = False
    start_hhmm: str = "23:00"
    end_hhmm: str = "07:00"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> QuietHoursConfig:
        if not data:
            return cls()
        return cls(
            enabled=bool(data.get("enabled", False)),
            start_hhmm=str(data.get("start_hhmm", "23:00")),
            end_hhmm=str(data.get("end_hhmm", "07:00")),
        )


def default_category_toggles() -> dict[str, bool]:
    return {cat.value: True for cat in NotificationCategory}


@dataclass(slots=True)
class UserPreferences:
    categories: dict[str, bool] = field(default_factory=default_category_toggles)
    notify_recoverable_errors: bool = False
    notify_subagents: bool = True
    quiet_hours: QuietHoursConfig = field(default_factory=QuietHoursConfig)
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "categories": dict(self.categories),
            "notify_recoverable_errors": self.notify_recoverable_errors,
            "notify_subagents": self.notify_subagents,
            "quiet_hours": self.quiet_hours.to_dict(),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> UserPreferences:
        if not data:
            return cls()
        cats = default_category_toggles()
        raw_cats = data.get("categories") or {}
        if isinstance(raw_cats, dict):
            for k, v in raw_cats.items():
                if k in cats:
                    cats[k] = bool(v)
        return cls(
            categories=cats,
            notify_recoverable_errors=bool(data.get("notify_recoverable_errors", False)),
            notify_subagents=bool(data.get("notify_subagents", True)),
            quiet_hours=QuietHoursConfig.from_dict(data.get("quiet_hours")),
            updated_at=str(data.get("updated_at") or utc_now_iso()),
        )


@runtime_checkable
class EventSink(Protocol):
    """Observer seam wired by MonitorLoop -> NotificationEngine / CommsDispatchProvider."""

    def on_event(self, event: NormalizedEvent, conversation: TrackedConversation) -> None:
        ...

    def on_state_change(
        self,
        previous: TrackedConversation | None,
        current: TrackedConversation,
        event: NormalizedEvent,
    ) -> None:
        ...

    def on_health_warning(self, report: CompatibilityReport) -> None:
        ...
