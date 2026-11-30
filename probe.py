#!/usr/bin/env python3
"""Antigravity Notifier — Phase 0 Read-Only Probe & Non-Interfering Hook Logger.

Standard-library-only technical discovery probe for Windows Antigravity environments.
Supports three modes:
  1. hook     - Non-interfering lifecycle hook handler that captures sanitized JSON payloads
                from stdin to a local JSONL file and returns neutral JSON on stdout.
  2. snapshot - One-shot read-only inspection of installed surfaces, processes,
                storage schemas, presence locks, hooks, and Windows UI/notification state.
  3. watch    - Read-only polling monitor tracking live conversation state transitions,
                transcript steps, artifact updates, lock states, and process liveness.

Security invariants:
  - Never extracts, logs, or transmits CSRF tokens, auth tokens, cookies, or API keys.
  - Never opens SQLite databases in read-write mode (strictly uses ?mode=ro URI).
  - Never modifies global Antigravity settings, binaries, or conversation databases.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any
import urllib.parse


DEFAULT_LOG_DIR = Path(r"d:\remote_anti\logs")
SECRET_KEY_RE = re.compile(
    r"(token|csrf|secret|password|passwd|api_?key|authorization|cookie|credential|bearer|private_?key|session_?id)",
    re.IGNORECASE,
)
SECRET_VALUE_RE = re.compile(
    r"(--(?:csrf_token|api_key|token)\s*=?\s*[^\s\"']+)|(Bearer\s+[A-Za-z0-9._\-]+)",
    re.IGNORECASE,
)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def local_now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat()


def redact_string(value: str, max_len: int = 1000) -> Any:
    cleaned = SECRET_VALUE_RE.sub(
        lambda m: (m.group(1).split("=")[0] + "=<REDACTED>") if m.group(1) else "Bearer <REDACTED>",
        value,
    )
    if max_len > 0 and len(cleaned) > max_len:
        return {
            "_truncated": True,
            "originalLength": len(cleaned),
            "preview": cleaned[:max_len],
        }
    return cleaned


def sanitize_value(obj: Any, key_hint: str = "", max_text_len: int = 1000) -> Any:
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
    safe_keys = [
        "ANTIGRAVITY_AGENT",
        "ANTIGRAVITY_APP_DATA_DIR",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_LS_VERSION",
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_TRAJECTORY_ID",
        "ANTIGRAVITY_VSCODE_HOST",
        "AGY_ENABLE_HUB",
        "PLUGIN_ROOT",
        "PLUGIN_DATA",
    ]
    meta: dict[str, Any] = {k: os.environ.get(k) for k in safe_keys if k in os.environ}
    meta["has_ANTIGRAVITY_LS_ADDRESS"] = bool(os.environ.get("ANTIGRAVITY_LS_ADDRESS"))
    meta["has_ANTIGRAVITY_CSRF_TOKEN"] = bool(os.environ.get("ANTIGRAVITY_CSRF_TOKEN"))
    return meta


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


def run_hook_mode(args: argparse.Namespace) -> int:
    raw_stdin = sys.stdin.read()
    parsed: Any = None
    parse_error: str | None = None
    if raw_stdin.strip():
        try:
            parsed = json.loads(raw_stdin)
        except json.JSONDecodeError as exc:
            parse_error = f"JSONDecodeError: {exc}"
            parsed = {"_rawPreview": redact_string(raw_stdin, max_len=args.max_text_len)}
    else:
        parsed = {}

    sanitized = sanitize_value(parsed, max_text_len=args.max_text_len)
    hook_event = (
        parsed.get("hookEventName")
        if isinstance(parsed, dict) and parsed.get("hookEventName")
        else args.event
    )

    if hook_event == "PreToolUse" and args.pretool_stdout == "ask":
        stdout_obj: dict[str, Any] | None = {"decision": "ask"}
    elif hook_event == "PreToolUse" and args.pretool_stdout == "blank":
        stdout_obj = None
    else:
        stdout_obj = {}

    record = {
        "ts_utc": utc_now_iso(),
        "ts_local": local_now_iso(),
        "epoch_ms": int(time.time() * 1000),
        "hook_event": hook_event,
        "cli_event_arg": args.event,
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "process_cwd": os.getcwd(),
        "raw_stdin_bytes": len(raw_stdin.encode("utf-8", errors="replace")),
        "parse_error": parse_error,
        "stdin_keys": sorted(parsed.keys()) if isinstance(parsed, dict) else None,
        "payload": sanitized,
        "env_meta": collect_safe_env_meta(),
        "stdout_response": stdout_obj if stdout_obj is not None else "<empty>",
    }

    log_path = Path(args.log_file)
    append_jsonl(log_path, record)

    if stdout_obj is not None:
        sys.stdout.write(json.dumps(stdout_obj))
        sys.stdout.flush()
    return 0


def get_gemini_app_dir(app_data_dir_name: str = "antigravity") -> Path:
    return Path.home() / ".gemini" / app_data_dir_name


def check_presence_lock(lock_path: Path) -> str:
    if not lock_path.exists():
        return "missing"
    try:
        with lock_path.open("rb") as fh:
            fh.read(1)
        return "unlocked"
    except PermissionError:
        return "locked"
    except OSError as exc:
        return f"error:{type(exc).__name__}"


def open_sqlite_ro(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.exists():
        return None
    uri = f"file:{urllib.parse.quote(str(db_path.resolve()), safe=':/\\')}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=1.0)


def workspace_uri_variants(path_str: str) -> list[str]:
    resolved = Path(path_str).resolve()
    uri = resolved.as_uri()
    variants = [uri]
    m = re.match(r"^file:///([A-Za-z]):/(.*)$", uri)
    if m:
        drive_lower = m.group(1).lower()
        drive_upper = m.group(1).upper()
        rest = m.group(2)
        variants.extend(
            [
                f"file:///{drive_lower}%3A/{rest}",
                f"file:///{drive_upper}%3A/{rest}",
                f"file:///{drive_lower}:/{rest}",
            ]
        )
    return list(dict.fromkeys(variants))


def get_windows_desktop_info() -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False}
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32

    def uoi_name(handle: int) -> str:
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD()
        if u32.GetUserObjectInformationW(handle, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return buf.value
        return f"err={ctypes.GetLastError()}"

    hwinsta = u32.GetProcessWindowStation()
    hdesk = u32.GetThreadDesktop(k32.GetCurrentThreadId())

    windows: list[dict[str, Any]] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def enum_cb(hwnd: int, _lparam: int) -> bool:
        if u32.IsWindowVisible(hwnd):
            length = u32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                u32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value
                if "antigravity" in title.lower():
                    pid = wintypes.DWORD()
                    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    windows.append(
                        {
                            "hwnd": hwnd,
                            "pid": pid.value,
                            "minimized": bool(u32.IsIconic(hwnd)),
                            "foreground": hwnd == u32.GetForegroundWindow(),
                            "title": title,
                        }
                    )
        return True

    u32.EnumWindows(EnumWindowsProc(enum_cb), 0)

    fg_title = ""
    fg_hwnd = u32.GetForegroundWindow()
    if fg_hwnd:
        fg_len = u32.GetWindowTextLengthW(fg_hwnd)
        if fg_len > 0:
            fg_buf = ctypes.create_unicode_buffer(fg_len + 1)
            u32.GetWindowTextW(fg_hwnd, fg_buf, fg_len + 1)
            if "antigravity" in fg_buf.value.lower():
                fg_title = fg_buf.value

    return {
        "supported": True,
        "window_station": uoi_name(hwinsta),
        "thread_desktop": uoi_name(hdesk),
        "antigravity_windows": windows,
        "antigravity_foreground_title": fg_title or None,
    }


def list_antigravity_processes() -> list[dict[str, Any]]:
    ps_cmd = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -match 'antigravity|agy|language_server' } | "
        "Select-Object ProcessId,ParentProcessId,Name,ExecutablePath,CommandLine | "
        "ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        data = json.loads(proc.stdout)
        if isinstance(data, dict):
            data = [data]
        results = []
        for item in data:
            cmd = item.get("CommandLine") or ""
            # Never capture powershell probe command itself or secrets
            if "Get-CimInstance Win32_Process" in cmd:
                continue
            results.append(
                {
                    "pid": item.get("ProcessId"),
                    "ppid": item.get("ParentProcessId"),
                    "name": item.get("Name"),
                    "exe": item.get("ExecutablePath"),
                    "cmd": redact_string(cmd, max_len=400),
                }
            )
        return results
    except Exception as exc:
        return [{"error": str(exc)}]


def read_daemon_metadata(app_dir: Path) -> list[dict[str, Any]]:
    daemon_dir = app_dir / "daemon"
    if not daemon_dir.exists():
        return []
    entries = []
    for p in sorted(daemon_dir.glob("hub_*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:10]:
        try:
            obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            # Explicitly drop csrfToken without reading/storing its value
            entries.append(
                {
                    "file": p.name,
                    "pid": obj.get("pid"),
                    "httpPort": obj.get("httpPort"),
                    "httpsPort": obj.get("httpsPort"),
                    "lsVersion": obj.get("lsVersion"),
                    "hasCsrfTokenField": "csrfToken" in obj,
                    "mtime": dt.datetime.fromtimestamp(p.stat().st_mtime).isoformat(),
                }
            )
        except Exception as exc:
            entries.append({"file": p.name, "error": str(exc)})
    return entries


def query_summaries(
    app_dir: Path,
    workspace_filter: str | None = None,
    cid_filter: str | None = None,
) -> dict[str, Any]:
    db_path = app_dir / "conversation_summaries.db"
    conn = open_sqlite_ro(db_path)
    if conn is None:
        return {"exists": False}
    try:
        agg = conn.execute(
            "SELECT status, not_fully_idle, killed, COUNT(*) "
            "FROM conversation_summaries GROUP BY status, not_fully_idle, killed"
        ).fetchall()
        rows_out = []
        ws_variants = workspace_uri_variants(workspace_filter) if workspace_filter else []
        sql = (
            "SELECT conversation_id, title, step_count, last_modified_time, "
            "workspace_uris, status, project_id, parent_conversation_id, "
            "nesting_depth, not_fully_idle, killed, last_user_input_time, app_data_dir "
            "FROM conversation_summaries "
        )
        params: list[Any] = []
        clauses = []
        if cid_filter:
            clauses.append("conversation_id = ?")
            params.append(cid_filter)
        if ws_variants:
            ws_clauses = []
            for v in ws_variants:
                ws_clauses.append("LOWER(workspace_uris) LIKE ?")
                params.append(f"%{v.lower()}%")
            clauses.append("(" + " OR ".join(ws_clauses) + ")")
        if clauses:
            sql += "WHERE " + " AND ".join(clauses) + " "
        else:
            # Without a filter, avoid exposing unrelated project rows: only return running rows' IDs/status
            sql += "WHERE status != 'CASCADE_RUN_STATUS_IDLE' OR not_fully_idle = 1 "
        sql += (
            "ORDER BY (CASE WHEN status != 'CASCADE_RUN_STATUS_IDLE' OR not_fully_idle = 1 "
            "THEN 0 ELSE 1 END) ASC, last_modified_time DESC LIMIT 25"
        )

        for r in conn.execute(sql, params).fetchall():
            cid = r[0]
            lock_state = check_presence_lock(app_dir / "presence" / f"{cid}.lock")
            rows_out.append(
                {
                    "conversation_id": cid,
                    "title": r[1],
                    "step_count": r[2],
                    "last_modified_time": r[3],
                    "workspace_uris": r[4],
                    "status": r[5],
                    "project_id": r[6],
                    "parent_conversation_id": r[7],
                    "nesting_depth": r[8],
                    "not_fully_idle": bool(r[9]),
                    "killed": bool(r[10]),
                    "last_user_input_time": r[11],
                    "app_data_dir": r[12],
                    "presence_lock": lock_state,
                }
            )
        return {
            "exists": True,
            "aggregate_counts": [
                {
                    "status": s,
                    "not_fully_idle": bool(nfi),
                    "killed": bool(k),
                    "count": c,
                }
                for s, nfi, k, c in agg
            ],
            "matched_conversations": rows_out,
        }
    finally:
        conn.close()


def read_conversation_db_tail(app_dir: Path, cid: str) -> dict[str, Any]:
    db_path = app_dir / "conversations" / f"{cid}.db"
    conn = open_sqlite_ro(db_path)
    if conn is None:
        return {"exists": False}
    try:
        total_steps = conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
        last_rows = conn.execute(
            "SELECT idx, step_type, status, has_subtrajectory, "
            "error_details IS NOT NULL, permissions IS NOT NULL "
            "FROM steps ORDER BY idx DESC LIMIT 5"
        ).fetchall()
        active_rows = conn.execute(
            "SELECT idx, step_type, status, permissions IS NOT NULL, "
            "task_details IS NOT NULL, render_info IS NOT NULL "
            "FROM steps WHERE status NOT IN (3, 6, 7) ORDER BY idx ASC"
        ).fetchall()
        return {
            "exists": True,
            "total_steps": total_steps,
            "active_non_done_steps": [
                {
                    "idx": r[0],
                    "step_type": r[1],
                    "status": r[2],
                    "has_permissions_blob": bool(r[3]),
                    "has_task_details": bool(r[4]),
                    "has_render_info": bool(r[5]),
                }
                for r in active_rows
            ],
            "tail_steps": [
                {
                    "idx": r[0],
                    "step_type": r[1],
                    "status": r[2],
                    "has_subtrajectory": bool(r[3]),
                    "has_error_details": bool(r[4]),
                    "has_permissions_blob": bool(r[5]),
                }
                for r in reversed(last_rows)
            ],
        }
    finally:
        conn.close()


def read_transcript_tail(app_dir: Path, cid: str, tail_n: int = 8) -> dict[str, Any]:
    tpath = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not tpath.exists():
        return {"exists": False}
    lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
    tail_objs = []
    latest_update_steps = None
    for idx, raw in enumerate(lines):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            for tc in obj.get("tool_calls") or []:
                if tc.get("name") == "update_steps":
                    latest_update_steps = tc.get("args")
            if idx >= max(0, len(lines) - tail_n):
                tail_objs.append(
                    {
                        "step_index": obj.get("step_index"),
                        "type": obj.get("type"),
                        "source": obj.get("source"),
                        "status": obj.get("status"),
                        "created_at": obj.get("created_at"),
                        "model": obj.get("model"),
                        "tool_names": [
                            tc.get("name") for tc in (obj.get("tool_calls") or [])
                        ],
                        "has_content": bool(obj.get("content") or obj.get("text")),
                        "has_thinking": bool(obj.get("thinking")),
                    }
                )
    brain_dir = app_dir / "brain" / cid
    artifacts = []
    if brain_dir.exists():
        for p in brain_dir.iterdir():
            if p.is_file() and p.suffix in (".md", ".json"):
                artifacts.append(
                    {
                        "name": p.name,
                        "size": p.stat().st_size,
                        "mtime": dt.datetime.fromtimestamp(p.stat().st_mtime).isoformat(),
                    }
                )
    return {
        "exists": True,
        "line_count": len(lines),
        "tail_steps": tail_objs,
        "latest_update_steps_raw": latest_update_steps,
        "artifacts": artifacts,
    }


def query_wpn_antigravity_settings() -> dict[str, Any]:
    wpn = Path.home() / "AppData" / "Local" / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"
    conn = open_sqlite_ro(wpn)
    if conn is None:
        return {"exists": False}
    try:
        handlers = conn.execute(
            "SELECT RecordId, PrimaryId, HandlerType FROM NotificationHandler "
            "WHERE PrimaryId LIKE '%Antigravity%' OR PrimaryId LIKE '%antigravity%'"
        ).fetchall()
        out = []
        for hid, pid, htype in handlers:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM Notification WHERE HandlerId = ?", (hid,)
            ).fetchone()[0]
            settings = dict(
                conn.execute(
                    "SELECT SettingKey, Value FROM HandlerSettings WHERE HandlerId = ?",
                    (hid,),
                ).fetchall()
            )
            out.append(
                {
                    "handler_id": hid,
                    "primary_id": pid,
                    "handler_type": htype,
                    "active_notification_count": cnt,
                    "toast_enabled": settings.get("s:toast"),
                    "banner_enabled": settings.get("s:banner"),
                    "listener_enabled": settings.get("s:listenerEnabled"),
                }
            )
        return {"exists": True, "antigravity_handlers": out}
    except Exception as exc:
        return {"exists": True, "error": str(exc)}
    finally:
        conn.close()


def infer_live_state(
    summary: dict[str, Any] | None,
    conv_db: dict[str, Any] | None,
    transcript: dict[str, Any] | None,
    procs: list[dict[str, Any]],
) -> tuple[str, str]:
    has_backend = any(
        p.get("name") in ("agy.exe", "language_server.exe", "Antigravity.exe", "Antigravity IDE.exe")
        for p in procs
        if "error" not in p
    )
    if not summary:
        return ("OFFLINE" if not has_backend else "UNKNOWN", "no matching conversation summary found")

    if summary.get("killed"):
        return ("CANCELLED", "conversation_summaries.killed=True")

    run_status = summary.get("status", "")
    not_fully_idle = bool(summary.get("not_fully_idle"))
    lock_state = summary.get("presence_lock", "missing")
    active_steps = (conv_db or {}).get("active_non_done_steps") or []
    tail_t = (transcript or {}).get("tail_steps") or []
    last_t = tail_t[-1] if tail_t else {}
    tail_db = (conv_db or {}).get("tail_steps") or []

    # Check if any active step carries a pending permission/approval payload
    if any(s.get("has_permissions_blob") for s in active_steps):
        return ("WAITING_FOR_APPROVAL", "active step has permissions blob in conversations/<cid>.db")

    # Check if last transcript step is ask_question awaiting user answer (PLANNER_RESPONSE with ask_question and no subsequent GENERIC result yet)
    if (
        run_status == "CASCADE_RUN_STATUS_RUNNING"
        and "ask_question" in (last_t.get("tool_names") or [])
    ):
        return ("WAITING_FOR_USER_INPUT", "status=RUNNING and latest transcript step ends on ask_question")

    if run_status == "CASCADE_RUN_STATUS_RUNNING":
        if last_t.get("type") == "PLANNER_RESPONSE" and last_t.get("status") == "RUNNING":
            return ("GENERATING_RESPONSE", "status=RUNNING and latest transcript PLANNER_RESPONSE is RUNNING")
        if last_t.get("tool_names") and active_steps:
            return ("EXECUTING_TOOL", f"status=RUNNING with active step(s) {[s['idx'] for s in active_steps]}")
        return ("RUNNING", "conversation_summaries.status=CASCADE_RUN_STATUS_RUNNING")

    if run_status == "CASCADE_RUN_STATUS_IDLE":
        if not_fully_idle:
            return ("BACKGROUND_TASK_RUNNING", "status=IDLE while not_fully_idle=True")
        if lock_state == "missing" and not has_backend:
            return ("OFFLINE", "backend processes absent and presence lock missing")
        if tail_db and tail_db[-1].get("status") == 6:
            return ("CANCELLED", "latest step in conversations/<cid>.db has status=6 (CANCELLED)")
        if tail_db and tail_db[-1].get("has_error_details"):
            return ("ERROR", "latest step in conversations/<cid>.db has error_details")
        if last_t.get("type") == "PLANNER_RESPONSE" and last_t.get("has_content"):
            return ("RESPONSE_COMPLETED", "status=IDLE, not_fully_idle=False, last step has response content")
        return ("IDLE", "status=CASCADE_RUN_STATUS_IDLE and not_fully_idle=False")

    return ("UNKNOWN", f"unrecognized status={run_status!r}")


def run_snapshot_mode(args: argparse.Namespace) -> int:
    app_dir = get_gemini_app_dir(args.app_data_dir)
    procs = list_antigravity_processes()
    summaries = query_summaries(app_dir, workspace_filter=args.workspace, cid_filter=args.cid)
    conv_db = read_conversation_db_tail(app_dir, args.cid) if args.cid else None
    transcript = read_transcript_tail(app_dir, args.cid) if args.cid else None

    hook_files = {
        "global_hooks_json": str(Path.home() / ".gemini" / "config" / "hooks.json"),
        "global_hooks_exists": (Path.home() / ".gemini" / "config" / "hooks.json").exists(),
    }
    if args.workspace:
        ws_hook = Path(args.workspace) / ".agents" / "hooks.json"
        hook_files["workspace_hooks_json"] = str(ws_hook)
        hook_files["workspace_hooks_exists"] = ws_hook.exists()

    snap = {
        "ts_utc": utc_now_iso(),
        "app_data_dir": str(app_dir),
        "hook_files": hook_files,
        "processes": procs,
        "daemon_metadata_sanitized": read_daemon_metadata(app_dir),
        "windows_ui": get_windows_desktop_info(),
        "wpn_antigravity": query_wpn_antigravity_settings(),
        "summaries": summaries,
        "conversation_db": conv_db,
        "transcript": transcript,
    }
    print(json.dumps(snap, indent=2, ensure_ascii=False))
    return 0


def run_watch_mode(args: argparse.Namespace) -> int:
    app_dir = get_gemini_app_dir(args.app_data_dir)
    out_path = Path(args.log_file)
    start = time.monotonic()
    last_sigs: dict[str, tuple[Any, ...]] = {}

    print(
        f"[watch] Watching app_data_dir={app_dir} cid={args.cid or '*'} "
        f"workspace={args.workspace or '*'} interval={args.interval}s (read-only)",
        flush=True,
    )
    try:
        while True:
            procs = list_antigravity_processes()
            summaries = query_summaries(app_dir, workspace_filter=args.workspace, cid_filter=args.cid)
            matched = summaries.get("matched_conversations") or []
            targets: list[tuple[str | None, dict[str, Any] | None]] = (
                [(m["conversation_id"], m) for m in matched[:20]] if matched else [(args.cid, None)]
            )

            for target_cid, target_summary in targets:
                conv_db = read_conversation_db_tail(app_dir, target_cid) if target_cid else None
                transcript = read_transcript_tail(app_dir, target_cid, tail_n=5) if target_cid else None
                state, reason = infer_live_state(target_summary, conv_db, transcript, procs)
                ui_info = get_windows_desktop_info() if args.track_ui else None
                wpn_info = query_wpn_antigravity_settings() if args.track_ui else None

                ui_sig = None
                if ui_info:
                    ui_sig = tuple(
                        (w["hwnd"], w["minimized"], w["foreground"], w["title"])
                        for w in ui_info.get("antigravity_windows", [])
                    )
                wpn_sig = None
                if wpn_info:
                    wpn_sig = tuple(
                        (h["primary_id"], h["active_notification_count"])
                        for h in wpn_info.get("antigravity_handlers", [])
                    )

                sig = (
                    state,
                    reason,
                    target_cid,
                    target_summary.get("step_count") if target_summary else None,
                    target_summary.get("status") if target_summary else None,
                    target_summary.get("not_fully_idle") if target_summary else None,
                    target_summary.get("presence_lock") if target_summary else None,
                    (conv_db or {}).get("total_steps"),
                    tuple(
                        (s["idx"], s["step_type"], s["status"], s["has_permissions_blob"])
                        for s in ((conv_db or {}).get("active_non_done_steps") or [])
                    ),
                    (transcript or {}).get("line_count"),
                    ui_sig,
                    wpn_sig,
                )
                key = target_cid or "<none>"
                if sig != last_sigs.get(key):
                    last_sigs[key] = sig
                    event = {
                        "ts_utc": utc_now_iso(),
                        "ts_local": local_now_iso(),
                        "cid": target_cid,
                        "inferred_state": state,
                        "state_reason": reason,
                        "summary": target_summary,
                        "conv_db_tail": conv_db,
                        "transcript_line_count": (transcript or {}).get("line_count"),
                        "transcript_tail": (transcript or {}).get("tail_steps"),
                        "artifacts": (transcript or {}).get("artifacts"),
                        "windows_ui": ui_info,
                        "wpn_antigravity": wpn_info,
                    }
                    append_jsonl(out_path, event)
                    ui_str = ""
                    if ui_info and ui_info.get("antigravity_windows"):
                        w0 = ui_info["antigravity_windows"][0]
                        ui_str = f" win_min={w0['minimized']} fg={w0['foreground']}"
                    active_desc = [
                        (s["idx"], s["step_type"], s["status"], s["has_permissions_blob"])
                        for s in ((conv_db or {}).get("active_non_done_steps") or [])
                    ]
                    print(
                        f"[{event['ts_local']}] cid={target_cid} state={state} "
                        f"reason={reason} steps={(conv_db or {}).get('total_steps')} "
                        f"active={active_desc} transcript_lines={(transcript or {}).get('line_count')}{ui_str}",
                        flush=True,
                    )

            if args.duration > 0 and (time.monotonic() - start) >= args.duration:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n[watch] Stopped by user.", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Antigravity Notifier Phase 0 Read-Only Probe & Non-Interfering Hook Logger"
    )
    sub = parser.add_subparsers(dest="mode", required=True)

    p_hook = sub.add_parser("hook", help="Non-interfering hook handler (reads stdin JSON, logs sanitized JSONL)")
    p_hook.add_argument("--event", default="Unknown", help="Fallback event name if hookEventName absent")
    p_hook.add_argument(
        "--log-file",
        default=str(DEFAULT_LOG_DIR / "hook_events.jsonl"),
        help="Destination JSONL file for captured hook events",
    )
    p_hook.add_argument("--max-text-len", type=int, default=1000, help="Max text length before truncation")
    p_hook.add_argument(
        "--pretool-stdout",
        choices=["empty", "ask", "blank"],
        default="blank",
        help="Experimental stdout behavior for PreToolUse (default: blank non-interfering pass-through)",
    )

    p_snap = sub.add_parser("snapshot", help="One-shot read-only environment & state snapshot")
    p_snap.add_argument("--app-data-dir", default="antigravity", help="Directory under ~/.gemini (default: antigravity)")
    p_snap.add_argument("--workspace", default=None, help="Optional workspace path filter")
    p_snap.add_argument("--cid", default=None, help="Optional conversation UUID")

    p_watch = sub.add_parser("watch", help="Read-only polling monitor")
    p_watch.add_argument("--app-data-dir", default="antigravity", help="Directory under ~/.gemini (default: antigravity)")
    p_watch.add_argument("--workspace", default=None, help="Workspace path to watch")
    p_watch.add_argument("--cid", default=None, help="Conversation UUID to watch")
    p_watch.add_argument("--interval", type=float, default=0.5, help="Polling interval in seconds")
    p_watch.add_argument("--duration", type=float, default=30.0, help="Duration in seconds (0 = until Ctrl+C)")
    p_watch.add_argument(
        "--track-ui",
        action="store_true",
        help="Also poll Windows UI window state (minimized/foreground) and Antigravity WPN toast counts",
    )
    p_watch.add_argument(
        "--log-file",
        default=str(DEFAULT_LOG_DIR / "monitor_events.jsonl"),
        help="Destination JSONL file for monitor state transitions",
    )

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.mode == "hook":
        return run_hook_mode(args)
    if args.mode == "snapshot":
        return run_snapshot_mode(args)
    if args.mode == "watch":
        return run_watch_mode(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
