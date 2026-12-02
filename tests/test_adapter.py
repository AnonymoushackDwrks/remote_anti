"""Tests for Layer A Antigravity Adapter (hooks, paths, SQLite, JSONL, liveness, compat)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from unittest import mock

import pytest

from antigravity_companion.adapter.antigravity_adapter import AntigravityAdapter
from antigravity_companion.adapter.compat import check_compatibility, read_safe_daemon_ls_versions
from antigravity_companion.adapter.liveness import check_presence_lock, infer_agent_platform
from antigravity_companion.adapter.paths import (
    discover_app_data_roots,
    extract_workspace_name,
    normalize_workspace_uri,
)
from antigravity_companion.adapter.sqlite_reader import (
    read_conversation_db,
    read_conversation_summaries,
    retry_on_locked,
)
from antigravity_companion.adapter.transcript_reader import (
    TranscriptCheckpoint,
    read_incremental_transcript,
)
from antigravity_companion.config import CompanionConfig
from antigravity_companion.models import AgentPlatform
from tests.fixtures.builders import (
    create_conversation_db,
    create_summaries_db,
    write_transcript_jsonl,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_ENTRY = REPO_ROOT / "hook_entry.py"


def test_workspace_uri_normalization_and_name_extraction() -> None:
    assert normalize_workspace_uri("file:///d%3A/work/Alpha") == "file:///d:/work/Alpha"
    assert normalize_workspace_uri("file:///D:/work/Alpha/") == "file:///d:/work/Alpha"
    assert normalize_workspace_uri(r"D:\work\Alpha") == "file:///d:/work/Alpha"
    assert normalize_workspace_uri(r"d:\work\Alpha\\") == "file:///d:/work/Alpha"
    assert extract_workspace_name("file:///d%3A/work/Alpha") == "Alpha"
    assert extract_workspace_name(r"C:\work\sample_repo") == "sample_repo"
    assert extract_workspace_name("") == "unknown"


def test_dynamic_app_data_discovery_and_ide_migration(tmp_path: Path) -> None:
    gemini = tmp_path / ".gemini"
    (gemini / "antigravity").mkdir(parents=True)
    (gemini / "antigravity-ide").mkdir(parents=True)
    (gemini / "antigravity-ide" / ".ide_migration").write_text("2026-10-29", encoding="utf-8")

    roots, migrated = discover_app_data_roots(gemini)
    assert migrated is True
    assert [r.name for r in roots] == ["antigravity"]

    # Create antigravity-cli dynamically after startup
    (gemini / "antigravity-cli").mkdir(parents=True)
    roots2, _ = discover_app_data_roots(gemini)
    assert [r.name for r in roots2] == ["antigravity", "antigravity-cli"]

    # Without .ide_migration, antigravity-ide is discovered
    (gemini / "antigravity-ide" / ".ide_migration").unlink()
    roots3, migrated3 = discover_app_data_roots(gemini)
    assert migrated3 is False
    assert "antigravity-ide" in [r.name for r in roots3]


def test_hook_import_path_is_strictly_stdlib_only() -> None:
    code = (
        "import sys; "
        "import antigravity_companion, antigravity_companion.config, "
        "antigravity_companion.adapter, antigravity_companion.adapter.hook_handler; "
        "forbidden = {'pydantic', 'psutil', 'sqlite3', 'watchdog', 'fastapi'}; "
        "found = sorted(forbidden & set(sys.modules)); "
        "assert not found, f'Forbidden modules imported: {found}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_hook_entry_pretooluse_zero_bytes_and_latency(tmp_path: Path) -> None:
    """Scenario 22 & Non-Interfering PreToolUse 0-byte stdout + <120 ms latency."""
    spool_dir = tmp_path / "spool"
    payload = {
        "hookEventName": "PreToolUse",
        "conversationId": "cid-hook-1",
        "cwd": r"C:\work\sample_repo",
        "stepIdx": 2,
        "toolCall": {"id": "c1", "name": "run_command", "args": {"CommandLine": "pytest"}},
        "workspacePaths": [r"C:\work\sample_repo"],
        "lastUserInput": "Run tests",
        "modelName": "gemini-3.8-flash-low",
    }
    env = os.environ.copy()
    env["AGY_COMPANION_DATA_DIR"] = str(tmp_path)

    # Warm-up once to avoid cold filesystem cache skew, then measure
    times_ms: list[float] = []
    for _ in range(3):
        t0 = time.perf_counter()
        proc = subprocess.run(
            [
                sys.executable,
                str(HOOK_ENTRY),
                "--event",
                "PreToolUse",
                "--spool-dir",
                str(spool_dir),
                "--wakeup-port",
                "49999",
            ],
            input=json.dumps(payload),
            cwd=str(tmp_path),  # Intentionally NOT repo root (simulates ~/.gemini/config cwd)
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        times_ms.append(elapsed_ms)
        assert proc.returncode == 0
        assert proc.stdout == ""  # CRITICAL: 0 bytes for PreToolUse!

    assert min(times_ms) < 120.0, f"Hook latency too slow: {times_ms}"
    spool_files = list(spool_dir.glob("*.json"))
    assert len(spool_files) == 3
    assert not list(spool_dir.glob("*.tmp"))


def test_hook_entry_malformed_stdin_and_secret_redaction(tmp_path: Path) -> None:
    """Scenario 19: malformed/empty stdin exits 0 with '{}' and captures parse_error; secrets redacted."""
    spool_dir = tmp_path / "spool"
    env = os.environ.copy()
    env["AGY_COMPANION_DATA_DIR"] = str(tmp_path)

    # 1. Malformed JSON
    proc_bad = subprocess.run(
        [sys.executable, str(HOOK_ENTRY), "--event", "Stop", "--spool-dir", str(spool_dir), "--wakeup-port", "0"],
        input="{not-valid-json",
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad.returncode == 0
    assert proc_bad.stdout == "{}"

    # 2. Empty stdin
    proc_empty = subprocess.run(
        [sys.executable, str(HOOK_ENTRY), "--event", "SessionStart", "--spool-dir", str(spool_dir), "--wakeup-port", "0"],
        input="",
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_empty.returncode == 0
    assert proc_empty.stdout == "{}"

    # 3. Secret key/value redaction + truncation (both '=' and space-separated CLI flags)
    secret_payload = {
        "hookEventName": "PostToolUse",
        "conversationId": "cid-sec",
        "csrfToken": "super_secret_csrf_123",
        "lastUserInput": "Bearer secret_token_abc " + ("x" * 500),
        "toolCall": {
            "name": "run_command",
            "args": {
                "CommandLine": "cmd --api_key=my_secret_key --api_key my_secret_val --csrf_token my_csrf_val --token space_tok_456"
            },
        },
    }
    proc_sec = subprocess.run(
        [sys.executable, str(HOOK_ENTRY), "--event", "PostToolUse", "--spool-dir", str(spool_dir), "--wakeup-port", "0"],
        input=json.dumps(secret_payload),
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_sec.returncode == 0
    assert proc_sec.stdout == "{}"

    files = sorted(spool_dir.glob("*.json"))
    assert len(files) == 3
    records = [json.loads(p.read_text(encoding="utf-8")) for p in files]
    assert records[0]["parse_error"] is not None
    assert records[1]["parse_error"] is None
    sec_text = json.dumps(records[2])
    assert "super_secret_csrf_123" not in sec_text
    assert "secret_token_abc" not in sec_text
    assert "my_secret_key" not in sec_text
    assert "my_secret_val" not in sec_text
    assert "my_csrf_val" not in sec_text
    assert "space_tok_456" not in sec_text
    assert records[2]["payload"]["lastUserInput"]["_truncated"] is True


def test_hook_entry_binary_invalid_utf8_stdin_never_crashes(tmp_path: Path) -> None:
    """Binary / invalid UTF-8 bytes on stdin must exit 0, respect stdout contract, and write spool."""
    spool_dir = tmp_path / "spool_bin"
    env = os.environ.copy()
    env["AGY_COMPANION_DATA_DIR"] = str(tmp_path)
    garbage = b"\xff\xfe\x00\x80\xc3\x28"

    proc_pre = subprocess.run(
        [sys.executable, str(HOOK_ENTRY), "--event", "PreToolUse", "--spool-dir", str(spool_dir), "--wakeup-port", "0"],
        input=garbage,
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc_pre.returncode == 0, proc_pre.stderr
    assert proc_pre.stdout == b""

    proc_post = subprocess.run(
        [sys.executable, str(HOOK_ENTRY), "--event", "PostToolUse", "--spool-dir", str(spool_dir), "--wakeup-port", "0"],
        input=garbage,
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        check=False,
    )
    assert proc_post.returncode == 0, proc_post.stderr
    assert proc_post.stdout == b"{}"

    spool_files = sorted(spool_dir.glob("*.json"))
    assert len(spool_files) == 2
    for sp in spool_files:
        rec = json.loads(sp.read_text(encoding="utf-8"))
        assert rec["parse_error"] is not None


def test_sqlite_summaries_active_first_and_lock_retry(tmp_path: Path) -> None:
    """Scenario 20 + Phase 0 0001-01-01 active-first ordering."""
    db_path = tmp_path / "conversation_summaries.db"
    create_summaries_db(
        db_path,
        rows=[
            {
                "conversation_id": "cid-old-idle",
                "status": "CASCADE_RUN_STATUS_IDLE",
                "not_fully_idle": 0,
                "last_modified_time": "2026-12-01T12:00:00Z",
                "workspace_uris": ["file:///d%3A/work/repoA"],
            },
            {
                "conversation_id": "cid-new-cli-running",
                "status": "CASCADE_RUN_STATUS_RUNNING",
                "not_fully_idle": 1,
                "last_modified_time": "0001-01-01 00:00:00+00:00",
                "workspace_uris": ["file:///d:/work/repoB"],
            },
        ],
    )

    res = read_conversation_summaries(db_path, limit=1)
    assert res.ok is True
    assert res.data is not None
    assert len(res.data) == 1
    assert res.data[0].conversation_id == "cid-new-cli-running"

    # Simulated transient SQLite lock recovery
    attempts = {"count": 0}

    def flaky_op() -> str:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise sqlite3.OperationalError("database is locked")
        return "recovered"

    retry_res = retry_on_locked(flaky_op, max_attempts=4, base_delay=0.005)
    assert retry_res.ok is True
    assert retry_res.data == "recovered"
    assert attempts["count"] == 3

    # Persistent lock returns typed AdapterReadResult without raising
    def always_locked() -> str:
        raise sqlite3.OperationalError("database is locked")

    fail_res = retry_on_locked(always_locked, max_attempts=2, base_delay=0.002)
    assert fail_res.ok is False
    assert fail_res.error_kind == "locked"


def test_conversation_db_step_enums(tmp_path: Path) -> None:
    db_path = tmp_path / "cid-1.db"
    create_conversation_db(
        db_path,
        steps=[
            {"idx": 0, "step_type": 14, "status": 3},
            {"idx": 1, "step_type": 15, "status": 3},
            {"idx": 2, "step_type": 132, "status": 2, "has_permissions_blob": True},
        ],
    )
    res = read_conversation_db(db_path)
    assert res.ok and res.data is not None
    assert res.data.total_steps == 3
    assert len(res.data.active_steps) == 1
    assert res.data.active_steps[0].idx == 2
    assert res.data.active_steps[0].has_permissions_blob is True


def test_incremental_transcript_partial_truncation_and_update_steps(tmp_path: Path) -> None:
    """Scenario 21: incremental offset, partial line buffer, truncation reset, update_steps, full fallback."""
    logs_dir = tmp_path / "brain" / "cid-1" / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True)
    tpath = logs_dir / "transcript.jsonl"
    fpath = logs_dir / "transcript_full.jsonl"

    line1 = json.dumps(
        {
            "step_index": 0,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "created_at": "2026-12-01T10:00:00Z",
        }
    )
    line2_full = json.dumps(
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "model": "gemini-3.8-flash-low",
            "content": "Full response text from transcript_full",
            "tool_calls": [
                {
                    "name": "update_steps",
                    "args": {
                        "steps": [
                            {"status": "done", "title": "Step 1"},
                            {"status": "in_progress", "title": "Step 2"},
                            {"status": "pending", "title": "Step 3"},
                        ]
                    },
                }
            ],
        }
    )
    line2_compact = json.dumps(
        {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "model": "gemini-3.8-flash-low",
            "content": "Short...",
            "truncated_fields": ["content"],
            "tool_calls": [
                {
                    "name": "update_steps",
                    "args": {
                        "steps": [
                            {"status": "done", "title": "Step 1"},
                            {"status": "in_progress", "title": "Step 2"},
                            {"status": "pending", "title": "Step 3"},
                        ]
                    },
                }
            ],
        }
    )
    fpath.write_text(line1 + "\n" + line2_full + "\n", encoding="utf-8")

    # Write line1 + HALF of line2 (no trailing newline)
    half = line2_compact[: len(line2_compact) // 2]
    rest = line2_compact[len(line2_compact) // 2 :] + "\n"
    tpath.write_text(line1 + "\n" + half, encoding="utf-8")

    r1 = read_incremental_transcript(tpath, TranscriptCheckpoint(), full_transcript_path=fpath)
    assert r1.exists is True
    assert len(r1.new_steps) == 1
    assert r1.new_steps[0].step_index == 0
    assert r1.checkpoint.partial_buffer == half

    # Append remainder of line2
    with tpath.open("a", encoding="utf-8") as fh:
        fh.write(rest)

    r2 = read_incremental_transcript(
        tpath, r1.checkpoint, full_transcript_path=fpath, fetch_truncated_preview=True
    )
    assert len(r2.new_steps) == 1
    assert r2.new_steps[0].step_index == 1
    assert r2.new_steps[0].content_preview == "Full response text from transcript_full"
    assert r2.checklist is not None
    assert r2.checklist.total == 3
    assert r2.checklist.done == 1
    assert r2.checklist.in_progress == 1
    assert r2.checklist.pending == 1
    assert r2.checklist.is_all_finished is False

    # Now truncate file (size < saved byte_offset)
    line_after_trunc = json.dumps(
        {
            "step_index": 0,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "content": "Rotated",
        }
    )
    tpath.write_text(line_after_trunc + "\n", encoding="utf-8")
    r3 = read_incremental_transcript(tpath, r2.checkpoint)
    assert r3.restarted_read is True
    assert len(r3.new_steps) == 1
    assert r3.new_steps[0].content_preview == "Rotated"


def test_presence_lock_and_compat_schema_checks(tmp_companion_config: CompanionConfig) -> None:
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    lock_file = app_dir / "presence" / "cid-lock.lock"
    assert check_presence_lock(lock_file) == "missing"

    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_bytes(b"")
    assert check_presence_lock(lock_file) == "unlocked"

    with mock.patch.object(Path, "open", side_effect=PermissionError("locked")):
        assert check_presence_lock(lock_file) == "locked"

    # Daemon metadata explicitly strips csrfToken
    daemon_dir = app_dir / "daemon"
    daemon_dir.mkdir(parents=True, exist_ok=True)
    (daemon_dir / "hub_1234.json").write_text(
        json.dumps({"pid": 111, "lsVersion": "2.36.0", "csrfToken": "SECRET_DO_NOT_READ"}),
        encoding="utf-8",
    )
    vers = read_safe_daemon_ls_versions(app_dir)
    assert vers == ["2.36.0"]

    # Schema incompatibility detection
    create_summaries_db(app_dir / "conversation_summaries.db", include_all_columns=False)
    report = check_compatibility(tmp_companion_config)
    assert report.overall_status == "incompatible"
    assert report.unsupported_reasons

    # Platform inference
    assert infer_agent_platform("antigravity-cli") == AgentPlatform.ANTIGRAVITY_CLI
    assert infer_agent_platform("antigravity", env_meta={"ANTIGRAVITY_VSCODE_HOST": "1"}) == AgentPlatform.ANTIGRAVITY_IDE
