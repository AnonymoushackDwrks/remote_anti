"""Heartbeat state tracking and 4-state client connection evaluation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
import threading
import time
from typing import Any, Callable

from antigravity_companion.models import utc_now_iso


class ConnectionHealthState(str, Enum):
    CONNECTED = "connected"
    TEMPORARILY_UNREACHABLE = "temporarily_unreachable"
    MONITORING_SERVICE_OFFLINE = "monitoring_service_offline"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class HeartbeatSnapshot:
    server_time: str
    uptime_sec: float
    active_conversations: int
    attention_required_count: int
    compatibility_status: str
    sequence: int
    service_status: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class HeartbeatTracker:
    """Tracks service heartbeat sequence, uptime, client acks, and 4-state health evaluation."""

    def __init__(
        self,
        *,
        stale_sec: float = 45.0,
        offline_sec: float = 180.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._clock = clock or time.monotonic
        self.stale_sec = float(stale_sec)
        self.offline_sec = float(offline_sec)
        self._started_at = self._clock()
        self._lock = threading.Lock()
        self._sequence = 0
        self._last_heartbeat_at: float | None = None
        self._last_client_ack_at: float | None = None
        self._last_client_ack_iso: str | None = None
        self._service_shutting_down = False

    @property
    def sequence(self) -> int:
        with self._lock:
            return self._sequence

    @property
    def uptime_sec(self) -> float:
        return round(max(0.0, self._clock() - self._started_at), 3)

    @property
    def last_client_ack_at(self) -> float | None:
        with self._lock:
            return self._last_client_ack_at

    @property
    def last_client_ack_iso(self) -> str | None:
        with self._lock:
            return self._last_client_ack_iso

    @property
    def service_shutting_down(self) -> bool:
        with self._lock:
            return self._service_shutting_down

    def mark_shutting_down(self) -> None:
        with self._lock:
            self._service_shutting_down = True

    def mark_online(self) -> None:
        with self._lock:
            self._service_shutting_down = False

    def record_client_ack(self, now_monotonic: float | None = None) -> None:
        now = self._clock() if now_monotonic is None else float(now_monotonic)
        with self._lock:
            self._last_client_ack_at = now
            self._last_client_ack_iso = utc_now_iso()

    def next_heartbeat(
        self,
        *,
        active_conversations: int = 0,
        attention_required_count: int = 0,
        compatibility_status: str = "compatible",
        service_status: str = "ok",
    ) -> HeartbeatSnapshot:
        now = self._clock()
        with self._lock:
            self._sequence += 1
            seq = self._sequence
            self._last_heartbeat_at = now
            effective_status = "shutting_down" if self._service_shutting_down else service_status

        return HeartbeatSnapshot(
            server_time=utc_now_iso(),
            uptime_sec=round(max(0.0, now - self._started_at), 3),
            active_conversations=max(0, int(active_conversations)),
            attention_required_count=max(0, int(attention_required_count)),
            compatibility_status=compatibility_status or "compatible",
            sequence=seq,
            service_status=effective_status,
        )

    def evaluate_client_connection(
        self,
        last_seen_monotonic: float | None,
        *,
        now_monotonic: float | None = None,
        phone_network_online: bool = True,
        host_reachable_port_closed: bool = False,
        explicit_shutdown_received: bool = False,
        transient_network_error: bool = False,
        service_status: str = "ok",
    ) -> ConnectionHealthState:
        """Evaluate the 4-state client connection model matching Android ConnectionMonitor.kt.

        States:
        - connected: authenticated heartbeat/WS frame received within stale_sec (45s) and service_status == "ok"
        - temporarily_unreachable: phone network offline OR transient error OR stale_sec < age <= offline_sec
        - monitoring_service_offline: explicit shutdown OR host reachable with port closed OR age > offline_sec while phone online
        - unknown: unpaired / initial state before first probe
        """
        with self._lock:
            shutting_down = self._service_shutting_down

        if explicit_shutdown_received or shutting_down:
            return ConnectionHealthState.MONITORING_SERVICE_OFFLINE

        if host_reachable_port_closed:
            return ConnectionHealthState.MONITORING_SERVICE_OFFLINE

        if last_seen_monotonic is None:
            if transient_network_error:
                return ConnectionHealthState.TEMPORARILY_UNREACHABLE
            return ConnectionHealthState.UNKNOWN

        now = self._clock() if now_monotonic is None else float(now_monotonic)
        age = max(0.0, now - float(last_seen_monotonic))

        if not phone_network_online or transient_network_error:
            return ConnectionHealthState.TEMPORARILY_UNREACHABLE

        if age <= self.stale_sec and service_status == "ok":
            return ConnectionHealthState.CONNECTED

        if age > self.offline_sec and phone_network_online:
            return ConnectionHealthState.MONITORING_SERVICE_OFFLINE

        return ConnectionHealthState.TEMPORARILY_UNREACHABLE
