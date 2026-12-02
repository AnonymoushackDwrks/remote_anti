"""Background service runner wiring M1 MonitorLoop -> M2 NotificationEngine -> M3 Comms + optional tray."""

from __future__ import annotations

from collections.abc import Sequence
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import signal
import socket
import threading
import time
from typing import Any

import uvicorn

from antigravity_companion.comms.heartbeat import HeartbeatTracker
from antigravity_companion.comms.provider import CommsDispatchProvider
from antigravity_companion.comms.server import WebSocketHub, create_app
from antigravity_companion.config import CompanionConfig
from antigravity_companion.engine.monitor_loop import MonitorLoop
from antigravity_companion.notifications.base import NotificationProvider
from antigravity_companion.notifications.engine import NotificationEngine
from antigravity_companion.notifications.providers import WindowsToastProvider
from antigravity_companion.storage.db import CompanionStore

_LOG_SECRET_RE = re.compile(
    r"(?i)\b(authorization|bearer|token|hmac_secret|secret|password|csrf[_-]?token)\b(\s*[:=]\s*|\s+)([^\s,;\"']+)"
)


class _SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            redacted = _LOG_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", msg)
            if redacted != msg:
                record.msg = redacted
                record.args = ()
        except Exception:
            pass
        return True


def configure_service_logger(config: CompanionConfig) -> logging.Logger:
    """Configure a bounded rotating file logger (5 MB x 3) with secret redaction."""
    config.ensure_data_dirs()
    logger = logging.getLogger("antigravity_companion.service")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    target_path = str(config.log_file.resolve())
    for handler in list(logger.handlers):
        if isinstance(handler, RotatingFileHandler) and getattr(handler, "baseFilename", None) == target_path:
            return logger
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    handler = RotatingFileHandler(
        target_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    handler.addFilter(_SecretRedactingFilter())
    logger.addHandler(handler)
    return logger


class _TrayController:
    """Optional Windows system tray controller (off by default, enabled via --tray)."""

    def __init__(
        self,
        config: CompanionConfig,
        on_quit: Any,
        status_summary_fn: Any,
        logger: logging.Logger,
    ) -> None:
        self._config = config
        self._on_quit = on_quit
        self._status_summary_fn = status_summary_fn
        self._logger = logger
        self._icon: Any = None
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        try:
            import pystray  # type: ignore[import-untyped]
            from PIL import Image, ImageDraw  # type: ignore[import-untyped]
        except Exception as exc:
            self._logger.warning("System tray unavailable: %s", exc)
            return False

        img = Image.new("RGB", (64, 64), color=(24, 34, 52))
        draw = ImageDraw.Draw(img)
        draw.ellipse((12, 12, 52, 52), fill=(56, 189, 248))
        draw.ellipse((24, 24, 40, 40), fill=(255, 255, 255))

        def _open_data_dir(_icon: Any, _item: Any) -> None:
            try:
                if os.name == "nt":
                    os.startfile(str(self._config.data_dir))  # type: ignore[attr-defined]
            except Exception as exc:
                self._logger.warning("Failed to open data dir: %s", exc)

        def _quit_clicked(icon: Any, _item: Any) -> None:
            try:
                icon.stop()
            finally:
                self._on_quit()

        menu = pystray.Menu(
            pystray.MenuItem(lambda _item: self._status_summary_fn(), None, enabled=False),
            pystray.MenuItem("Open Data Directory", _open_data_dir),
            pystray.MenuItem("Quit", _quit_clicked),
        )
        self._icon = pystray.Icon("antigravity_companion", img, "Antigravity Companion", menu)
        self._thread = threading.Thread(target=self._icon.run, name="tray-icon", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
            self._thread = None


class CompanionServiceRunner:
    """Wires Layer A/B MonitorLoop, Layer C NotificationEngine, Layer D Comms Server, and optional Tray."""

    def __init__(
        self,
        config: CompanionConfig,
        *,
        extra_providers: Sequence[NotificationProvider] | None = None,
        enable_tray: bool = False,
        heartbeat_interval_sec: float = 20.0,
    ) -> None:
        self.config = config
        self.config.ensure_data_dirs()
        self.logger = configure_service_logger(self.config)
        self.enable_tray = enable_tray
        self.heartbeat_interval_sec = heartbeat_interval_sec

        self.store = CompanionStore(self.config.db_path)
        self.heartbeat_tracker = HeartbeatTracker()
        self.hub = WebSocketHub()
        self.comms_provider = CommsDispatchProvider(
            self.hub,
            store=self.store,
            compat_provider=self._get_compat_report,
        )

        providers: list[NotificationProvider] = [self.comms_provider]
        if self.config.enable_windows_toast:
            providers.append(WindowsToastProvider(enabled=True))
        if extra_providers:
            providers.extend(extra_providers)

        self.notification_engine = NotificationEngine(self.store, providers=providers)
        self.monitor_loop = MonitorLoop(
            self.config,
            self.store,
            sinks=[self.notification_engine, self.comms_provider],
        )
        self.app = create_app(
            self.config,
            self.store,
            hub=self.hub,
            heartbeat_tracker=self.heartbeat_tracker,
            compat_provider=self._get_compat_report,
            heartbeat_interval_sec=self.heartbeat_interval_sec,
        )

        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._retry_thread: threading.Thread | None = None
        self._server_thread: threading.Thread | None = None
        self._uvicorn_server: uvicorn.Server | None = None
        self._tray: _TrayController | None = None
        self._bound_port: int = self.config.port
        self._closed = False

    def _get_compat_report(self) -> Any:
        return self.monitor_loop.last_compatibility_report or self.monitor_loop.check_compatibility(
            notify_if_unhealthy=False
        )

    @property
    def bound_port(self) -> int:
        if self._uvicorn_server is not None:
            servers = getattr(self._uvicorn_server, "servers", None) or []
            for srv in servers:
                socks = getattr(srv, "sockets", None) or []
                for sock in socks:
                    try:
                        return int(sock.getsockname()[1])
                    except Exception:
                        continue
        return self._bound_port

    def _status_summary(self) -> str:
        convs = self.store.list_conversations(include_baseline=True, limit=200)
        return f"Antigravity Companion ({len(convs)} tracked)"

    def _build_uvicorn_server(self) -> uvicorn.Server:
        kwargs: dict[str, Any] = {
            "app": self.app,
            "host": self.config.host,
            "port": self.config.port,
            "log_level": "warning",
            "access_log": False,
        }
        if self.config.ssl_certfile or self.config.ssl_keyfile:
            if not self.config.ssl_certfile or not os.path.exists(self.config.ssl_certfile):
                raise FileNotFoundError(
                    f"Configured SSL certificate file does not exist: {self.config.ssl_certfile!r}"
                )
            if not self.config.ssl_keyfile or not os.path.exists(self.config.ssl_keyfile):
                raise FileNotFoundError(
                    f"Configured SSL key file does not exist: {self.config.ssl_keyfile!r}"
                )
            kwargs["ssl_certfile"] = self.config.ssl_certfile
            kwargs["ssl_keyfile"] = self.config.ssl_keyfile

        uv_config = uvicorn.Config(**kwargs)
        server = uvicorn.Server(uv_config)
        # Runner manages signal handlers cleanly so background/test threads never fail
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        return server

    def _monitor_worker(self, duration_sec: float) -> None:
        try:
            self.monitor_loop.run_forever(duration_sec=duration_sec, stop_event=self._stop_event)
        except Exception as exc:
            self.logger.exception("Monitor loop failed: %s", exc)
        finally:
            if duration_sec > 0:
                self.request_stop()

    def _retry_worker(self) -> None:
        while not self._stop_event.wait(1.0):
            try:
                self.notification_engine.process_retries()
            except Exception as exc:
                self.logger.warning("Retry queue pump error: %s", exc)

    def start_background(self, *, duration_sec: float = 0.0, ready_timeout: float = 5.0) -> int:
        """Start MonitorLoop, retry pump, optional tray, and uvicorn server in background threads."""
        self._stop_event.clear()
        self._closed = False
        self._uvicorn_server = self._build_uvicorn_server()

        self._server_thread = threading.Thread(
            target=self._uvicorn_server.run,
            name="comms-uvicorn",
            daemon=True,
        )
        self._server_thread.start()

        deadline = time.monotonic() + ready_timeout
        while time.monotonic() < deadline:
            if getattr(self._uvicorn_server, "started", False) and self.hub.is_started:
                break
            if not self._server_thread.is_alive():
                raise RuntimeError("Comms server exited prematurely during startup")
            time.sleep(0.02)
        else:
            if not self.hub.is_started:
                raise TimeoutError("Timed out waiting for comms server startup")

        self._bound_port = self.bound_port

        self._monitor_thread = threading.Thread(
            target=self._monitor_worker,
            args=(duration_sec,),
            name="monitor-loop",
            daemon=True,
        )
        self._monitor_thread.start()

        self._retry_thread = threading.Thread(
            target=self._retry_worker,
            name="retry-pump",
            daemon=True,
        )
        self._retry_thread.start()

        if self.enable_tray:
            self._tray = _TrayController(
                self.config,
                on_quit=self.request_stop,
                status_summary_fn=self._status_summary,
                logger=self.logger,
            )
            self._tray.start()

        self.logger.info(
            "Companion service started on %s:%s (tls=%s)",
            self.config.host,
            self._bound_port,
            bool(self.config.ssl_certfile and self.config.ssl_keyfile),
        )
        return self._bound_port

    def run_forever(self, *, duration_sec: float = 0.0) -> int:
        """Run service in foreground until SIGINT/SIGTERM, duration_sec, or request_stop()."""
        self._stop_event.clear()
        self._closed = False

        prev_sigint = None
        prev_sigterm = None
        installed_signals = False
        if threading.current_thread() is threading.main_thread():
            def _handle_signal(_signum: int, _frame: Any) -> None:
                self.request_stop()

            try:
                prev_sigint = signal.getsignal(signal.SIGINT)
                signal.signal(signal.SIGINT, _handle_signal)
                if hasattr(signal, "SIGTERM"):
                    prev_sigterm = signal.getsignal(signal.SIGTERM)
                    signal.signal(signal.SIGTERM, _handle_signal)
                installed_signals = True
            except Exception:
                installed_signals = False

        try:
            self._uvicorn_server = self._build_uvicorn_server()
            self._monitor_thread = threading.Thread(
                target=self._monitor_worker,
                args=(duration_sec,),
                name="monitor-loop",
                daemon=True,
            )
            self._retry_thread = threading.Thread(
                target=self._retry_worker,
                name="retry-pump",
                daemon=True,
            )

            self._monitor_thread.start()
            self._retry_thread.start()

            if self.enable_tray:
                self._tray = _TrayController(
                    self.config,
                    on_quit=self.request_stop,
                    status_summary_fn=self._status_summary,
                    logger=self.logger,
                )
                self._tray.start()

            self.logger.info(
                "Companion service running on %s:%s",
                self.config.host,
                self.config.port,
            )
            self._uvicorn_server.run()
        finally:
            self.stop()
            if installed_signals:
                try:
                    if prev_sigint is not None:
                        signal.signal(signal.SIGINT, prev_sigint)
                    if prev_sigterm is not None and hasattr(signal, "SIGTERM"):
                        signal.signal(signal.SIGTERM, prev_sigterm)
                except Exception:
                    pass
        return 0

    def request_stop(self) -> None:
        self._stop_event.set()
        self.heartbeat_tracker.mark_shutting_down()
        self.monitor_loop.request_stop()
        if self.hub.is_started and self.hub.connection_count() > 0:
            try:
                self.hub.send_shutdown_and_close_sync(timeout=1.0)
            except Exception:
                pass
        if self._uvicorn_server is not None:
            self._uvicorn_server.should_exit = True

    def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.request_stop()

        if self._tray is not None:
            self._tray.stop()
            self._tray = None

        if self._server_thread is not None and self._server_thread.is_alive():
            self._server_thread.join(timeout=5.0)
        if self._monitor_thread is not None and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=5.0)
        if self._retry_thread is not None and self._retry_thread.is_alive():
            self._retry_thread.join(timeout=3.0)

        try:
            self.monitor_loop.close()
        except Exception:
            pass
        try:
            self.store.close()
        except Exception:
            pass
        self.logger.info("Companion service stopped cleanly")
