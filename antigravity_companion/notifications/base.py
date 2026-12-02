"""Notification provider protocol, delivery result, quiet hours, and preference filters."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import re
from typing import Protocol, runtime_checkable

from antigravity_companion.models import (
    NotificationCategory,
    NotificationMessage,
    UserPreferences,
)

_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(authorization|bearer|token|secret|password|passwd|api[_-]?key|csrf[_-]?token)\b(\s*[:=]\s*|\s+)([^\s,;\"']+)"
)
_OPENAI_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")


@dataclass(slots=True)
class DeliveryResult:
    """Result returned by a NotificationProvider.send() attempt."""

    ok: bool
    retryable: bool = False
    error: str | None = None


@runtime_checkable
class NotificationProvider(Protocol):
    """Pluggable notification delivery provider (Layer C)."""

    name: str

    def send(self, notification: NotificationMessage) -> DeliveryResult:
        ...


def parse_hhmm(value: str | None) -> tuple[int, int] | None:
    """Parse an HH:MM 24-hour clock string into (hour, minute)."""
    if not value or not isinstance(value, str):
        return None
    match = _HHMM_RE.match(value.strip())
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def is_quiet_hours_active(
    prefs: UserPreferences,
    now: dt.datetime | None = None,
) -> bool:
    """Return True if quiet hours are enabled and active at `now`.

    Handles both same-day windows (e.g. 09:00-17:00) and overnight
    wraparound windows (e.g. 22:00-07:00). Start is inclusive, end is exclusive.
    """
    qh = prefs.quiet_hours
    if not qh.enabled:
        return False

    start_parsed = parse_hhmm(qh.start_hhmm)
    end_parsed = parse_hhmm(qh.end_hhmm)
    if start_parsed is None or end_parsed is None:
        return False

    start_min = start_parsed[0] * 60 + start_parsed[1]
    end_min = end_parsed[0] * 60 + end_parsed[1]
    if start_min == end_min:
        return False

    current = now if now is not None else dt.datetime.now().astimezone()
    cur_min = current.hour * 60 + current.minute

    if start_min < end_min:
        return start_min <= cur_min < end_min
    return cur_min >= start_min or cur_min < end_min


def should_notify(
    notification: NotificationMessage,
    prefs: UserPreferences,
    now: dt.datetime | None = None,
) -> tuple[bool, str]:
    """Evaluate category toggle, recoverable-error policy, subagent filter, and quiet hours."""
    cat_key = notification.category.value
    if not prefs.categories.get(cat_key, True):
        return False, f"category_disabled:{cat_key}"

    if (
        notification.category == NotificationCategory.ERROR
        and notification.metadata.get("error_kind") == "recoverable"
        and not prefs.notify_recoverable_errors
    ):
        return False, "recoverable_error_suppressed"

    if (
        notification.metadata.get("parent_conversation_id")
        and not prefs.notify_subagents
    ):
        return False, "subagent_suppressed"

    if is_quiet_hours_active(prefs, now=now):
        return False, "quiet_hours_active"

    return True, "allowed"


def sanitize_short_text(text: str | None, max_len: int = 160) -> str:
    """Collapse whitespace, redact obvious secret patterns, and bound length."""
    if not text:
        return ""
    collapsed = " ".join(str(text).split())
    redacted = _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", collapsed)
    redacted = _OPENAI_KEY_RE.sub("[REDACTED]", redacted)
    if len(redacted) <= max_len:
        return redacted
    if max_len <= 3:
        return redacted[:max_len]
    return redacted[: max_len - 3] + "..."
