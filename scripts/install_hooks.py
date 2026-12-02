#!/usr/bin/env python3
"""Safely install Antigravity Companion global hooks into <gemini_dir>/config/hooks.json.

Preserves existing unrelated hook groups, creates a timestamped backup before
modifying an existing hooks.json, supports --dry-run, and requires --yes/--apply
or explicit interactive confirmation.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import difflib
import json
import os
from pathlib import Path
import sys
from typing import Any

COMPANION_GROUP_KEY = "antigravity-companion"
FLAT_EVENTS = ("SessionStart", "PreInvocation", "PostInvocation", "Stop")
MATCHER_EVENTS = ("PostToolUse",)
OPTIONAL_PRETOOL_EVENT = "PreToolUse"


def resolve_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def resolve_gemini_dir(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_val = os.environ.get("AGY_COMPANION_GEMINI_DIR")
    if env_val:
        return Path(env_val).expanduser().resolve()
    return (Path.home() / ".gemini").resolve()


def build_hook_command(python_exe: Path, hook_entry: Path, event_name: str) -> str:
    return f'"{python_exe}" "{hook_entry}" --event {event_name}'


def build_companion_group(
    python_exe: Path,
    hook_entry: Path,
    *,
    include_pretooluse: bool = False,
) -> dict[str, Any]:
    group: dict[str, Any] = {}
    for ev in FLAT_EVENTS:
        group[ev] = [
            {
                "type": "command",
                "command": build_hook_command(python_exe, hook_entry, ev),
                "timeout": 10,
            }
        ]

    matcher_events = list(MATCHER_EVENTS)
    if include_pretooluse:
        matcher_events.insert(0, OPTIONAL_PRETOOL_EVENT)

    for ev in matcher_events:
        group[ev] = [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "type": "command",
                        "command": build_hook_command(python_exe, hook_entry, ev),
                        "timeout": 10,
                    }
                ],
            }
        ]
    return group


def create_timestamped_backup(target_path: Path) -> Path:
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = target_path.with_name(f"{target_path.name}.bak.{ts}")
    counter = 1
    while candidate.exists():
        candidate = target_path.with_name(f"{target_path.name}.bak.{ts}.{counter}")
        counter += 1
    candidate.write_bytes(target_path.read_bytes())
    return candidate


def atomic_write_json(target_path: Path, data: dict[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f"{target_path.name}.{os.getpid()}.tmp")
    text = json.dumps(data, indent=2) + "\n"
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, target_path)


def merge_hooks_config(
    existing: dict[str, Any],
    companion_group: dict[str, Any],
) -> dict[str, Any]:
    merged = copy.deepcopy(existing)
    merged[COMPANION_GROUP_KEY] = companion_group
    return merged


def _confirm_prompt(prompt: str) -> bool:
    if not sys.stdin or not sys.stdin.isatty():
        return False
    try:
        answer = input(prompt).strip().lower()
    except (EOFError, OSError):
        return False
    return answer in ("y", "yes")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely install Antigravity Companion global hooks into hooks.json",
    )
    parser.add_argument(
        "--gemini-dir",
        default=None,
        help="Override target .gemini directory (defaults to AGY_COMPANION_GEMINI_DIR or ~/.gemini)",
    )
    parser.add_argument(
        "--python-exe",
        default=None,
        help="Absolute path to Python executable (defaults to sys.executable)",
    )
    parser.add_argument(
        "--hook-entry",
        default=None,
        help="Absolute path to hook_entry.py (defaults to <repo_root>/hook_entry.py)",
    )
    parser.add_argument(
        "--include-pretooluse",
        action="store_true",
        help="Opt-in to PreToolUse hook (omitted by default; uses zero-byte stdout pass-through)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned hooks.json changes/diff without modifying any files",
    )
    parser.add_argument(
        "--yes",
        "--apply",
        dest="apply",
        action="store_true",
        help="Apply changes without interactive confirmation prompt",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    gemini_dir = resolve_gemini_dir(args.gemini_dir)
    hooks_path = gemini_dir / "config" / "hooks.json"

    python_exe = Path(args.python_exe).expanduser().resolve() if args.python_exe else Path(sys.executable).resolve()
    hook_entry = (
        Path(args.hook_entry).expanduser().resolve()
        if args.hook_entry
        else (resolve_repo_root() / "hook_entry.py").resolve()
    )

    if not hook_entry.exists():
        print(f"[ERROR] hook_entry.py not found at: {hook_entry}", file=sys.stderr)
        return 2

    existing: dict[str, Any] = {}
    before_text = ""
    if hooks_path.exists():
        try:
            before_text = hooks_path.read_text(encoding="utf-8")
            loaded = json.loads(before_text)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[ERROR] Failed to parse existing {hooks_path}: {exc}", file=sys.stderr)
            return 2
        if not isinstance(loaded, dict):
            print(f"[ERROR] Existing {hooks_path} root must be a JSON object.", file=sys.stderr)
            return 2
        existing = loaded

    companion_group = build_companion_group(
        python_exe,
        hook_entry,
        include_pretooluse=bool(args.include_pretooluse),
    )
    merged = merge_hooks_config(existing, companion_group)
    after_text = json.dumps(merged, indent=2) + "\n"

    events_list = list(companion_group.keys())
    print(f"Target hooks.json: {hooks_path}")
    print(f"Python executable: {python_exe}")
    print(f"Hook entrypoint:   {hook_entry}")
    print(f"Events to install: {events_list}")
    print(f"Preserved groups:  {[k for k in existing.keys() if k != COMPANION_GROUP_KEY]}")

    diff_lines = list(
        difflib.unified_diff(
            before_text.splitlines(),
            after_text.splitlines(),
            fromfile=str(hooks_path) if hooks_path.exists() else "<new hooks.json>",
            tofile=str(hooks_path),
            lineterm="",
        )
    )
    if diff_lines:
        print("\n--- Planned Diff ---")
        for line in diff_lines:
            print(line)
    else:
        print("\nNo changes needed (hooks.json already up to date).")

    if args.dry_run:
        print("\n[DRY-RUN] No files were modified.")
        return 0

    if not diff_lines:
        return 0

    if not args.apply:
        if not _confirm_prompt(f"\nApply changes to {hooks_path}? [y/N]: "):
            print("Aborted (no changes written). Pass --yes / --apply to confirm non-interactively.")
            return 1

    backup_path: Path | None = None
    if hooks_path.exists():
        backup_path = create_timestamped_backup(hooks_path)
        print(f"Created backup: {backup_path}")

    atomic_write_json(hooks_path, merged)
    print(f"Updated {hooks_path} successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
