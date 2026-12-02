"""Fast, stdlib-only, non-interfering Antigravity hook handler.

Design invariants:
- Imports strictly stdlib modules (no pydantic, psutil, sqlite3, watchdog, fastapi).
- PreToolUse writes 0 bytes to stdout and exits 0 (never '{}' or '{"decision":"allow"}').
- All other hooks write '{}' to stdout and exit 0.
- No network calls or SQLite queries in hook execution path; only atomic spool
  file write (.tmp -> .json) + best-effort non-blocking localhost UDP wakeup.
- Secret keys/values are redacted and long text previews are truncated.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import socket
import sys
import time
from typing import Any
import uuid

from antigravity_companion.config import load_config

SECRET_KEY_RE = re.compile(
    r"(token|csrf|secret|password|passwd|api_?key|authorization|cookie|credential|bearer|private_?key|session_?id)",
    re.IGNORECASE,
)
SECRET_VALUE_RE = re.compile(
    r"(--(?:csrf_token|api_key|token)(?:\s*=\s*|\s+))([^\s\"']+|\"[^\"]*\"|'[^']*')|(Bearer\s+[A-Za-z0-9._\-]+)",
    re.IGNORECASE,
)

SAFE_ENV_KEYS = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_APP_DATA_DIR",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_LS_VERSION",
    "ANTIGRAVITY_PROJECT_ID",
    "ANTIGRAVITY_TRAJECTORY_ID",
    "ANTIGRAVITY_VSCODE_HOST",
    "AGY_ENABLE_HUB",
)


def redact_string(value: str, max_len: int = 300) -> Any:
    cleaned = SECRET_VALUE_RE.sub(
        lambda m: f"{m.group(1)}<REDACTED>" if m.group(1) else "Bearer <REDACTED>",
        value,
    )
    if max_len > 0 and len(cleaned) > max_len:
        return {
            "_truncated": True,
            "originalLength": len(cleaned),
            "preview": cleaned[:max_len],
        }
    return cleaned


def sanitize_value(obj: Any, key_hint: str = "", max_text_len: int = 300) -> Any:
    if key_hint and SECRET_KEY_RE.search(key_hint):
        if obj is None or obj == "":
            return obj
        return f"<REDACTED type={type(obj).__name__} len={len(str(obj))}>"
    if isinstance(obj, dict):
        return {
            str(k): sanitize_value(v, str(k), max_text_len=max_text_len)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [sanitize_value(item, "", max_text_len=max_text_len) for item in obj]
    if isinstance(obj, str):
        return redact_string(obj, max_len=max_text_len)
    return obj


def collect_safe_env_meta() -> dict[str, Any]:
    meta: dict[str, Any] = {k: os.environ.get(k) for k in SAFE_ENV_KEYS if k in os.environ}
    meta["has_ANTIGRAVITY_LS_ADDRESS"] = bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS"))
    meta["has_ANTIGRAVITY_CSRF_TOKEN"] = bool(os.environ.get("ANTIGRAVITY_CSRF_TOKEN"))
    return meta


def _trim_spool_fifo(spool_dir: Path, max_spool_files: int) -> None:
    if max_spool_files <= 0:
        return
    try:
        entries = [e for e in os.scandir(spool_dir) if e.is_file() and e.name.endswith(".json")]
    except OSError:
        return
    excess = len(entries) - max_spool_files + 1
    if excess <= 0:
        return
    entries.sort(key=lambda e: e.name)
    for old in entries[:excess]:
        try:
            os.unlink(old.path)
        except OSError:
            pass


def write_spool_record(
    spool_dir: Path,
    record: dict[str, Any],
    max_spool_files: int = 5000,
) -> Path | None:
    try:
        spool_dir.mkdir(parents=True, exist_ok=True)
        _trim_spool_fifo(spool_dir, max_spool_files)
        epoch_ms = record.get("epoch_ms") or int(time.time() * 1000)
        mono_sub = time.monotonic_ns() % 1_000_000_000
        pid = os.getpid()
        uid8 = uuid.uuid4().hex[:8]
        stem = f"{epoch_ms}_{mono_sub:09d}_{pid}_{uid8}"
        tmp_path = spool_dir / f"{stem}.json.tmp"
        final_path = spool_dir / f"{stem}.json"
        data = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        safe_data = data.encode("utf-8", errors="replace").decode("utf-8")
        with tmp_path.open("w", encoding="utf-8") as fh:
            fh.write(safe_data)
        os.replace(tmp_path, final_path)
        return final_path
    except (OSError, UnicodeError):
        return None


def send_udp_wakeup(wakeup_port: int, conversation_id: str | None = None, hook_event: str = "") -> None:
    if wakeup_port <= 0:
        return
    sock: socket.socket | None = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setblocking(False)
        payload = json.dumps(
            {"cid": conversation_id or "", "event": hook_event},
            separators=(",", ":"),
        ).encode("utf-8")
        sock.sendto(payload, ("127.0.0.1", wakeup_port))
    except OSError:
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def process_hook_input(
    raw_stdin: str,
    *,
    cli_event: str = "Unknown",
    spool_dir: Path,
    wakeup_port: int = 47831,
    max_preview_len: int = 300,
    max_spool_files: int = 5000,
) -> tuple[str, dict[str, Any]]:
    if raw_stdin:
        raw_stdin = raw_stdin.encode("utf-8", errors="replace").decode("utf-8")
    parsed: Any = None
    parse_error: str | None = None
    if raw_stdin.strip():
        try:
            parsed = json.loads(raw_stdin)
            if not isinstance(parsed, dict):
                parse_error = f"ExpectedJSONObject: got {type(parsed).__name__}"
                parsed = {"_rawPreview": redact_string(raw_stdin, max_len=max_preview_len)}
        except json.JSONDecodeError as exc:
            parse_error = f"JSONDecodeError: {exc}"
            parsed = {"_rawPreview": redact_string(raw_stdin, max_len=max_preview_len)}
    else:
        parsed = {}

    sanitized = sanitize_value(parsed, max_text_len=max_preview_len)
    hook_event = (
        str(parsed.get("hookEventName"))
        if isinstance(parsed, dict) and parsed.get("hookEventName")
        else cli_event
    )

    now_utc = dt.datetime.now(dt.timezone.utc)
    epoch_ms = int(now_utc.timestamp() * 1000)

    cid = ""
    if isinstance(parsed, dict):
        cid = str(parsed.get("conversationId") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "")
    else:
        cid = str(os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or "")

    record: dict[str, Any] = {
        "schema_version": 1,
        "ts_utc": now_utc.isoformat(),
        "epoch_ms": epoch_ms,
        "hook_event": hook_event,
        "cli_event_arg": cli_event,
        "conversation_id": cid,
        "pid": os.getpid(),
        "raw_stdin_bytes": len(raw_stdin.encode("utf-8", errors="replace")),
        "parse_error": parse_error,
        "payload": sanitized,
        "env_meta": collect_safe_env_meta(),
    }

    write_spool_record(spool_dir, record, max_spool_files=max_spool_files)
    send_udp_wakeup(wakeup_port, conversation_id=cid, hook_event=hook_event)

    # Non-interfering stdout contract:
    # PreToolUse MUST output 0 bytes (exit 0); all other events output '{}'
    if hook_event == "PreToolUse":
        stdout_text = ""
    else:
        stdout_text = "{}"
    return stdout_text, record


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Antigravity Companion non-interfering lifecycle hook entrypoint"
    )
    parser.add_argument("--event", default="Unknown", help="Fallback hook event name")
    parser.add_argument("--config", default=None, help="Optional explicit config.json path")
    parser.add_argument("--spool-dir", default=None, help="Override spool directory")
    parser.add_argument("--wakeup-port", type=int, default=None, help="Override localhost UDP wakeup port")
    parser.add_argument("--max-preview-len", type=int, default=None, help="Override preview truncation length")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config(args.config)

    spool_dir = Path(args.spool_dir) if args.spool_dir else cfg.spool_dir
    wakeup_port = args.wakeup_port if args.wakeup_port is not None else cfg.wakeup_port
    max_preview_len = args.max_preview_len if args.max_preview_len is not None else cfg.max_preview_len

    try:
        stdin_buf = getattr(sys.stdin, "buffer", None)
        if stdin_buf is not None:
            raw_stdin = stdin_buf.read().decode("utf-8", errors="replace")
        else:
            raw_stdin = sys.stdin.read()
        if raw_stdin:
            raw_stdin = raw_stdin.encode("utf-8", errors="replace").decode("utf-8")
    except (OSError, UnicodeError):
        raw_stdin = ""

    stdout_text, _ = process_hook_input(
        raw_stdin,
        cli_event=args.event,
        spool_dir=spool_dir,
        wakeup_port=wakeup_port,
        max_preview_len=max_preview_len,
        max_spool_files=cfg.max_spool_files,
    )

    if stdout_text:
        sys.stdout.write(stdout_text)
        sys.stdout.flush()
    return 0
