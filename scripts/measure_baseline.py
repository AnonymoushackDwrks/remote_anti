#!/usr/bin/env python3
"""Reproducible Stage 1 baseline measurement harness for Antigravity Companion.

Measures all 7 metrics from s1.txt Section 15 strictly inside an isolated
temporary directory without touching user ~/.gemini, global hooks, or live DBs:
1. Event detection accuracy across sanitized scenario fixtures
2. Notification delivery latency (hook_entry.py + spool-to-WSS end-to-end)
3. Duplicate notification count (duplicate hooks + service restart)
4. False completion count (Stop(fullyIdle=False), errors, cancellations, baseline)
5. Steady-state CPU usage (%) over --watch-seconds (default 10.0s)
6. Active CompanionServiceRunner memory usage (RSS MB)
7. Recovery behavior (service restart, SQLite lock, truncated JSONL, missed Stop)
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
from pathlib import Path
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from unittest import mock

import psutil
import websockets.sync.client as ws_sync

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from antigravity_companion.adapter.hook_handler import process_hook_input, write_spool_record  # noqa: E402
from antigravity_companion.adapter.sqlite_reader import read_conversation_summaries  # noqa: E402
from antigravity_companion.adapter.transcript_reader import read_incremental_transcript  # noqa: E402
from antigravity_companion.comms import (  # noqa: E402
    build_auth_headers,
    generate_credentials,
    generate_self_signed_cert,
)
from antigravity_companion.config import CompanionConfig  # noqa: E402
from antigravity_companion.engine.monitor_loop import MonitorLoop  # noqa: E402
from antigravity_companion.engine.state_machine import StateMachine  # noqa: E402
from antigravity_companion.models import (  # noqa: E402
    AgentPlatform,
    ConversationState,
    NotificationCategory,
    StateConfidence,
)
from antigravity_companion.notifications import LocalTestProvider, NotificationEngine  # noqa: E402
from antigravity_companion.service.runner import CompanionServiceRunner  # noqa: E402
from antigravity_companion.storage.db import CompanionStore  # noqa: E402
from tests.fixtures.builders import (  # noqa: E402
    create_conversation_db,
    create_summaries_db,
    make_hook_payload,
    write_transcript_jsonl,
)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return ordered[lo]
    frac = rank - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _free_udp_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _make_isolated_config(base: Path, *, wakeup_port: int = 0) -> CompanionConfig:
    data_dir = base / "companion_data"
    gemini_dir = base / "demo_home" / ".gemini"
    cfg = CompanionConfig(
        data_dir=data_dir,
        gemini_dir=gemini_dir,
        local_programs_dir=base / "demo_home" / "Programs",
        roaming_app_data_dir=base / "demo_home" / "Roaming",
        host="127.0.0.1",
        port=0,
        wakeup_port=wakeup_port,
        poll_interval_sec=0.25,
        approval_stall_sec=15.0,
    )
    cfg.ensure_data_dirs()
    (gemini_dir / "antigravity").mkdir(parents=True, exist_ok=True)
    return cfg


def measure_accuracy(base: Path) -> dict[str, Any]:
    """Metric 1: Event detection accuracy across sanitized scenario fixtures."""
    cases: list[dict[str, Any]] = []

    def _record(name: str, expected: Any, actual: Any) -> None:
        cases.append(
            {
                "case": name,
                "expected": str(expected),
                "actual": str(actual),
                "passed": expected == actual,
            }
        )

    # S1: Normal response completion
    sm = StateMachine()
    for ev in ("SessionStart", "PreInvocation", "PostInvocation", "Stop"):
        sm.process_hook_record(make_hook_payload(ev, "m-s1", fully_idle=True, termination_reason="NO_TOOL_CALL"))
    _record("S1_response_completed", ConversationState.RESPONSE_COMPLETED, sm.contexts["m-s1"].conversation.state)

    # S2a: Multi-step task with complete checklist -> TASK_COMPLETED
    cfg_s2 = _make_isolated_config(base / "acc_s2")
    app_s2 = cfg_s2.gemini_dir / "antigravity"
    write_transcript_jsonl(
        app_s2 / "brain" / "m-s2-done" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [
                    {"name": "update_steps", "args": {"steps": [{"status": "done"}, {"status": "skipped"}]}}
                ],
            }
        ],
    )
    write_transcript_jsonl(
        app_s2 / "brain" / "m-s2-inc" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "tool_calls": [
                    {"name": "update_steps", "args": {"steps": [{"status": "done"}, {"status": "pending"}]}}
                ],
            }
        ],
    )
    with CompanionStore(cfg_s2.db_path) as store_s2:
        loop_s2 = MonitorLoop(cfg_s2, store_s2)
        loop_s2.run_once()
        write_spool_record(cfg_s2.spool_dir, make_hook_payload("PreInvocation", "m-s2-done", initial_num_steps=1))
        write_spool_record(cfg_s2.spool_dir, make_hook_payload("Stop", "m-s2-done", fully_idle=True))
        write_spool_record(cfg_s2.spool_dir, make_hook_payload("PreInvocation", "m-s2-inc", initial_num_steps=1))
        write_spool_record(cfg_s2.spool_dir, make_hook_payload("Stop", "m-s2-inc", fully_idle=True))
        loop_s2.run_once()
        _record("S2a_checklist_done_task_completed", ConversationState.TASK_COMPLETED, store_s2.get_conversation("m-s2-done").state)
        _record("S2b_checklist_incomplete_response_only", ConversationState.RESPONSE_COMPLETED, store_s2.get_conversation("m-s2-inc").state)

    # S3: Background dual-Stop
    sm3 = StateMachine()
    sm3.process_hook_record(make_hook_payload("SessionStart", "m-s3"))
    sm3.process_hook_record(make_hook_payload("PreInvocation", "m-s3", initial_num_steps=1))
    sm3.process_hook_record(make_hook_payload("Stop", "m-s3", fully_idle=False, termination_reason="NO_TOOL_CALL"))
    _record("S3a_stop_fully_idle_false_bg", ConversationState.BACKGROUND_TASK_RUNNING, sm3.contexts["m-s3"].conversation.state)
    sm3.process_hook_record(make_hook_payload("PostToolUse", "m-s3", step_idx=2, tool_name="run_command"))
    sm3.process_hook_record(make_hook_payload("PreInvocation", "m-s3", initial_num_steps=3))
    sm3.process_hook_record(make_hook_payload("Stop", "m-s3", fully_idle=True, termination_reason="NO_TOOL_CALL"))
    _record("S3b_bg_final_stop_task_completed", ConversationState.TASK_COMPLETED, sm3.contexts["m-s3"].conversation.state)

    # S4, S5a, S5b, S6 via MonitorLoop
    cfg_w = _make_isolated_config(base / "acc_wait")
    app_w = cfg_w.gemini_dir / "antigravity"
    write_transcript_jsonl(
        app_w / "brain" / "m-q" / ".system_generated" / "logs" / "transcript.jsonl",
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "ask_question", "args": {}}]}],
    )
    create_conversation_db(app_w / "conversations" / "m-q.db", steps=[{"idx": 1, "step_type": 15, "status": 3}])
    create_conversation_db(app_w / "conversations" / "m-perm.db", steps=[{"idx": 2, "step_type": 132, "status": 2, "has_permissions_blob": True}])
    create_conversation_db(app_w / "conversations" / "m-stall.db", steps=[{"idx": 2, "step_type": 132, "status": 2}])
    write_transcript_jsonl(
        app_w / "brain" / "m-art" / ".system_generated" / "logs" / "transcript.jsonl",
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": [{"name": "write_to_file", "args": {"ArtifactMetadata": {"UserFacing": True}}}]}],
    )
    create_conversation_db(app_w / "conversations" / "m-art.db", steps=[{"idx": 1, "step_type": 15, "status": 3}])

    with CompanionStore(cfg_w.db_path) as store_w:
        loop_w = MonitorLoop(cfg_w, store_w)
        loop_w.run_once()
        create_summaries_db(
            app_w / "conversation_summaries.db",
            rows=[
                {"conversation_id": "m-q", "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2},
                {"conversation_id": "m-perm", "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 3},
                {"conversation_id": "m-stall", "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 3},
                {"conversation_id": "m-art", "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2},
            ],
        )
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"):
            loop_w.run_once()
            for cid in ("m-stall", "m-art"):
                loop_w.state_machine.contexts[cid].last_step_progress_monotonic -= 20.0
            loop_w.run_once()
        _record("S4_user_input_required", ConversationState.WAITING_FOR_USER_INPUT, store_w.get_conversation("m-q").state)
        _record("S5a_confirmed_approval", ConversationState.WAITING_FOR_APPROVAL, store_w.get_conversation("m-perm").state)
        _record("S5b_stalled_possible_attention", ConversationState.WAITING_FOR_APPROVAL, store_w.get_conversation("m-stall").state)
        _record("S6_artifact_review_uncertain", ConversationState.WAITING_FOR_ARTIFACT_REVIEW, store_w.get_conversation("m-art").state)

    # S7, S8, S9
    sm7 = StateMachine()
    sm7.process_hook_record(make_hook_payload("Stop", "m-s7", termination_reason="USER_CANCELED"))
    _record("S7_cancelled", ConversationState.CANCELLED, sm7.contexts["m-s7"].conversation.state)

    sm7.process_hook_record(make_hook_payload("SessionStart", "m-s8"))
    sm7.process_hook_record(make_hook_payload("PreInvocation", "m-s8", initial_num_steps=1))
    out_rec = sm7.process_hook_record(make_hook_payload("PostToolUse", "m-s8", step_idx=2, error="file missing"))
    _record("S8_recoverable_error_stays_running", ConversationState.RUNNING, out_rec.conversation.state if out_rec else None)

    sm7.process_hook_record(make_hook_payload("Stop", "m-s9", termination_reason="ERROR", error="boom"))
    _record("S9_terminal_error", ConversationState.ERROR, sm7.contexts["m-s9"].conversation.state)

    # S10/11: Multi-conversation workspace isolation
    sm10 = StateMachine()
    sm10.process_hook_record(make_hook_payload("PreInvocation", "m-iso-a", workspace_path=r"D:\ws_a", initial_num_steps=1))
    sm10.process_hook_record(make_hook_payload("PreInvocation", "m-iso-b", workspace_path=r"D:\ws_b", initial_num_steps=1))
    sm10.process_hook_record(make_hook_payload("Stop", "m-iso-a", workspace_path=r"D:\ws_a", fully_idle=True))
    _record("S10_11_isolated_a_done", ConversationState.RESPONSE_COMPLETED, sm10.contexts["m-iso-a"].conversation.state)
    _record("S10_11_isolated_b_still_generating", ConversationState.GENERATING_RESPONSE, sm10.contexts["m-iso-b"].conversation.state)

    # S14: Stale RUNNING -> OFFLINE
    cfg_14 = _make_isolated_config(base / "acc_14")
    app_14 = cfg_14.gemini_dir / "antigravity"
    create_summaries_db(
        app_14 / "conversation_summaries.db",
        rows=[{"conversation_id": "m-s14", "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2}],
    )
    with CompanionStore(cfg_14.db_path) as store_14:
        loop_14 = MonitorLoop(cfg_14, store_14)
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="unlocked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[]):
            loop_14.run_once()
        _record("S14_stale_running_offline", ConversationState.OFFLINE, store_14.get_conversation("m-s14").state)

    # S18: Missing Stop -> RESPONSE_COMPLETED (inferred)
    cfg_18 = _make_isolated_config(base / "acc_18")
    app_18 = cfg_18.gemini_dir / "antigravity"
    write_transcript_jsonl(
        app_18 / "brain" / "m-s18" / ".system_generated" / "logs" / "transcript.jsonl",
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Done"}],
    )
    create_conversation_db(app_18 / "conversations" / "m-s18.db", steps=[{"idx": 1, "step_type": 15, "status": 3}])
    with CompanionStore(cfg_18.db_path) as store_18:
        loop_18 = MonitorLoop(cfg_18, store_18)
        loop_18.run_once()
        create_summaries_db(app_18 / "conversation_summaries.db", rows=[{"conversation_id": "m-s18", "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2}])
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop_18.run_once()
        create_summaries_db(app_18 / "conversation_summaries.db", rows=[{"conversation_id": "m-s18", "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2}])
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="unlocked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop_18.run_once()
        _record("S18_missing_stop_inferred_complete", ConversationState.RESPONSE_COMPLETED, store_18.get_conversation("m-s18").state)

    # S19: Malformed hook payload
    stdout_mal, rec_mal = process_hook_input("{bad json", cli_event="Stop", spool_dir=base / "acc_mal_spool", wakeup_port=0)
    _record("S19_malformed_hook_safe", (stdout_mal, rec_mal["parse_error"] is not None), ("{}", True))

    passed = sum(1 for c in cases if c["passed"])
    total = len(cases)
    return {
        "correct": passed,
        "total": total,
        "accuracy_pct": round((passed / total) * 100.0, 2) if total else 0.0,
        "cases": cases,
    }


def measure_hook_latency(base: Path, iterations: int = 10) -> dict[str, Any]:
    """Metric 2a: hook_entry.py subprocess cold-start execution latency."""
    spool_dir = base / "hook_lat_spool"
    payload = json.dumps(make_hook_payload("Stop", "cid-lat")["payload"])
    env = os.environ.copy()
    env["AGY_COMPANION_DATA_DIR"] = str(base / "hook_lat_data")
    hook_script = REPO_ROOT / "hook_entry.py"

    samples_ms: list[float] = []
    for _ in range(iterations):
        t0 = time.perf_counter()
        proc = subprocess.run(
            [sys.executable, str(hook_script), "--event", "Stop", "--spool-dir", str(spool_dir), "--wakeup-port", "0"],
            input=payload,
            env=env,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        dt_ms = (time.perf_counter() - t0) * 1000.0
        if proc.returncode != 0:
            raise RuntimeError(f"hook_entry.py failed: {proc.stderr}")
        samples_ms.append(dt_ms)

    return {
        "iterations": iterations,
        "p50_ms": round(_percentile(samples_ms, 50), 2),
        "p95_ms": round(_percentile(samples_ms, 95), 2),
        "max_ms": round(max(samples_ms), 2),
        "min_ms": round(min(samples_ms), 2),
    }


def measure_service_latency_cpu_ram_and_dedup(
    base: Path,
    *,
    watch_seconds: float,
) -> dict[str, Any]:
    """Metrics 2b, 3, 4, 5, 6: E2E WSS latency, duplicates, false completions, steady-state CPU & RSS."""
    wakeup_port = _free_udp_port()
    cfg = _make_isolated_config(base / "e2e_service", wakeup_port=wakeup_port)
    app_dir = cfg.gemini_dir / "antigravity"
    token, secret = generate_credentials()
    cert_path, key_path, _ = generate_self_signed_cert(cfg.certs_dir)
    cfg.auth_token = token
    cfg.hmac_secret = secret
    cfg.ssl_certfile = str(cert_path)
    cfg.ssl_keyfile = str(key_path)

    # Pre-populate 10 historical baseline rows (S23 + false completion checks)
    hist_rows = [
        {
            "conversation_id": f"cid-hist-{i}",
            "status": "CASCADE_RUN_STATUS_IDLE",
            "not_fully_idle": 0,
            "step_count": 4,
            "last_modified_time": "2026-11-30T10:00:00Z",
        }
        for i in range(9)
    ]
    hist_rows.append(
        {
            "conversation_id": "cid-hist-err",
            "status": "CASCADE_RUN_STATUS_IDLE",
            "not_fully_idle": 0,
            "step_count": 2,
            "last_modified_time": "2026-11-30T11:00:00Z",
        }
    )
    create_conversation_db(
        app_dir / "conversations" / "cid-hist-err.db",
        steps=[{"idx": 1, "step_type": 132, "status": 7, "has_error_details": True}],
    )
    create_summaries_db(app_dir / "conversation_summaries.db", rows=hist_rows)

    proc = psutil.Process(os.getpid())
    rss_before_mb = proc.memory_info().rss / (1024 * 1024)

    local_capture = LocalTestProvider(name="bench_local")
    ssl_ctx = ssl.create_default_context(cafile=str(cert_path))

    e2e_latencies_ms: list[float] = []
    duplicate_count = 0
    false_completion_count = 0
    cpu_pct = 0.0
    rss_active_mb = rss_before_mb

    with mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[]):
        runner = CompanionServiceRunner(cfg, extra_providers=[local_capture], heartbeat_interval_sec=20.0)
        port = runner.start_background()
        try:
            time.sleep(0.3)
            # Historical baseline must emit 0 notifications
            false_completion_count += sum(
                1
                for n in local_capture.sent
                if n.category in (NotificationCategory.RESPONSE_COMPLETED, NotificationCategory.TASK_COMPLETED)
            )

            ws_headers = build_auth_headers(token, secret, "GET", "/ws/v1/events", b"")
            with ws_sync.connect(
                f"wss://127.0.0.1:{port}/ws/v1/events",
                additional_headers=ws_headers,
                ssl=ssl_ctx,
                open_timeout=5.0,
            ) as ws:
                _ = json.loads(ws.recv(timeout=3.0))  # state_snapshot

                # 5 live turn deliveries to measure spool -> UDP wakeup -> MonitorLoop -> WSS push latency
                for turn in range(5):
                    step_base = 1 + turn * 2
                    process_hook_input(
                        json.dumps(make_hook_payload("PreInvocation", "cid-e2e", initial_num_steps=step_base)["payload"]),
                        cli_event="PreInvocation",
                        spool_dir=cfg.spool_dir,
                        wakeup_port=wakeup_port,
                    )
                    time.sleep(0.05)

                    stop_payload = make_hook_payload(
                        "Stop",
                        "cid-e2e",
                        execution_num=0,
                        fully_idle=True,
                        termination_reason="NO_TOOL_CALL",
                    )["payload"]
                    t0 = time.perf_counter()
                    process_hook_input(
                        json.dumps(stop_payload),
                        cli_event="Stop",
                        spool_dir=cfg.spool_dir,
                        wakeup_port=wakeup_port,
                    )

                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        frame = json.loads(ws.recv(timeout=2.0))
                        if frame.get("type") == "notification":
                            e2e_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                            break

                # Ensure all providers in NotificationEngine finished dispatching the 5 turns
                wait_prov = time.monotonic() + 2.0
                while local_capture.count() < 5 and time.monotonic() < wait_prov:
                    time.sleep(0.02)

                # Duplicate hook test + false-completion negative checks
                before_dup = local_capture.count()
                dup_stop = make_hook_payload(
                    "Stop",
                    "cid-e2e",
                    execution_num=0,
                    fully_idle=True,
                    termination_reason="NO_TOOL_CALL",
                )["payload"]
                process_hook_input(json.dumps(dup_stop), cli_event="Stop", spool_dir=cfg.spool_dir, wakeup_port=wakeup_port)
                time.sleep(0.4)
                duplicate_count += max(0, local_capture.count() - before_dup)

                # False completion check: Stop(fullyIdle=False), Error, Cancellation
                before_neg = local_capture.count()
                process_hook_input(
                    json.dumps(make_hook_payload("PreInvocation", "cid-bg", initial_num_steps=1)["payload"]),
                    cli_event="PreInvocation",
                    spool_dir=cfg.spool_dir,
                    wakeup_port=wakeup_port,
                )
                process_hook_input(
                    json.dumps(make_hook_payload("Stop", "cid-bg", fully_idle=False, termination_reason="NO_TOOL_CALL")["payload"]),
                    cli_event="Stop",
                    spool_dir=cfg.spool_dir,
                    wakeup_port=wakeup_port,
                )
                process_hook_input(
                    json.dumps(make_hook_payload("Stop", "cid-err", termination_reason="ERROR", error="fail")["payload"]),
                    cli_event="Stop",
                    spool_dir=cfg.spool_dir,
                    wakeup_port=wakeup_port,
                )
                process_hook_input(
                    json.dumps(make_hook_payload("Stop", "cid-cancel", termination_reason="USER_CANCELED")["payload"]),
                    cli_event="Stop",
                    spool_dir=cfg.spool_dir,
                    wakeup_port=wakeup_port,
                )
                time.sleep(0.5)
                new_notifs = local_capture.sent[before_neg:]
                false_completion_count += sum(
                    1 for n in new_notifs if n.category == NotificationCategory.TASK_COMPLETED
                )
                # Also verify Stop(ERROR) and Stop(USER_CANCELED) never emit RESPONSE_COMPLETED
                false_completion_count += sum(
                    1
                    for n in new_notifs
                    if n.conversation_id in ("cid-err", "cid-cancel")
                    and n.category in (NotificationCategory.RESPONSE_COMPLETED, NotificationCategory.TASK_COMPLETED)
                )

                # Steady-state CPU & Memory measurement window
                proc.cpu_percent(interval=None)
                cpu_pct = proc.cpu_percent(interval=max(0.5, watch_seconds))
                rss_active_mb = proc.memory_info().rss / (1024 * 1024)
        finally:
            runner.stop()

    # Metric 3b & 7a: Service restart recovery without duplicate completion notifications
    t_restart0 = time.perf_counter()
    local_restart = LocalTestProvider(name="bench_restart")
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[]):
        runner2 = CompanionServiceRunner(cfg, extra_providers=[local_restart])
        runner2.start_background()
        try:
            time.sleep(0.4)
            duplicate_count += local_restart.count()
            restart_ok = (
                local_restart.count() == 0
                and runner2.store.get_conversation("cid-e2e") is not None
                and runner2.store.get_conversation("cid-e2e").state == ConversationState.RESPONSE_COMPLETED
            )
        finally:
            runner2.stop()
    restart_recovery_ms = (time.perf_counter() - t_restart0) * 1000.0

    return {
        "e2e_wss_latency": {
            "iterations": len(e2e_latencies_ms),
            "p50_ms": round(_percentile(e2e_latencies_ms, 50), 2),
            "p95_ms": round(_percentile(e2e_latencies_ms, 95), 2),
            "max_ms": round(max(e2e_latencies_ms), 2) if e2e_latencies_ms else 0.0,
        },
        "duplicate_notification_count": duplicate_count,
        "false_completion_count": false_completion_count,
        "cpu_usage": {
            "watch_seconds": watch_seconds,
            "process_cpu_percent": round(cpu_pct, 2),
            "logical_cpus": psutil.cpu_count(logical=True) or 1,
        },
        "memory_usage": {
            "rss_before_service_mb": round(rss_before_mb, 2),
            "rss_active_service_mb": round(rss_active_mb, 2),
            "rss_delta_mb": round(max(0.0, rss_active_mb - rss_before_mb), 2),
        },
        "restart_recovery": {
            "ok": restart_ok,
            "elapsed_ms": round(restart_recovery_ms, 2),
        },
    }


def measure_recovery_behaviors(base: Path) -> dict[str, Any]:
    """Metric 7b-d: SQLite lock contention, partial/truncated JSONL, and missed Stop recovery."""
    # 7b: Temporary SQLite exclusive lock contention
    db_path = base / "lock_test.db"
    create_summaries_db(
        db_path,
        rows=[{"conversation_id": "cid-lock", "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 1}],
    )
    locked_ev = threading.Event()
    release_ev = threading.Event()

    def _hold_exclusive_lock() -> None:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            conn.execute("BEGIN EXCLUSIVE")
            locked_ev.set()
            release_ev.wait(timeout=1.0)
            conn.commit()
        finally:
            conn.close()

    locker = threading.Thread(target=_hold_exclusive_lock, daemon=True)
    locker.start()
    locked_ev.wait(timeout=2.0)

    def _trigger_release() -> None:
        time.sleep(0.12)
        release_ev.set()

    releaser = threading.Thread(target=_trigger_release, daemon=True)
    t_lock0 = time.perf_counter()
    releaser.start()
    lock_res = read_conversation_summaries(db_path)
    releaser.join(timeout=2.0)
    locker.join(timeout=2.0)
    lock_elapsed_ms = (time.perf_counter() - t_lock0) * 1000.0

    # 7c: Partial JSONL line + truncation recovery
    tr_path = base / "transcript.jsonl"
    tr_path.write_text('{"step_index":0,"type":"USER_INPUT","status":"DONE"}\n{"step_index":1,"type":"PLANNER_', encoding="utf-8")
    t_tr0 = time.perf_counter()
    res1 = read_incremental_transcript(tr_path)
    with tr_path.open("a", encoding="utf-8") as fh:
        fh.write('RESPONSE","status":"DONE","content":"ok"}\n')
    res2 = read_incremental_transcript(tr_path, res1.checkpoint)
    # Truncate and rewrite smaller file
    tr_path.write_text('{"step_index":0,"type":"USER_INPUT","status":"DONE"}\n', encoding="utf-8")
    res3 = read_incremental_transcript(tr_path, res2.checkpoint)
    tr_elapsed_ms = (time.perf_counter() - t_tr0) * 1000.0
    jsonl_ok = (
        len(res1.new_steps) == 1
        and len(res2.new_steps) == 1
        and res2.new_steps[0].step_type == "PLANNER_RESPONSE"
        and res3.restarted_read is True
        and len(res3.new_steps) == 1
    )

    # 7d: Missed Stop reconciliation
    cfg_m = _make_isolated_config(base / "miss_stop")
    app_m = cfg_m.gemini_dir / "antigravity"
    write_transcript_jsonl(
        app_m / "brain" / "cid-miss" / ".system_generated" / "logs" / "transcript.jsonl",
        [{"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Finished"}],
    )
    create_conversation_db(app_m / "conversations" / "cid-miss.db", steps=[{"idx": 1, "step_type": 15, "status": 3}])
    t_miss0 = time.perf_counter()
    with CompanionStore(cfg_m.db_path) as store_m:
        loop_m = MonitorLoop(cfg_m, store_m)
        loop_m.run_once()
        create_summaries_db(app_m / "conversation_summaries.db", rows=[{"conversation_id": "cid-miss", "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2}])
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop_m.run_once()
        create_summaries_db(app_m / "conversation_summaries.db", rows=[{"conversation_id": "cid-miss", "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2}])
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="unlocked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop_m.run_once()
        conv_miss = store_m.get_conversation("cid-miss")
    miss_elapsed_ms = (time.perf_counter() - t_miss0) * 1000.0
    miss_ok = (
        conv_miss is not None
        and conv_miss.state == ConversationState.RESPONSE_COMPLETED
        and conv_miss.state_confidence == StateConfidence.INFERRED
    )

    return {
        "sqlite_lock_recovery": {
            "ok": bool(lock_res.ok and lock_res.data and len(lock_res.data) == 1),
            "elapsed_ms": round(lock_elapsed_ms, 2),
        },
        "truncated_jsonl_recovery": {
            "ok": jsonl_ok,
            "elapsed_ms": round(tr_elapsed_ms, 2),
        },
        "missed_stop_recovery": {
            "ok": miss_ok,
            "elapsed_ms": round(miss_elapsed_ms, 2),
        },
    }


def _close_service_logger_handlers() -> None:
    logger = logging.getLogger("antigravity_companion.service")
    for h in list(logger.handlers):
        logger.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass


def run_benchmark(*, watch_seconds: float = 10.0) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="agy_companion_bench_", ignore_cleanup_errors=True) as tmp_dir:
        base = Path(tmp_dir)
        accuracy = measure_accuracy(base)
        hook_lat = measure_hook_latency(base, iterations=10)
        svc_metrics = measure_service_latency_cpu_ram_and_dedup(base, watch_seconds=watch_seconds)
        recovery_other = measure_recovery_behaviors(base)
        _close_service_logger_handlers()

    return {
        "environment": {
            "python_version": sys.version.split()[0],
            "platform": sys.platform,
            "watch_seconds": watch_seconds,
        },
        "event_detection_accuracy": {
            "correct": accuracy["correct"],
            "total": accuracy["total"],
            "accuracy_pct": accuracy["accuracy_pct"],
        },
        "notification_delivery_latency": {
            "hook_entry_subprocess": hook_lat,
            "spool_to_wss_e2e": svc_metrics["e2e_wss_latency"],
        },
        "duplicate_notification_count": svc_metrics["duplicate_notification_count"],
        "false_completion_count": svc_metrics["false_completion_count"],
        "cpu_usage": svc_metrics["cpu_usage"],
        "memory_usage": svc_metrics["memory_usage"],
        "recovery_behavior": {
            "service_restart_recovery": svc_metrics["restart_recovery"],
            **recovery_other,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run reproducible Stage 1 baseline measurements for Antigravity Companion",
    )
    parser.add_argument(
        "--watch-seconds",
        type=float,
        default=10.0,
        help="Steady-state CPU watch window in seconds (default: 10.0)",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    args = parser.parse_args(argv)

    results = run_benchmark(watch_seconds=max(0.5, float(args.watch_seconds)))
    if args.json:
        print(json.dumps(results, indent=2))
        return 0

    acc = results["event_detection_accuracy"]
    hook_lat = results["notification_delivery_latency"]["hook_entry_subprocess"]
    e2e_lat = results["notification_delivery_latency"]["spool_to_wss_e2e"]
    cpu = results["cpu_usage"]
    mem = results["memory_usage"]
    rec = results["recovery_behavior"]

    print("=== Antigravity Companion Baseline Benchmark ===")
    print(f"1. Event detection accuracy:     {acc['correct']}/{acc['total']} ({acc['accuracy_pct']}%)")
    print(f"2a. hook_entry.py latency:       p50={hook_lat['p50_ms']} ms, p95={hook_lat['p95_ms']} ms (n={hook_lat['iterations']})")
    print(f"2b. Spool-to-WSS E2E latency:    p50={e2e_lat['p50_ms']} ms, p95={e2e_lat['p95_ms']} ms (n={e2e_lat['iterations']})")
    print(f"3. Duplicate notification count: {results['duplicate_notification_count']}")
    print(f"4. False completion count:       {results['false_completion_count']}")
    print(f"5. Steady-state CPU ({cpu['watch_seconds']}s):    {cpu['process_cpu_percent']}% (logical CPUs={cpu['logical_cpus']})")
    print(f"6. Active service memory RSS:    {mem['rss_active_service_mb']} MB (before={mem['rss_before_service_mb']} MB, delta={mem['rss_delta_mb']} MB)")
    print("7. Recovery behavior:")
    for key, val in rec.items():
        print(f"   - {key}: ok={val['ok']} ({val['elapsed_ms']} ms)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
