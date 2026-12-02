"""Tests for Layer D communication layer: auth, TLS pairing, HTTP/WS server, heartbeat, and catch-up."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from antigravity_companion.comms import (
    API_VERSION,
    EMPTY_BODY_SHA256,
    CommsDispatchProvider,
    ConnectionHealthState,
    HeartbeatTracker,
    WebSocketHub,
    build_auth_headers,
    build_pairing_payload,
    canonical_request_string,
    compute_hmac_signature,
    create_app,
    generate_credentials,
    generate_self_signed_cert,
    verify_request_headers,
)
from antigravity_companion.config import CompanionConfig
from antigravity_companion.models import (
    AgentPlatform,
    CompatibilityReport,
    ConversationState,
    NormalizedEvent,
    NotificationCategory,
    NotificationMessage,
    StateConfidence,
    TrackedConversation,
)
from antigravity_companion.notifications import DeliveryResult, NotificationEngine
from antigravity_companion.storage.db import CompanionStore


def _authed_config(base_cfg: CompanionConfig) -> CompanionConfig:
    token, secret = generate_credentials()
    base_cfg.auth_token = token
    base_cfg.hmac_secret = secret
    return base_cfg


def _make_notification(
    nid: str,
    *,
    occurred_at: str,
    category: NotificationCategory = NotificationCategory.RESPONSE_COMPLETED,
    cid: str = "cid-comms-1",
    turn_anchor: str = "1",
) -> NotificationMessage:
    return NotificationMessage(
        notification_id=nid,
        dedup_key=f"{category.value}:{cid}:{turn_anchor}:{nid}",
        category=category,
        priority="default",
        workspace_name="sample_repo",
        conversation_title="Comms test",
        short_description=f"Notification {nid}",
        timestamp=occurred_at,
        execution_duration_sec=1.5,
        conversation_id=cid,
        metadata={"state": "RESPONSE_COMPLETED", "confidence": "confirmed"},
    )


def test_auth_canonical_string_hmac_and_skew_rejection() -> None:
    token, secret = generate_credentials()
    assert len(token) >= 32
    assert len(secret) == 64

    ts = 1796119200
    # Empty body canonical string matches Android AuthSigner.kt & WebSocket upgrade contract
    assert (
        canonical_request_string(ts, "get", "/ws/v1/events", b"")
        == f"{ts}\nGET\n/ws/v1/events\n{EMPTY_BODY_SHA256}"
    )
    # Query string is stripped cleanly (matching OkHttp encodedPath)
    assert (
        canonical_request_string(ts, "GET", "/api/v1/notifications?since=n1&limit=50", b"")
        == f"{ts}\nGET\n/api/v1/notifications\n{EMPTY_BODY_SHA256}"
    )

    body = b'{"notify_recoverable_errors":true}'
    headers = build_auth_headers(token, secret, "PUT", "/api/v1/preferences", body, timestamp_sec=ts)

    # Valid at exact timestamp and within 300s skew
    res_ok = verify_request_headers(
        headers,
        "PUT",
        "/api/v1/preferences",
        body,
        token,
        secret,
        now_sec=ts + 299,
        max_skew_sec=300,
    )
    assert res_ok.ok is True
    assert bool(res_ok) is True

    # Skew > 300s past or future rejected
    res_old = verify_request_headers(
        headers, "PUT", "/api/v1/preferences", body, token, secret, now_sec=ts + 301
    )
    assert res_old.ok is False
    assert res_old.error == "timestamp_skew_exceeded"

    res_future = verify_request_headers(
        headers, "PUT", "/api/v1/preferences", body, token, secret, now_sec=ts - 301
    )
    assert res_future.ok is False
    assert res_future.error == "timestamp_skew_exceeded"

    # Tampered body rejected
    res_tampered_body = verify_request_headers(
        headers,
        "PUT",
        "/api/v1/preferences",
        b'{"notify_recoverable_errors":false}',
        token,
        secret,
        now_sec=ts,
    )
    assert res_tampered_body.ok is False
    assert res_tampered_body.error == "invalid_signature"

    # Tampered signature rejected
    bad_sig_headers = dict(headers)
    bad_sig_headers["X-Signature"] = "0" * 64
    res_bad_sig = verify_request_headers(
        bad_sig_headers, "PUT", "/api/v1/preferences", body, token, secret, now_sec=ts
    )
    assert res_bad_sig.ok is False
    assert res_bad_sig.error == "invalid_signature"

    # Wrong Bearer token rejected
    bad_tok_headers = dict(headers)
    bad_tok_headers["Authorization"] = "Bearer wrong-token"
    res_bad_tok = verify_request_headers(
        bad_tok_headers, "PUT", "/api/v1/preferences", body, token, secret, now_sec=ts
    )
    assert res_bad_tok.ok is False
    assert res_bad_tok.error == "invalid_bearer_token"


def test_self_signed_cert_fingerprint_and_pairing_payload(tmp_path: Path) -> None:
    cert_path, key_path, fingerprint = generate_self_signed_cert(
        tmp_path / "certs",
        hostnames=["100.64.1.10", "laptop.tailnet.ts.net"],
    )
    assert cert_path.exists() and key_path.exists()
    assert len(fingerprint) == 64
    assert ":" not in fingerprint
    assert fingerprint == fingerprint.lower()

    cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
    assert cert.fingerprint(hashes.SHA256()).hex().lower() == fingerprint
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    san_strs = {str(v) for v in san.get_values_for_type(x509.IPAddress)} | set(
        san.get_values_for_type(x509.DNSName)
    )
    assert "127.0.0.1" in san_strs
    assert "100.64.1.10" in san_strs
    assert "laptop.tailnet.ts.net" in san_strs

    payload = build_pairing_payload(
        server_url="https://100.64.1.10:8765/",
        auth_token="tok",
        hmac_secret="sec",
        cert_sha256=fingerprint,
        device_name="MyLaptop",
    )
    assert payload == {
        "server_url": "https://100.64.1.10:8765",
        "auth_token": "tok",
        "hmac_secret": "sec",
        "cert_sha256": fingerprint,
        "device_name": "MyLaptop",
    }


def test_heartbeat_tracker_four_states() -> None:
    clock_now = {"t": 1000.0}
    tracker = HeartbeatTracker(stale_sec=45.0, offline_sec=180.0, clock=lambda: clock_now["t"])

    # 1. Unknown before first probe
    assert tracker.evaluate_client_connection(None) == ConnectionHealthState.UNKNOWN

    # 2. Connected within 45s and service_status == "ok"
    snap1 = tracker.next_heartbeat(active_conversations=2, attention_required_count=1)
    assert snap1.sequence == 1
    assert snap1.active_conversations == 2
    assert snap1.attention_required_count == 1
    assert tracker.evaluate_client_connection(980.0) == ConnectionHealthState.CONNECTED

    # 3. Temporarily unreachable between 45s and 180s, or transient network error, or phone offline
    assert tracker.evaluate_client_connection(940.0) == ConnectionHealthState.TEMPORARILY_UNREACHABLE
    assert (
        tracker.evaluate_client_connection(995.0, phone_network_online=False)
        == ConnectionHealthState.TEMPORARILY_UNREACHABLE
    )
    assert (
        tracker.evaluate_client_connection(995.0, transient_network_error=True)
        == ConnectionHealthState.TEMPORARILY_UNREACHABLE
    )

    # 4. Monitoring service offline (>180s with network online, port closed, or explicit shutdown)
    assert (
        tracker.evaluate_client_connection(800.0, phone_network_online=True)
        == ConnectionHealthState.MONITORING_SERVICE_OFFLINE
    )
    assert (
        tracker.evaluate_client_connection(995.0, host_reachable_port_closed=True)
        == ConnectionHealthState.MONITORING_SERVICE_OFFLINE
    )
    assert (
        tracker.evaluate_client_connection(999.0, explicit_shutdown_received=True)
        == ConnectionHealthState.MONITORING_SERVICE_OFFLINE
    )

    tracker.mark_shutting_down()
    snap2 = tracker.next_heartbeat()
    assert snap2.sequence == 2
    assert snap2.service_status == "shutting_down"
    assert tracker.evaluate_client_connection(1000.0) == ConnectionHealthState.MONITORING_SERVICE_OFFLINE


def test_http_endpoints_auth_health_zero_leak_and_preferences_roundtrip(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    cfg = _authed_config(tmp_companion_config)
    companion_store.upsert_conversation(
        TrackedConversation(
            conversation_id="cid-secret-ws",
            title="Private Feature",
            workspace_name="top_secret_repo",
            workspace_uri="file:///c:/work/top_secret_repo",
            agent_platform=AgentPlatform.ANTIGRAVITY_IDE,
            state=ConversationState.WAITING_FOR_USER_INPUT,
            state_confidence=StateConfidence.CONFIRMED,
        )
    )

    app = create_app(cfg, companion_store)
    with TestClient(app) as client:
        # Health is unauthenticated and leaks ZERO conversation/workspace/token info
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "version": API_VERSION}
        assert "top_secret_repo" not in health.text
        assert cfg.auth_token not in health.text

        # Protected endpoints reject unauthenticated or skewed calls
        assert client.get("/api/v1/status").status_code == 401
        assert client.get("/api/v1/heartbeat").status_code == 401
        assert client.get("/api/v1/notifications").status_code == 401
        assert client.get("/api/v1/preferences").status_code == 401

        skewed = build_auth_headers(
            cfg.auth_token,
            cfg.hmac_secret,
            "GET",
            "/api/v1/status",
            timestamp_sec=int(time.time()) - 600,
        )
        assert client.get("/api/v1/status", headers=skewed).status_code == 401

        # Authenticated /api/v1/status
        st_headers = build_auth_headers(cfg.auth_token, cfg.hmac_secret, "GET", "/api/v1/status")
        st_resp = client.get("/api/v1/status", headers=st_headers)
        assert st_resp.status_code == 200
        st_data = st_resp.json()
        assert st_data["service_status"] == "ok"
        assert st_data["active_count"] == 1
        assert st_data["attention_required_count"] == 1
        assert st_data["conversations"][0]["workspace_name"] == "top_secret_repo"

        # Authenticated /api/v1/heartbeat
        hb_headers = build_auth_headers(cfg.auth_token, cfg.hmac_secret, "GET", "/api/v1/heartbeat")
        hb_resp = client.get("/api/v1/heartbeat", headers=hb_headers)
        assert hb_resp.status_code == 200
        hb_data = hb_resp.json()
        assert hb_data["sequence"] == 1
        assert hb_data["active_conversations"] == 1
        assert hb_data["attention_required_count"] == 1

        # Preferences round-trip: standard nested dict AND flat Android boolean category map
        pref_body = json.dumps(
            {
                "categories": {"response_completed": False, "error": True},
                "notify_recoverable_errors": True,
                "notify_subagents": False,
                "quiet_hours": {"enabled": True, "start_hhmm": "22:30", "end_hhmm": "06:45"},
            }
        ).encode("utf-8")
        put_headers = build_auth_headers(
            cfg.auth_token, cfg.hmac_secret, "PUT", "/api/v1/preferences", pref_body
        )
        put_resp = client.put("/api/v1/preferences", content=pref_body, headers=put_headers)
        assert put_resp.status_code == 200
        put_json = put_resp.json()
        assert put_json["categories"]["response_completed"] is False
        assert put_json["categories"]["error"] is True
        assert put_json["notify_recoverable_errors"] is True
        assert put_json["notify_subagents"] is False
        assert put_json["quiet_hours"] == {"enabled": True, "start_hhmm": "22:30", "end_hhmm": "06:45"}

        # Flat boolean category map update (Android compatibility)
        flat_body = json.dumps({"cancellation": False}).encode("utf-8")
        flat_headers = build_auth_headers(
            cfg.auth_token, cfg.hmac_secret, "PUT", "/api/v1/preferences", flat_body
        )
        flat_resp = client.put("/api/v1/preferences", content=flat_body, headers=flat_headers)
        assert flat_resp.status_code == 200
        assert flat_resp.json()["categories"]["cancellation"] is False
        assert flat_resp.json()["categories"]["response_completed"] is False

        get_headers = build_auth_headers(cfg.auth_token, cfg.hmac_secret, "GET", "/api/v1/preferences")
        get_resp = client.get("/api/v1/preferences", headers=get_headers)
        assert get_resp.status_code == 200
        assert get_resp.json()["categories"]["cancellation"] is False


def test_websocket_auth_live_push_heartbeat_shutdown_and_catchup(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    cfg = _authed_config(tmp_companion_config)
    hub = WebSocketHub()
    compat_report = CompatibilityReport(
        overall_status="degraded",
        schema_warnings=["minor_column_missing"],
    )
    provider = CommsDispatchProvider(
        hub,
        store=companion_store,
        compat_provider=lambda: compat_report,
    )
    engine = NotificationEngine(companion_store, providers=[provider])

    # Before server lifespan starts, hub is not started -> retryable failure
    n_pre = _make_notification("notif-pre", occurred_at="2026-12-01T10:00:00.000000Z", turn_anchor="0")
    res_pre = provider.send(n_pre)
    assert res_pre == DeliveryResult(ok=False, retryable=True, error="websocket_hub_not_started")

    app = create_app(
        cfg,
        companion_store,
        hub=hub,
        compat_provider=lambda: compat_report,
        heartbeat_interval_sec=0.12,
    )

    with TestClient(app) as client:
        # Invalid WebSocket upgrade auth must be rejected (no query token allowed)
        with pytest.raises(Exception):
            with client.websocket_connect(f"/ws/v1/events?token={cfg.auth_token}"):
                pass

        bad_ws_headers = build_auth_headers(
            "wrong-token", cfg.hmac_secret, "GET", "/ws/v1/events", b""
        )
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/v1/events", headers=bad_ws_headers):
                pass

        # Valid WebSocket upgrade auth
        ws_headers = build_auth_headers(cfg.auth_token, cfg.hmac_secret, "GET", "/ws/v1/events", b"")
        with client.websocket_connect("/ws/v1/events", headers=ws_headers) as ws:
            first_frame = ws.receive_json()
            assert first_frame["type"] == "state_snapshot"
            assert first_frame["data"]["service_status"] == "ok"
            assert isinstance(first_frame["data"]["compatibility"], dict)
            assert first_frame["data"]["compatibility"]["overall_status"] == "degraded"
            assert first_frame["data"]["compatibility"]["schema_warnings"] == ["minor_column_missing"]
            assert first_frame["data"]["compatibility_status"] == "degraded"

            # State change broadcast via CommsDispatchProvider includes full ServiceStatusSnapshot fields
            conv = TrackedConversation(
                conversation_id="cid-live-ws-1",
                title="Live WS Task",
                workspace_name="sample_repo",
                workspace_uri="file:///d:/sample_repo",
                agent_platform=AgentPlatform.ANTIGRAVITY_IDE,
                state=ConversationState.WAITING_FOR_APPROVAL,
                state_confidence=StateConfidence.CONFIRMED,
            )
            companion_store.upsert_conversation(conv)
            ev = NormalizedEvent(
                event_id="ev-ws-1",
                source="hook",
                event_type="state_changed",
                conversation_id=conv.conversation_id,
                workspace_name=conv.workspace_name,
                workspace_uri=conv.workspace_uri,
                agent_platform=conv.agent_platform.value,
                occurred_at="2026-12-01T12:00:00.000000Z",
                turn_anchor="1",
                sequence_key="1",
            )
            provider.on_state_change(None, conv, ev)

            state_frame = None
            for _ in range(10):
                candidate = ws.receive_json()
                if candidate["type"] == "state_snapshot":
                    state_frame = candidate
                    break
            assert state_frame is not None
            assert state_frame["data"]["service_status"] == "ok"
            assert state_frame["data"]["active_count"] == 1
            assert state_frame["data"]["attention_required_count"] == 1
            assert state_frame["data"]["compatibility"]["overall_status"] == "degraded"
            assert state_frame["data"]["compatibility"]["schema_warnings"] == ["minor_column_missing"]
            assert state_frame["data"]["conversation"]["conversation_id"] == "cid-live-ws-1"
            assert state_frame["data"]["event_type"] == "state_changed"

            # Dispatch live notification while WS is connected
            n1 = _make_notification(
                "notif-live-1",
                occurred_at="2026-12-01T12:00:00.000000Z",
                turn_anchor="1",
            )
            assert engine.dispatch_notification(n1) is True

            received_types: list[str] = []
            got_n1 = False
            got_hb = False
            for _ in range(10):
                frame = ws.receive_json()
                received_types.append(frame["type"])
                if frame["type"] == "notification" and frame["data"]["notification_id"] == "notif-live-1":
                    got_n1 = True
                if frame["type"] == "heartbeat":
                    got_hb = True
                if got_n1 and got_hb:
                    break
            assert got_n1 is True
            assert got_hb is True

        # Scenario 16: WS disconnected -> new notifications still persist and CommsDispatchProvider
        # returns ok=True for HTTP catch-up
        assert hub.connection_count() == 0
        n2 = _make_notification(
            "notif-catchup-2",
            occurred_at="2026-12-01T12:00:05.000000Z",
            category=NotificationCategory.TASK_COMPLETED,
            turn_anchor="2",
        )
        n3 = _make_notification(
            "notif-catchup-3",
            occurred_at="2026-12-01T12:00:10.000000Z",
            category=NotificationCategory.USER_INPUT_REQUIRED,
            turn_anchor="3",
        )
        assert engine.dispatch_notification(n2) is True
        assert engine.dispatch_notification(n3) is True

        # Phone reconnects and catches up via GET /api/v1/notifications?since=notif-live-1
        catchup_headers = build_auth_headers(
            cfg.auth_token, cfg.hmac_secret, "GET", "/api/v1/notifications"
        )
        catchup_resp = client.get(
            "/api/v1/notifications?since=notif-live-1&limit=100",
            headers=catchup_headers,
        )
        assert catchup_resp.status_code == 200
        items = catchup_resp.json()["notifications"]
        assert [item["notification_id"] for item in items] == ["notif-catchup-2", "notif-catchup-3"]

        # Phone acks notification delivery
        ack_headers = build_auth_headers(
            cfg.auth_token,
            cfg.hmac_secret,
            "POST",
            "/api/v1/notifications/notif-catchup-2/ack",
        )
        ack_resp = client.post(
            "/api/v1/notifications/notif-catchup-2/ack",
            headers=ack_headers,
        )
        assert ack_resp.status_code == 200
        assert ack_resp.json() == {"ok": True, "notification_id": "notif-catchup-2"}
        statuses = companion_store.get_delivery_statuses("notif-catchup-2")
        assert statuses[0]["status"] == "sent"


def test_websocket_receives_service_shutting_down_frame(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    cfg = _authed_config(tmp_companion_config)
    hub = WebSocketHub()
    app = create_app(cfg, companion_store, hub=hub, heartbeat_interval_sec=60.0)

    ws_headers = build_auth_headers(cfg.auth_token, cfg.hmac_secret, "GET", "/ws/v1/events", b"")
    with TestClient(app) as client:
        with client.websocket_connect("/ws/v1/events", headers=ws_headers) as ws:
            snap = ws.receive_json()
            assert snap["type"] == "state_snapshot"

            # Trigger shutdown broadcast synchronously on the app's loop before exiting
            hub.broadcast_sync(
                {
                    "type": "service_shutting_down",
                    "data": {"reason": "graceful_shutdown"},
                }
            )
            shutdown_frame = ws.receive_json()
            assert shutdown_frame["type"] == "service_shutting_down"
            assert shutdown_frame["data"]["reason"] == "graceful_shutdown"
