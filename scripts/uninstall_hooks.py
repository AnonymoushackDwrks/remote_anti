#!/usr/bin/env python3
"""Safely uninstall Antigravity Companion hooks from <gemini_dir>/config/hooks.json.

Removes only the 'antigravity-companion' group (and any group referencing
hook_entry.py), preserves all unrelated user hook groups, creates a timestamped
backup before modifying, and deletes an empty {} hooks.json by default unless
--keep-empty is passed.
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


def resolve_gemini_dir(explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_val = os.environ.get("AGY_COMPANION_GEMINI_DIR")
    if env_val:
        return Path(env_val).expanduser().resolve()
    return (Path.home() / ".gemini").resolve()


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


def _is_companion_group(group_key: str, group_val: Any) -> bool:
    if group_key == COMPANION_GROUP_KEY:
        return True
    try:
        serialized = json.dumps(group_val)
    except (TypeError, ValueError):
        return False
    return "hook_entry.py" in serialized


def remove_companion_groups(existing: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    remaining = copy.deepcopy(existing)
    removed_keys: list[str] = []
    for key in list(remaining.keys()):
        if _is_companion_group(key, remaining[key]):
            removed_keys.append(key)
            del remaining[key]
    return remaining, removed_keys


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
        description="Safely uninstall Antigravity Companion hooks from hooks.json",
    )
    parser.add_argument(
        "--gemini-dir",
        default=None,
        help="Override target .gemini directory (defaults to AGY_COMPANION_GEMINI_DIR or ~/.gemini)",
    )
    parser.add_argument(
        "--keep-empty",
        action="store_true",
        help="Keep an empty {} hooks.json instead of removing it when no other hook groups remain",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned hooks.json changes without modifying any files",
    )
    parser.add_argument(
        "--yes",
        "--apply",
        dest="apply",
        action="store_true",
        help="Apply removal without interactive confirmation prompt",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    gemini_dir = resolve_gemini_dir(args.gemini_dir)
    hooks_path = gemini_dir / "config" / "hooks.json"

    if not hooks_path.exists():
        print(f"No hooks.json found at {hooks_path}; nothing to uninstall.")
        return 0

    try:
        before_text = hooks_path.read_text(encoding="utf-8")
        loaded = json.loads(before_text)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[ERROR] Failed to parse {hooks_path}: {exc}", file=sys.stderr)
        return 2

    if not isinstance(loaded, dict):
        print(f"[ERROR] {hooks_path} root is not a JSON object.", file=sys.stderr)
        return 2

    remaining, removed_keys = remove_companion_groups(loaded)
    if not removed_keys:
        print(f"No Antigravity Companion hook groups found in {hooks_path}; nothing to remove.")
        return 0

    remove_file = (len(remaining) == 0) and (not args.keep_empty)
    after_text = "" if remove_file else (json.dumps(remaining, indent=2) + "\n")

    print(f"Target hooks.json: {hooks_path}")
    print(f"Groups to remove:  {removed_keys}")
    print(f"Preserved groups:  {list(remaining.keys())}")
    if remove_file:
        print("Resulting object is empty {}; hooks.json will be removed after backup.")

    diff_lines = list(
        difflib.unified_diff(
            before_text.splitlines(),
            after_text.splitlines(),
            fromfile=str(hooks_path),
            tofile="<removed>" if remove_file else str(hooks_path),
            lineterm="",
        )
    )
    if diff_lines:
        print("\n--- Planned Diff ---")
        for line in diff_lines:
            print(line)

    if args.dry_run:
        print("\n[DRY-RUN] No files were modified.")
        return 0

    if not args.apply:
        if not _confirm_prompt(f"\nRemove companion hooks from {hooks_path}? [y/N]: "):
            print("Aborted (no changes written). Pass --yes / --apply to confirm non-interactively.")
            return 1

    backup_path = create_timestamped_backup(hooks_path)
    print(f"Created backup: {backup_path}")

    if remove_file:
        hooks_path.unlink()
        print(f"Removed empty {hooks_path}.")
    else:
        atomic_write_json(hooks_path, remaining)
        print(f"Updated {hooks_path} (preserved {len(remaining)} unrelated group(s)).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
