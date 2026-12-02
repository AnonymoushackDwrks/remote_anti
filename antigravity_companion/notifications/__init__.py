"""Layer C Notification Engine public exports."""

from antigravity_companion.notifications.base import (
    DeliveryResult,
    NotificationProvider,
    is_quiet_hours_active,
    parse_hhmm,
    sanitize_short_text,
    should_notify,
)
from antigravity_companion.notifications.engine import (
    DEFAULT_RETRY_DELAYS,
    NotificationEngine,
)
from antigravity_companion.notifications.providers import (
    LocalTestProvider,
    WindowsToastProvider,
)

__all__ = [
    "DEFAULT_RETRY_DELAYS",
    "DeliveryResult",
    "LocalTestProvider",
    "NotificationEngine",
    "NotificationProvider",
    "WindowsToastProvider",
    "is_quiet_hours_active",
    "parse_hhmm",
    "sanitize_short_text",
    "should_notify",
]
