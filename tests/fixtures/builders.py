"""Sanitized fixture builders for Antigravity SQLite DBs, transcripts, locks, and hooks.

Zero personal paths or real secrets are used anywhere in fixtures.
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Any


def create_summaries_db(
    db_path: Path,
    rows: list[dict[str, Any]] | None = None,
    *,
    include_all_columns: bool = True,
) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        if include_all_columns:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT,
                    preview TEXT,
                    step_count INTEGER,
                    last_modified_time TEXT,
                    workspace_uris TEXT,
                    status TEXT,
                    source TEXT,
                    project_id TEXT,
                    agent_name TEXT,
                    parent_conversation_id TEXT,
                    nesting_depth INTEGER,
                    battle_id TEXT,
                    winning_conversation_id TEXT,
                    not_fully_idle INTEGER,
                    killed INTEGER,
                    last_user_input_time TEXT,
                    last_user_input_step_index INTEGER,
                    app_data_dir TEXT,
                    group_id TEXT
                )
                """
            )
        else:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    status TEXT
                )
                """
            )
        for r in rows or []:
            if include_all_columns:
                ws = r.get("workspace_uris", ["file:///c:/work/sample_repo"])
                ws_json = json.dumps(ws) if isinstance(ws, list) else str(ws)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO conversation_summaries (
                        conversation_id, title, preview, step_count, last_modified_time,
                        workspace_uris, status, source, project_id, agent_name,
                        parent_conversation_id, nesting_depth, not_fully_idle, killed,
                        last_user_input_time, last_user_input_step_index, app_data_dir
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["conversation_id"],
                        r.get("title", ""),
                        r.get("preview", ""),
                        int(r.get("step_count", 0)),
                        r.get("last_modified_time", "2026-12-01T10:00:00Z"),
                        ws_json,
                        r.get("status", "CASCADE_RUN_STATUS_IDLE"),
                        r.get("source"),
                        r.get("project_id", "proj-demo"),
                        r.get("agent_name"),
                        r.get("parent_conversation_id"),
                        int(r.get("nesting_depth", 0)),
                        1 if r.get("not_fully_idle") else 0,
                        1 if r.get("killed") else 0,
                        r.get("last_user_input_time"),
                        r.get("last_user_input_step_index"),
                        r.get("app_data_dir", "antigravity"),
                    ),
                )
        conn.commit()
    finally:
        conn.close()
    return db_path


def create_conversation_db(
    db_path: Path,
    steps: list[dict[str, Any]] | None = None,
    *,
    include_all_columns: bool = True,
) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        if include_all_columns:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS steps (
                    idx INTEGER PRIMARY KEY,
                    step_type INTEGER NOT NULL,
                    status INTEGER NOT NULL,
                    has_subtrajectory INTEGER DEFAULT 0,
                    metadata BLOB,
                    error_details BLOB,
                    permissions BLOB,
                    task_details BLOB,
                    render_info BLOB
                )
                """
            )
        else:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS steps (
                    idx INTEGER PRIMARY KEY
                )
                """
            )
        for s in steps or []:
            if include_all_columns:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO steps (
                        idx, step_type, status, has_subtrajectory,
                        error_details, permissions, task_details, render_info
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(s["idx"]),
                        int(s["step_type"]),
                        int(s["status"]),
                        1 if s.get("has_subtrajectory") else 0,
                        b"err" if s.get("has_error_details") else None,
                        b"perm" if s.get("has_permissions_blob") else None,
                        b"task" if s.get("has_task_details") else None,
                        b"render" if s.get("has_render_info") else None,
                    ),
                )
        conn.commit()
    finally:
        conn.close()
    return db_path


def write_transcript_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, separators=(",", ":")) for r in records]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def make_hook_payload(
    event_name: str,
    cid: str,
    *,
    workspace_path: str = r"C:\work\sample_repo",
    model_name: str = "gemini-3.8-flash-low",
    last_user_input: str = "Complete the sample task.",
    initial_num_steps: int = 1,
    invocation_num: int = 0,
    execution_num: int = 0,
    step_idx: int = 2,
    tool_name: str = "read_file",
    tool_args: dict[str, Any] | None = None,
    error: str = "",
    fully_idle: bool = True,
    termination_reason: str = "NO_TOOL_CALL",
    app_data_dir: str = "antigravity",
    vscode_host: bool = False,
) -> dict[str, Any]:
    base_brain = f"C:\\Users\\demo\\.gemini\\{app_data_dir}\\brain\\{cid}"
    payload: dict[str, Any] = {
        "artifactDirectoryPath": base_brain,
        "conversationId": cid,
        "cwd": workspace_path,
        "hookEventName": event_name,
        "lastUserInput": last_user_input,
        "modelName": model_name,
        "transcriptPath": f"{base_brain}\\.system_generated\\logs\\transcript_full.jsonl",
        "workspacePaths": [workspace_path],
    }
    if event_name in ("PreInvocation", "PostInvocation"):
        payload["initialNumSteps"] = initial_num_steps
        payload["invocationNum"] = invocation_num
    elif event_name in ("PreToolUse", "PostToolUse"):
        payload["stepIdx"] = step_idx
        payload["toolCall"] = {
            "id": f"call_{step_idx}",
            "name": tool_name,
            "args": tool_args or {"Path": f"{workspace_path}\\app.py"},
        }
        if event_name == "PostToolUse":
            payload["error"] = error
    elif event_name == "Stop":
        payload["continuationActive"] = False
        payload["error"] = error
        payload["executionNum"] = execution_num
        payload["fullyIdle"] = fully_idle
        payload["terminationReason"] = termination_reason

    env_meta: dict[str, Any] = {
        "ANTIGRAVITY_CONVERSATION_ID": cid,
        "ANTIGRAVITY_APP_DATA_DIR": app_data_dir,
        "has_ANTIGRAVITY_LS_ADDRESS": False,
        "has_ANTIGRAVITY_CSRF_TOKEN": False,
    }
    if vscode_host:
        env_meta["ANTIGRAVITY_VSCODE_HOST"] = "1"
        env_meta["AGY_ENABLE_HUB"] = "1"

    return {
        "schema_version": 1,
        "ts_utc": "2026-12-01T10:00:00Z",
        "epoch_ms": 1796119200000,
        "hook_event": event_name,
        "cli_event_arg": event_name,
        "conversation_id": cid,
        "pid": 1234,
        "raw_stdin_bytes": 512,
        "parse_error": None,
        "payload": payload,
        "env_meta": env_meta,
    }
