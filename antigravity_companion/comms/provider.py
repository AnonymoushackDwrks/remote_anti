"""CommsDispatchProvider bridging Layer C NotificationEngine -> Layer D WebSocketHub."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from antigravity_companion.models import (
    ACTIVE_STATES,
    ATTENTION_STATES,
    CompatibilityReport,
    NormalizedEvent,
    NotificationMessage,
    TrackedConversation,
    utc_now_iso,
)
from antigravity_companion.notifications.base import DeliveryResult

if TYPE_CHECKING:
    from antigravity_companion.comms.server import WebSocketHub
    from antigravity_companion.storage.db import CompanionStore


class CommsDispatchProvider:
    """Layer C NotificationProvider + optional EventSink for live WebSocket dispatch."""

    def __init__(
        self,
        hub: WebSocketHub | None = None,
        *,
        store: CompanionStore | None = None,
        compat_provider: Callable[[], CompatibilityReport | None] | None = None,
        name: str = "comms_ws",
        enabled: bool = True,
    ) -> None:
        self.name = name
        self.enabled = enabled
        self.hub = hub
        self.store = store
        self.compat_provider = compat_provider

    def send(self, notification: NotificationMessage) -> DeliveryResult:
        """Push notification over active WebSocket connections or confirm catch-up readiness."""
        if not self.enabled:
            return DeliveryResult(ok=False, retryable=False, error="comms_provider_disabled")

        if self.hub is None or not self.hub.is_started:
            return DeliveryResult(ok=False, retryable=True, error="websocket_hub_not_started")

        frame: dict[str, Any] = {
            "type": "notification",
            "data": notification.to_dict(),
        }
        try:
            self.hub.broadcast_sync(frame)
            return DeliveryResult(ok=True)
        except Exception as exc:
            return DeliveryResult(
                ok=False,
                retryable=True,
                error=f"ws_broadcast_failed: {exc}"[:200],
            )

    # ------------------------------------------------------------------
    # Optional EventSink hooks for live state_snapshot WebSocket frames
    # ------------------------------------------------------------------

    def on_event(self, event: NormalizedEvent, conversation: TrackedConversation) -> None:
        _ = (event, conversation)

    def on_state_change(
        self,
        previous: TrackedConversation | None,
        current: TrackedConversation,
        event: NormalizedEvent,
    ) -> None:
        _ = previous
        if not self.enabled or self.hub is None or not self.hub.is_started:
            return
        if current.is_historical_baseline or self.hub.connection_count() <= 0:
            return

        now_iso = utc_now_iso()
        compat = self.compat_provider() if self.compat_provider is not None else None
        compat_dict = (
            compat.to_dict()
            if compat is not None
            else {
                "overall_status": "unknown",
                "surfaces": [],
                "schema_warnings": [],
                "unsupported_reasons": [],
                "checked_at": now_iso,
            }
        )
        data: dict[str, Any] = {
            "service_status": "ok",
            "compatibility": compat_dict,
            "compatibility_status": compat_dict.get("overall_status", "unknown"),
            "conversation": current.to_dict(),
            "event_type": event.event_type,
            "server_time": now_iso,
        }
        if self.store is not None:
            convs = self.store.list_conversations(include_baseline=True, limit=500)
            data["active_count"] = sum(1 for c in convs if c.state in ACTIVE_STATES)
            data["attention_required_count"] = sum(1 for c in convs if c.state in ATTENTION_STATES)
            data["conversations"] = [c.to_dict() for c in convs]
        else:
            data["active_count"] = 1 if current.state in ACTIVE_STATES else 0
            data["attention_required_count"] = 1 if current.state in ATTENTION_STATES else 0

        frame: dict[str, Any] = {
            "type": "state_snapshot",
            "data": data,
        }
        try:
            self.hub.broadcast_sync(frame)
        except Exception:
            pass

    def on_health_warning(self, report: CompatibilityReport) -> None:
        _ = report
