"""End-to-end integration tests for CompanionServiceRunner, CLI, TLS/WSS, and Scenarios 10, 11, 15, 22, 23."""

from __future__ import annotations

import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import time
from unittest import mock

import httpx
import pytest
import websockets.sync.client as ws_sync

from antigravity_companion.adapter.hook_handler import process_hook_input
from antigravity_companion.comms import (
    build_auth_headers,
    generate_credentials,
    generate_self_signed_cert,
)
from antigravity_companion.config import CompanionConfig
from antigravity_companion.models import ConversationState, NotificationCategory
from antigravity_companion.notifications import LocalTestProvider
from antigravity_companion.service.cli import main as cli_main
from antigravity_companion.service.runner import CompanionServiceRunner
from tests.fixtures.builders import (
    create_conversation_db,
    create_summaries_db,
    make_hook_payload,
    write_transcript_jsonl,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_hook_subprocess(
    raw_payload: dict,
    *,
    event: str,
    spool_dir: Path,
    wakeup_port: int,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "hook_entry.py"),
            "--event",
            event,
            "--spool-dir",
            str(spool_dir),
            "--wakeup-port",
            str(wakeup_port),
        ],
        input=json.dumps(raw_payload),
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )


def test_full_service_e2e_hooks_to_wss_multi_workspace_and_restart_zero_dup(
    tmp_companion_config: CompanionConfig,
) -> None:
    """Scenarios 10, 11, 15, 22, 23, 24 wire-level E2E over real TLS/WSS + real hook_entry.py."""
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    token, secret = generate_credentials()
    cert_path, key_path, cert_fp = generate_self_signed_cert(tmp_companion_config.certs_dir)

    tmp_companion_config.auth_token = token
    tmp_companion_config.hmac_secret = secret
    tmp_companion_config.ssl_certfile = str(cert_path)
    tmp_companion_config.ssl_keyfile = str(key_path)
    tmp_companion_config.host = "127.0.0.1"
    tmp_companion_config.port = 0  # Ephemeral port
    tmp_companion_config.poll_interval_sec = 0.05

    # Scenario 23: Pre-existing historical baseline rows BEFORE service starts
    cid_hist_idle = "cid-hist-idle"
    cid_hist_err = "cid-hist-err"
    cid_hist_stale_run = "cid-hist-stale"

    create_conversation_db(
        app_dir / "conversations" / f"{cid_hist_err}.db",
        steps=[{"idx": 0, "step_type": 14, "status": 3}, {"idx": 1, "step_type": 132, "status": 7, "has_error_details": True}],
    )
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {
                "conversation_id": cid_hist_idle,
                "title": "Old Idle",
                "status": "CASCADE_RUN_STATUS_IDLE",
                "not_fully_idle": 0,
                "step_count": 2,
                "last_modified_time": "2026-11-30T10:00:00Z",
            },
            {
                "conversation_id": cid_hist_err,
                "title": "Old Error",
                "status": "CASCADE_RUN_STATUS_IDLE",
                "not_fully_idle": 0,
                "step_count": 2,
                "last_modified_time": "2026-11-30T11:00:00Z",
            },
            {
                "conversation_id": cid_hist_stale_run,
                "title": "Old Stale Running",
                "status": "CASCADE_RUN_STATUS_RUNNING",
                "not_fully_idle": 1,
                "step_count": 1,
                "last_modified_time": "2026-11-30T12:00:00Z",
            },
        ],
    )

    # Scenario 22: Execute hook_entry.py while service is NOT running -> exits 0 cleanly with spool file
    cid_ws_a = "cid-live-alpha"
    cid_ws_b = "cid-live-beta"
    pre_hook = make_hook_payload(
        "SessionStart",
        cid_ws_a,
        workspace_path=r"D:\ws_alpha",
        last_user_input="Start alpha",
    )["payload"]
    proc = _run_hook_subprocess(
        pre_hook,
        event="SessionStart",
        spool_dir=tmp_companion_config.spool_dir,
        wakeup_port=49999,  # No listener yet
    )
    assert proc.returncode == 0
    assert proc.stdout == "{}"
    assert len(list(tmp_companion_config.spool_dir.glob("*.json"))) == 1

    local_capture_1 = LocalTestProvider(name="e2e_local_1")
    ssl_ctx = ssl.create_default_context(cafile=str(cert_path))

    with mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[]):
        runner1 = CompanionServiceRunner(
            tmp_companion_config,
            extra_providers=[local_capture_1],
            heartbeat_interval_sec=0.5,
        )
        port = runner1.start_background()
        try:
            # Wait for startup baseline scan + initial spool consumption
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if not list(tmp_companion_config.spool_dir.glob("*.json")):
                    break
                time.sleep(0.05)

            # Historical baseline MUST NOT flood notifications; stale RUNNING reconciled to OFFLINE
            assert local_capture_1.count() == 0
            stale_conv = runner1.store.get_conversation(cid_hist_stale_run)
            assert stale_conv is not None
            assert stale_conv.state == ConversationState.OFFLINE

            # Connect real WSS client over TLS using generated self-signed cert
            ws_headers = build_auth_headers(token, secret, "GET", "/ws/v1/events", b"")
            with ws_sync.connect(
                f"wss://127.0.0.1:{port}/ws/v1/events",
                additional_headers=ws_headers,
                ssl=ssl_ctx,
                open_timeout=5.0,
            ) as ws:
                init_msg = json.loads(ws.recv(timeout=3.0))
                assert init_msg["type"] == "state_snapshot"
                assert isinstance(init_msg["data"].get("compatibility"), dict)
                assert "overall_status" in init_msg["data"]["compatibility"]

                # Scenario 10 & 11: Two simultaneous conversations in two different workspaces
                # Conversation A (ws_alpha): multi-step task with completed checklist
                write_transcript_jsonl(
                    app_dir / "brain" / cid_ws_a / ".system_generated" / "logs" / "transcript.jsonl",
                    [
                        {"step_index": 0, "type": "USER_INPUT", "status": "DONE"},
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "content": "Done alpha",
                            "tool_calls": [
                                {
                                    "name": "update_steps",
                                    "args": {
                                        "steps": [
                                            {"status": "done", "title": "Step 1"},
                                            {"status": "done", "title": "Step 2"},
                                        ]
                                    },
                                }
                            ],
                        },
                    ],
                )
                create_conversation_db(
                    app_dir / "conversations" / f"{cid_ws_a}.db",
                    steps=[{"idx": 0, "step_type": 14, "status": 3}, {"idx": 1, "step_type": 15, "status": 3}],
                )
                # Conversation B (ws_beta): user input required / cancellation
                create_conversation_db(
                    app_dir / "conversations" / f"{cid_ws_b}.db",
                    steps=[{"idx": 0, "step_type": 14, "status": 3}, {"idx": 1, "step_type": 132, "status": 6}],
                )
                create_summaries_db(
                    app_dir / "conversation_summaries.db",
                    rows=[
                        {"conversation_id": cid_hist_idle, "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2},
                        {"conversation_id": cid_ws_a, "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 3, "workspace_uris": ["file:///d%3A/ws_alpha"]},
                        {"conversation_id": cid_ws_b, "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2, "killed": 1, "workspace_uris": ["file:///d:/ws_beta"]},
                    ],
                )

                # Feed interleaved hooks for cid_ws_a and cid_ws_b
                process_hook_input(
                    json.dumps(make_hook_payload("SessionStart", cid_ws_b, workspace_path=r"D:\ws_beta")["payload"]),
                    cli_event="SessionStart",
                    spool_dir=tmp_companion_config.spool_dir,
                    wakeup_port=0,
                )
                process_hook_input(
                    json.dumps(make_hook_payload("PreInvocation", cid_ws_a, workspace_path=r"D:\ws_alpha", initial_num_steps=1)["payload"]),
                    cli_event="PreInvocation",
                    spool_dir=tmp_companion_config.spool_dir,
                    wakeup_port=0,
                )
                process_hook_input(
                    json.dumps(make_hook_payload("Stop", cid_ws_a, workspace_path=r"D:\ws_alpha", fully_idle=True, termination_reason="NO_TOOL_CALL")["payload"]),
                    cli_event="Stop",
                    spool_dir=tmp_companion_config.spool_dir,
                    wakeup_port=0,
                )
                process_hook_input(
                    json.dumps(make_hook_payload("Stop", cid_ws_b, workspace_path=r"D:\ws_beta", fully_idle=True, termination_reason="USER_CANCELED")["payload"]),
                    cli_event="Stop",
                    spool_dir=tmp_companion_config.spool_dir,
                    wakeup_port=0,
                )

                received_notifs: list[dict] = []
                received_snapshots: list[dict] = []
                wait_deadline = time.monotonic() + 5.0
                while time.monotonic() < wait_deadline and len(received_notifs) < 2:
                    try:
                        raw = ws.recv(timeout=1.0)
                        frame = json.loads(raw)
                        if frame.get("type") == "notification":
                            received_notifs.append(frame["data"])
                        elif frame.get("type") == "state_snapshot":
                            received_snapshots.append(frame["data"])
                    except TimeoutError:
                        continue

                assert len(received_notifs) == 2
                assert any(
                    s.get("service_status") == "ok"
                    and isinstance(s.get("compatibility"), dict)
                    and "overall_status" in s["compatibility"]
                    and "active_count" in s
                    and "attention_required_count" in s
                    for s in received_snapshots
                )
                by_cid = {n["conversation_id"]: n for n in received_notifs}
                assert by_cid[cid_ws_a]["category"] == NotificationCategory.TASK_COMPLETED.value
                assert by_cid[cid_ws_a]["workspace_name"] == "ws_alpha"
                assert by_cid[cid_ws_b]["category"] == NotificationCategory.CANCELLATION.value
                assert by_cid[cid_ws_b]["workspace_name"] == "ws_beta"

                # Verify HTTPS /api/v1/status with TLS cert
                st_headers = build_auth_headers(token, secret, "GET", "/api/v1/status")
                with httpx.Client(verify=ssl_ctx, timeout=5.0) as http_client:
                    resp = http_client.get(f"https://127.0.0.1:{port}/api/v1/status", headers=st_headers)
                    assert resp.status_code == 200
                    assert len(resp.json()["conversations"]) >= 3

                # Stop runner1 -> WSS client should receive service_shutting_down frame
                runner1.stop()
                saw_shutdown = False
                for _ in range(8):
                    try:
                        frame = json.loads(ws.recv(timeout=1.0))
                        if frame.get("type") == "service_shutting_down":
                            saw_shutdown = True
                            break
                    except Exception:
                        break
                assert saw_shutdown is True
        finally:
            runner1.stop()

    # Scenario 15: Restart service with same DB -> ZERO duplicate notifications on existing turns
    local_capture_2 = LocalTestProvider(name="e2e_local_2")
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[]):
        runner2 = CompanionServiceRunner(
            tmp_companion_config,
            extra_providers=[local_capture_2],
        )
        runner2.start_background()
        try:
            time.sleep(0.3)
            assert local_capture_2.count() == 0

            # New Turn 2 on cid_ws_a MUST notify cleanly
            process_hook_input(
                json.dumps(make_hook_payload("PreInvocation", cid_ws_a, workspace_path=r"D:\ws_alpha", initial_num_steps=3)["payload"]),
                cli_event="PreInvocation",
                spool_dir=tmp_companion_config.spool_dir,
                wakeup_port=0,
            )
            process_hook_input(
                json.dumps(make_hook_payload("Stop", cid_ws_a, workspace_path=r"D:\ws_alpha", fully_idle=True, termination_reason="NO_TOOL_CALL")["payload"]),
                cli_event="Stop",
                spool_dir=tmp_companion_config.spool_dir,
                wakeup_port=0,
            )
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and local_capture_2.count() < 1:
                time.sleep(0.05)

            assert local_capture_2.count() == 1
            assert local_capture_2.sent[0].conversation_id == cid_ws_a
        finally:
            runner2.stop()


def test_cli_subcommands_smoke_and_read_only_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir = tmp_path / "app_data"
    gemini_dir = tmp_path / "home" / ".gemini"
    (gemini_dir / "antigravity").mkdir(parents=True, exist_ok=True)
    cfg_path = data_dir / "config.json"

    monkeypatch.setenv("AGY_COMPANION_DATA_DIR", str(data_dir))
    monkeypatch.setenv("AGY_COMPANION_GEMINI_DIR", str(gemini_dir))

    # 1. pair -> saves config.json & pairing.json strictly inside data_dir (never in repo)
    rc_pair = cli_main(
        ["pair", "--config", str(cfg_path), "--host", "127.0.0.1", "--port", "8765", "--json"]
    )
    assert rc_pair == 0
    pairing = json.loads(capsys.readouterr().out)
    assert pairing["server_url"] == "https://127.0.0.1:8765"
    assert len(pairing["cert_sha256"]) == 64
    assert pairing["auth_token"]
    assert pairing["hmac_secret"]
    assert cfg_path.exists()
    assert (data_dir / "pairing.json").exists()

    # 2. test-notify -> records notification in companion.db
    rc_notify = cli_main(["test-notify", "--config", str(cfg_path), "--json"])
    assert rc_notify == 0
    notify_out = json.loads(capsys.readouterr().out)
    assert notify_out["dispatched"] is True

    # 3. status --json
    rc_status = cli_main(["status", "--config", str(cfg_path), "--json"])
    assert rc_status == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["db_exists"] is True
    assert status_out["recent_notifications_count"] == 1
    assert status_out["config"]["auth_token_configured"] is True

    # 4. snapshot
    rc_snap = cli_main(["snapshot", "--config", str(cfg_path)])
    assert rc_snap == 0
    snap_out = json.loads(capsys.readouterr().out)
    assert "compatibility" in snap_out

    # 5. doctor --json & hooks status --json (MUST NOT create or modify hooks.json)
    hooks_file = gemini_dir / "config" / "hooks.json"
    assert not hooks_file.exists()

    rc_doc = cli_main(["doctor", "--config", str(cfg_path), "--json"])
    assert rc_doc == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["credentials_configured"] is True
    assert doc_out["tls_configured"] is True
    assert doc_out["hooks"]["exists"] is False
    assert not hooks_file.exists()

    rc_hooks = cli_main(["hooks", "status", "--config", str(cfg_path), "--json"])
    assert rc_hooks == 0
    hooks_out = json.loads(capsys.readouterr().out)
    assert hooks_out["exists"] is False
    assert hooks_out["companion_installed"] is False
    assert not hooks_file.exists()

    # 6. run --duration 0.3 --port 0
    rc_run = cli_main(["run", "--config", str(cfg_path), "--port", "0", "--duration", "0.3"])
    assert rc_run == 0

    # 7. python -m antigravity_companion doctor --json
    env = os.environ.copy()
    env["AGY_COMPANION_DATA_DIR"] = str(data_dir)
    env["AGY_COMPANION_GEMINI_DIR"] = str(gemini_dir)
    mod_proc = subprocess.run(
        [sys.executable, "-m", "antigravity_companion", "doctor", "--config", str(cfg_path), "--json"],
        cwd=str(REPO_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert mod_proc.returncode == 0
    assert json.loads(mod_proc.stdout)["credentials_configured"] is True

    # 8. run --plain-http clears TLS even if config has cert paths
    rc_plain = cli_main(["run", "--config", str(cfg_path), "--port", "0", "--duration", "0.2", "--plain-http"])
    assert rc_plain == 0


def test_runner_raises_when_configured_tls_files_missing(tmp_companion_config: CompanionConfig) -> None:
    tmp_companion_config.host = "0.0.0.0"
    tmp_companion_config.port = 0
    tmp_companion_config.ssl_certfile = str(tmp_companion_config.certs_dir / "missing.crt")
    tmp_companion_config.ssl_keyfile = str(tmp_companion_config.certs_dir / "missing.key")

    runner = CompanionServiceRunner(tmp_companion_config)
    try:
        with pytest.raises(FileNotFoundError):
            runner._build_uvicorn_server()
    finally:
        runner.stop()
