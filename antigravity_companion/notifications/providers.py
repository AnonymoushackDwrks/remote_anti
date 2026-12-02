"""Built-in notification providers for Layer C (testing and optional local Windows toast)."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import threading

from antigravity_companion.models import NotificationMessage
from antigravity_companion.notifications.base import DeliveryResult


class LocalTestProvider:
    """In-memory + optional callback / JSONL capture provider for testing and diagnostics."""

    def __init__(
        self,
        *,
        name: str = "local_test",
        on_send: Callable[[NotificationMessage], DeliveryResult | None] | None = None,
        record_path: Path | str | None = None,
        enabled: bool = True,
    ) -> None:
        self.name = name
        self.enabled = enabled
        self._on_send = on_send
        self._record_path = Path(record_path) if record_path is not None else None
        self._lock = threading.Lock()
        self.sent: list[NotificationMessage] = []
        self.attempts: list[tuple[NotificationMessage, DeliveryResult]] = []

    def send(self, notification: NotificationMessage) -> DeliveryResult:
        if not self.enabled:
            res = DeliveryResult(ok=False, retryable=False, error="local_test_provider_disabled")
            with self._lock:
                self.attempts.append((notification, res))
            return res

        result = DeliveryResult(ok=True)
        if self._on_send is not None:
            try:
                custom = self._on_send(notification)
                if custom is not None:
                    result = custom
            except Exception as exc:
                result = DeliveryResult(ok=False, retryable=True, error=str(exc)[:200])

        with self._lock:
            self.attempts.append((notification, result))
            if not result.ok:
                return result
            self.sent.append(notification)
            if self._record_path is not None:
                try:
                    self._record_path.parent.mkdir(parents=True, exist_ok=True)
                    line = json.dumps(notification.to_dict(), ensure_ascii=False, separators=(",", ":"))
                    with self._record_path.open("a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                except OSError as exc:
                    return DeliveryResult(ok=False, retryable=True, error=f"jsonl_write_failed: {exc}"[:200])

        return result

    def clear(self) -> None:
        with self._lock:
            self.sent.clear()
            self.attempts.clear()

    def count(self) -> int:
        with self._lock:
            return len(self.sent)

    def last(self) -> NotificationMessage | None:
        with self._lock:
            return self.sent[-1] if self.sent else None


class WindowsToastProvider:
    """Optional local Windows toast notification provider via winotify (disabled by default)."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        app_id: str = "Antigravity Companion",
        name: str = "windows_toast",
    ) -> None:
        self.name = name
        self.enabled = enabled
        self.app_id = app_id

    def send(self, notification: NotificationMessage) -> DeliveryResult:
        if not self.enabled:
            return DeliveryResult(ok=False, retryable=False, error="windows_toast_disabled")
        if os.name != "nt":
            return DeliveryResult(ok=False, retryable=False, error="windows_toast_unsupported_os")

        try:
            from winotify import Notification, audio  # type: ignore[import-untyped]

            title = f"[{notification.workspace_name}] {notification.conversation_title}"
            if len(title) > 100:
                title = title[:97] + "..."
            toast = Notification(
                app_id=self.app_id,
                title=title,
                msg=notification.short_description,
                duration="short",
            )
            if notification.priority == "high":
                toast.set_audio(audio.Reminder, loop=False)
            elif notification.priority == "default":
                toast.set_audio(audio.Default, loop=False)
            toast.show()
            return DeliveryResult(ok=True)
        except Exception as exc:
            return DeliveryResult(ok=False, retryable=False, error=f"windows_toast_error: {exc}"[:200])
