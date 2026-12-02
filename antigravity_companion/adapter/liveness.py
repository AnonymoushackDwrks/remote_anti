"""Presence lock & psutil-based backend process liveness checks.

Never spawns PowerShell subprocesses, never inspects process environ, and never
logs or extracts command lines containing CSRF tokens or secrets.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psutil

from antigravity_companion.models import AgentPlatform

TARGET_PROCESS_NAMES = frozenset(
    {
        "agy.exe",
        "language_server.exe",
        "antigravity.exe",
        "antigravity ide.exe",
        "agy",
        "language_server",
        "antigravity",
    }
)


def check_presence_lock(lock_path: Path) -> str:
    """Return 'missing' | 'locked' | 'unlocked' | 'error' for presence/<cid>.lock."""
    if not lock_path.exists():
        return "missing"
    try:
        with lock_path.open("rb") as fh:
            fh.read(1)
        return "unlocked"
    except PermissionError:
        return "locked"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "error"


def list_backend_processes() -> list[dict[str, Any]]:
    """Inspect active Antigravity backend processes via psutil without cmdline/environ."""
    found: list[dict[str, Any]] = []
    try:
        for proc in psutil.process_iter(["pid", "ppid", "name", "create_time"]):
            try:
                info = proc.info
                name = str(info.get("name") or "")
                if name.lower() in TARGET_PROCESS_NAMES:
                    found.append(
                        {
                            "pid": info.get("pid"),
                            "ppid": info.get("ppid"),
                            "name": name,
                            "create_time": info.get("create_time"),
                        }
                    )
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception:
        return found
    return found


def summarize_backend_liveness(procs: list[dict[str, Any]]) -> dict[str, bool]:
    names = {str(p.get("name") or "").lower() for p in procs}
    has_ide = "antigravity ide.exe" in names
    has_desktop = "antigravity.exe" in names
    has_agy = "agy.exe" in names or "agy" in names
    has_ls = "language_server.exe" in names or "language_server" in names
    has_any = has_ide or has_desktop or has_agy or has_ls
    return {
        "has_any_backend": has_any,
        "has_ide": has_ide,
        "has_desktop": has_desktop,
        "has_agy": has_agy,
        "has_language_server": has_ls,
    }


def infer_agent_platform(
    app_data_dir: str,
    *,
    source: str | None = None,
    procs: list[dict[str, Any]] | None = None,
    env_meta: dict[str, Any] | None = None,
) -> AgentPlatform:
    """Cleanly distinguish antigravity_ide vs antigravity_desktop vs antigravity_cli."""
    app_norm = (app_data_dir or "").strip().lower()
    src_norm = (source or "").strip().lower()

    if app_norm == "antigravity-cli" or "cli" in src_norm:
        return AgentPlatform.ANTIGRAVITY_CLI
    if app_norm == "antigravity-ide" or "ide" in src_norm or "vscode" in src_norm:
        return AgentPlatform.ANTIGRAVITY_IDE
    if "desktop" in src_norm or "electron" in src_norm:
        return AgentPlatform.ANTIGRAVITY_DESKTOP

    if env_meta and str(env_meta.get("ANTIGRAVITY_VSCODE_HOST") or "") == "1":
        return AgentPlatform.ANTIGRAVITY_IDE

    if procs is not None:
        summary = summarize_backend_liveness(procs)
        if summary["has_ide"] and not summary["has_desktop"]:
            return AgentPlatform.ANTIGRAVITY_IDE
        if summary["has_desktop"] and not summary["has_ide"]:
            return AgentPlatform.ANTIGRAVITY_DESKTOP
        if summary["has_language_server"] and not summary["has_ide"]:
            return AgentPlatform.ANTIGRAVITY_DESKTOP

    if app_norm == "antigravity":
        # Unified directory defaults to IDE if IDE host is indicated or unknown otherwise
        if procs:
            summary = summarize_backend_liveness(procs)
            if summary["has_ide"]:
                return AgentPlatform.ANTIGRAVITY_IDE
            if summary["has_desktop"]:
                return AgentPlatform.ANTIGRAVITY_DESKTOP
        return AgentPlatform.ANTIGRAVITY_IDE if "ide" in src_norm else AgentPlatform.UNKNOWN

    return AgentPlatform.UNKNOWN
