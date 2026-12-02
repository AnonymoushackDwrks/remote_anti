"""Single authenticated HTTPS/WSS FastAPI + WebSocket communication server."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import json
import threading
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from antigravity_companion.comms.auth import verify_request_headers
from antigravity_companion.comms.heartbeat import HeartbeatTracker
from antigravity_companion.config import CompanionConfig
from antigravity_companion.models import (
    ACTIVE_STATES,
    ATTENTION_STATES,
    CompatibilityReport,
    NotificationCategory,
    QuietHoursConfig,
    utc_now_iso,
)
from antigravity_companion.notifications.base import parse_hhmm
from antigravity_companion.storage.db import CompanionStore

API_VERSION = "1.0.0"


class WebSocketHub:
    """Thread-safe WebSocket connection registry and JSON frame broadcaster."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread_id: int | None = None
        self._started = False

    @property
    def is_started(self) -> bool:
        with self._lock:
            return self._started and self._loop is not None and not self._loop.is_closed()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            self._loop = loop
            self._loop_thread_id = threading.get_ident()
            self._started = True

    def unbind(self) -> None:
        with self._lock:
            self._started = False
            self._loop = None
            self._loop_thread_id = None

    def register(self, ws: WebSocket) -> None:
        with self._lock:
            self._clients.add(ws)

    def unregister(self, ws: WebSocket) -> None:
        with self._lock:
            self._clients.discard(ws)

    def connection_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def _snapshot_clients(self) -> list[WebSocket]:
        with self._lock:
            return list(self._clients)

    async def broadcast(self, frame: dict[str, Any]) -> int:
        clients = self._snapshot_clients()
        if not clients:
            return 0
        payload = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
        delivered = 0
        dead: list[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_text(payload)
                delivered += 1
            except Exception:
                dead.append(ws)
        if dead:
            with self._lock:
                for ws in dead:
                    self._clients.discard(ws)
        return delivered

    def broadcast_sync(self, frame: dict[str, Any], *, timeout: float = 2.0) -> int:
        with self._lock:
            loop = self._loop
            started = self._started
        if not started or loop is None or loop.is_closed():
            raise RuntimeError("WebSocketHub is not running")

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        if running is loop:
            loop.create_task(self.broadcast(frame))
            return self.connection_count()

        future = asyncio.run_coroutine_threadsafe(self.broadcast(frame), loop)
        return future.result(timeout=timeout)

    async def send_shutdown_and_close(self) -> int:
        clients = self._snapshot_clients()
        if not clients:
            return 0
        frame = {
            "type": "service_shutting_down",
            "data": {
                "reason": "graceful_shutdown",
                "server_time": utc_now_iso(),
            },
        }
        delivered = await self.broadcast(frame)
        for ws in clients:
            with suppress(Exception):
                await ws.close(code=1001, reason="Service shutting down")
        with self._lock:
            self._clients.clear()
        return delivered

    def send_shutdown_and_close_sync(self, *, timeout: float = 1.5) -> int:
        with self._lock:
            loop = self._loop
            loop_tid = self._loop_thread_id
            started = self._started
        if not started or loop is None or loop.is_closed():
            return 0
        if threading.get_ident() == loop_tid:
            loop.call_soon_threadsafe(lambda: asyncio.create_task(self.send_shutdown_and_close()))
            return self.connection_count()
        try:
            future = asyncio.run_coroutine_threadsafe(self.send_shutdown_and_close(), loop)
            return future.result(timeout=timeout)
        except Exception:
            return 0


def _build_status_payload(
    store: CompanionStore,
    compat_provider: Callable[[], CompatibilityReport | None] | None,
) -> dict[str, Any]:
    convs = store.list_conversations(include_baseline=True, limit=500)
    active_count = sum(1 for c in convs if c.state in ACTIVE_STATES)
    attention_count = sum(1 for c in convs if c.state in ATTENTION_STATES)
    compat = compat_provider() if compat_provider is not None else None
    compat_dict = (
        compat.to_dict()
        if compat is not None
        else {
            "overall_status": "unknown",
            "surfaces": [],
            "schema_warnings": [],
            "unsupported_reasons": [],
            "checked_at": utc_now_iso(),
        }
    )
    return {
        "service_status": "ok",
        "compatibility": compat_dict,
        "active_count": active_count,
        "attention_required_count": attention_count,
        "conversations": [c.to_dict() for c in convs],
        "server_time": utc_now_iso(),
    }


def _build_heartbeat_snapshot(
    store: CompanionStore,
    tracker: HeartbeatTracker,
    compat_provider: Callable[[], CompatibilityReport | None] | None,
) -> dict[str, Any]:
    convs = store.list_conversations(include_baseline=True, limit=500)
    active_count = sum(1 for c in convs if c.state in ACTIVE_STATES)
    attention_count = sum(1 for c in convs if c.state in ATTENTION_STATES)
    compat = compat_provider() if compat_provider is not None else None
    compat_status = compat.overall_status if compat is not None else "compatible"
    snap = tracker.next_heartbeat(
        active_conversations=active_count,
        attention_required_count=attention_count,
        compatibility_status=compat_status,
        service_status="ok",
    )
    return snap.to_dict()


async def _authenticate_http(request: Request, config: CompanionConfig) -> bytes:
    body_bytes = await request.body()
    res = verify_request_headers(
        request.headers,
        request.method,
        request.url.path,
        body_bytes,
        config.auth_token,
        config.hmac_secret,
    )
    if not res.ok:
        raise HTTPException(status_code=res.status_code, detail=res.error or "unauthorized")
    return body_bytes


def create_app(
    config: CompanionConfig,
    store: CompanionStore,
    *,
    hub: WebSocketHub | None = None,
    heartbeat_tracker: HeartbeatTracker | None = None,
    compat_provider: Callable[[], CompatibilityReport | None] | None = None,
    heartbeat_interval_sec: float = 20.0,
) -> FastAPI:
    """Create the single authenticated FastAPI + WebSocket server."""
    ws_hub = hub or WebSocketHub()
    tracker = heartbeat_tracker or HeartbeatTracker()
    hb_interval = max(0.05, float(heartbeat_interval_sec))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        ws_hub.bind_loop(asyncio.get_running_loop())
        tracker.mark_online()
        stop_flag = asyncio.Event()

        async def _heartbeat_loop() -> None:
            while not stop_flag.is_set():
                try:
                    await asyncio.wait_for(stop_flag.wait(), timeout=hb_interval)
                    break
                except asyncio.TimeoutError:
                    pass
                if ws_hub.connection_count() > 0:
                    hb_data = _build_heartbeat_snapshot(store, tracker, compat_provider)
                    await ws_hub.broadcast({"type": "heartbeat", "data": hb_data})

        hb_task = asyncio.create_task(_heartbeat_loop())
        try:
            yield
        finally:
            stop_flag.set()
            tracker.mark_shutting_down()
            hb_task.cancel()
            with suppress(asyncio.CancelledError):
                await hb_task
            await ws_hub.send_shutdown_and_close()
            ws_hub.unbind()

    app = FastAPI(
        title="Antigravity Companion",
        version=API_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.hub = ws_hub
    app.state.heartbeat_tracker = tracker
    app.state.store = store
    app.state.config = config

    @app.get("/api/v1/health")
    async def health() -> dict[str, str]:
        # Unauthenticated minimal liveness ONLY — exposes zero conversation/workspace details.
        return {"status": "ok", "version": API_VERSION}

    @app.get("/api/v1/status")
    async def get_status(request: Request) -> JSONResponse:
        await _authenticate_http(request, config)
        return JSONResponse(_build_status_payload(store, compat_provider))

    @app.get("/api/v1/heartbeat")
    async def get_heartbeat(request: Request) -> JSONResponse:
        await _authenticate_http(request, config)
        tracker.record_client_ack()
        return JSONResponse(_build_heartbeat_snapshot(store, tracker, compat_provider))

    @app.get("/api/v1/notifications")
    async def get_notifications(
        request: Request,
        since: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> JSONResponse:
        await _authenticate_http(request, config)
        msgs = store.list_notifications(since=since, limit=limit)
        return JSONResponse({"notifications": [m.to_dict() for m in msgs]})

    @app.post("/api/v1/notifications/{notification_id}/ack")
    async def ack_notification(notification_id: str, request: Request) -> JSONResponse:
        await _authenticate_http(request, config)
        tracker.record_client_ack()
        store.ack_notification_deliveries(notification_id)
        return JSONResponse({"ok": True, "notification_id": notification_id})

    @app.get("/api/v1/preferences")
    async def get_preferences(request: Request) -> JSONResponse:
        await _authenticate_http(request, config)
        return JSONResponse(store.get_user_preferences().to_dict())

    @app.put("/api/v1/preferences")
    async def put_preferences(request: Request) -> JSONResponse:
        body_bytes = await _authenticate_http(request, config)
        try:
            raw = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail=f"invalid_json: {exc}") from exc

        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="preferences_must_be_json_object")

        prefs = store.get_user_preferences()
        valid_cats = {cat.value for cat in NotificationCategory}

        # Support standard nested {"categories": {...}} and flat Android category map
        raw_cats = raw.get("categories")
        if isinstance(raw_cats, dict):
            for k, v in raw_cats.items():
                if k in valid_cats:
                    prefs.categories[k] = bool(v)

        for k in valid_cats:
            if k in raw and isinstance(raw[k], bool):
                prefs.categories[k] = raw[k]

        if "notify_recoverable_errors" in raw:
            prefs.notify_recoverable_errors = bool(raw["notify_recoverable_errors"])

        if "notify_subagents" in raw:
            prefs.notify_subagents = bool(raw["notify_subagents"])

        if "quiet_hours" in raw:
            qh_raw = raw["quiet_hours"]
            if not isinstance(qh_raw, dict):
                raise HTTPException(status_code=400, detail="quiet_hours_must_be_object")
            start_hhmm = str(qh_raw.get("start_hhmm", prefs.quiet_hours.start_hhmm))
            end_hhmm = str(qh_raw.get("end_hhmm", prefs.quiet_hours.end_hhmm))
            if parse_hhmm(start_hhmm) is None or parse_hhmm(end_hhmm) is None:
                raise HTTPException(status_code=400, detail="invalid_quiet_hours_hhmm")
            prefs.quiet_hours = QuietHoursConfig(
                enabled=bool(qh_raw.get("enabled", prefs.quiet_hours.enabled)),
                start_hhmm=start_hhmm,
                end_hhmm=end_hhmm,
            )

        store.set_user_preferences(prefs)
        return JSONResponse(prefs.to_dict())

    @app.websocket("/ws/v1/events")
    async def ws_events(websocket: WebSocket) -> None:
        res = verify_request_headers(
            websocket.headers,
            "GET",
            websocket.url.path,
            b"",
            config.auth_token,
            config.hmac_secret,
        )
        if not res.ok:
            await websocket.close(code=1008, reason=res.error or "unauthorized")
            return

        await websocket.accept()
        ws_hub.register(websocket)
        tracker.record_client_ack()

        try:
            status_payload = _build_status_payload(store, compat_provider)
            compat_obj = status_payload.get("compatibility")
            compat_status = (
                compat_obj.get("overall_status", "compatible")
                if isinstance(compat_obj, dict)
                else "compatible"
            )
            snapshot_frame = {
                "type": "state_snapshot",
                "data": {
                    "service_status": status_payload["service_status"],
                    "active_count": status_payload["active_count"],
                    "attention_required_count": status_payload["attention_required_count"],
                    "compatibility": compat_obj,
                    "compatibility_status": compat_status,
                    "conversations": status_payload["conversations"],
                    "server_time": status_payload["server_time"],
                },
            }
            await websocket.send_text(
                json.dumps(snapshot_frame, ensure_ascii=False, separators=(",", ":"))
            )

            while True:
                msg_text = await websocket.receive_text()
                tracker.record_client_ack()
                try:
                    incoming = json.loads(msg_text)
                except json.JSONDecodeError:
                    incoming = None
                if isinstance(incoming, dict):
                    msg_type = incoming.get("type")
                    if msg_type == "ack" and incoming.get("notification_id"):
                        store.ack_notification_deliveries(str(incoming["notification_id"]))
                    elif msg_type == "ping":
                        hb_data = _build_heartbeat_snapshot(store, tracker, compat_provider)
                        await websocket.send_text(
                            json.dumps(
                                {"type": "heartbeat", "data": hb_data},
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                        )
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            ws_hub.unregister(websocket)

    return app
