"""Tests for M5 hook install/uninstall scripts, startup script safety, and repo hygiene."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_HOOKS = REPO_ROOT / "scripts" / "install_hooks.py"
UNINSTALL_HOOKS = REPO_ROOT / "scripts" / "uninstall_hooks.py"
INSTALL_STARTUP = REPO_ROOT / "scripts" / "install_startup.ps1"
UNINSTALL_STARTUP = REPO_ROOT / "scripts" / "uninstall_startup.ps1"
MEASURE_BASELINE = REPO_ROOT / "scripts" / "measure_baseline.py"


def _run_py(script: Path, args: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=str(REPO_ROOT),
        env=merged_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )


def test_install_hooks_dry_run_and_non_interactive_abort(tmp_path: Path) -> None:
    gemini_dir = tmp_path / ".gemini"
    hooks_path = gemini_dir / "config" / "hooks.json"

    # Dry-run creates nothing
    dry = _run_py(INSTALL_HOOKS, ["--gemini-dir", str(gemini_dir), "--dry-run"])
    assert dry.returncode == 0, dry.stderr
    assert "[DRY-RUN]" in dry.stdout
    assert not hooks_path.exists()

    # Non-interactive without --yes/--apply aborts safely without modifying disk
    abort = _run_py(INSTALL_HOOKS, ["--gemini-dir", str(gemini_dir)])
    assert abort.returncode != 0
    assert not hooks_path.exists()


def test_install_and_uninstall_hooks_roundtrip_preserves_existing_and_backups(tmp_path: Path) -> None:
    gemini_dir = tmp_path / ".gemini"
    hooks_path = gemini_dir / "config" / "hooks.json"
    hooks_path.parent.mkdir(parents=True, exist_ok=True)

    existing_payload = {
        "antigravity-notifier-global-probe": {
            "Stop": [
                {
                    "type": "command",
                    "command": "\"python\" probe.py hook --event Stop",
                    "timeout": 10,
                }
            ]
        },
        "user-custom-hook": {
            "SessionStart": [{"type": "command", "command": "echo hi", "timeout": 5}]
        },
    }
    hooks_path.write_text(json.dumps(existing_payload, indent=2), encoding="utf-8")

    # Install 5 default events via AGY_COMPANION_GEMINI_DIR + --yes
    res = _run_py(
        INSTALL_HOOKS,
        ["--yes"],
        env={"AGY_COMPANION_GEMINI_DIR": str(gemini_dir)},
    )
    assert res.returncode == 0, res.stderr

    backups_after_install = list(hooks_path.parent.glob("hooks.json.bak.*"))
    assert len(backups_after_install) == 1
    assert json.loads(backups_after_install[0].read_text(encoding="utf-8")) == existing_payload

    installed = json.loads(hooks_path.read_text(encoding="utf-8"))
    # Unrelated groups preserved verbatim
    assert installed["antigravity-notifier-global-probe"] == existing_payload["antigravity-notifier-global-probe"]
    assert installed["user-custom-hook"] == existing_payload["user-custom-hook"]

    comp = installed["antigravity-companion"]
    assert set(comp.keys()) == {"SessionStart", "PreInvocation", "PostInvocation", "PostToolUse", "Stop"}
    assert "PreToolUse" not in comp

    for flat_ev in ("SessionStart", "PreInvocation", "PostInvocation", "Stop"):
        entries = comp[flat_ev]
        assert isinstance(entries, list) and len(entries) == 1
        assert entries[0]["type"] == "command"
        assert entries[0]["timeout"] == 10
        assert "hook_entry.py" in entries[0]["command"]
        assert f"--event {flat_ev}" in entries[0]["command"]

    post_tool = comp["PostToolUse"]
    assert isinstance(post_tool, list) and len(post_tool) == 1
    assert post_tool[0]["matcher"] == "*"
    assert post_tool[0]["hooks"][0]["type"] == "command"
    assert post_tool[0]["hooks"][0]["timeout"] == 10
    assert "--event PostToolUse" in post_tool[0]["hooks"][0]["command"]

    # Opt-in PreToolUse
    res_pre = _run_py(
        INSTALL_HOOKS,
        ["--gemini-dir", str(gemini_dir), "--include-pretooluse", "--apply"],
    )
    assert res_pre.returncode == 0, res_pre.stderr
    installed_with_pre = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert "PreToolUse" in installed_with_pre["antigravity-companion"]
    pre_tool = installed_with_pre["antigravity-companion"]["PreToolUse"]
    assert pre_tool[0]["matcher"] == "*"
    assert "--event PreToolUse" in pre_tool[0]["hooks"][0]["command"]

    # Uninstall dry-run must not modify
    un_dry = _run_py(UNINSTALL_HOOKS, ["--gemini-dir", str(gemini_dir), "--dry-run"])
    assert un_dry.returncode == 0
    assert "antigravity-companion" in json.loads(hooks_path.read_text(encoding="utf-8"))

    # Uninstall non-interactive without --yes must abort
    un_abort = _run_py(UNINSTALL_HOOKS, ["--gemini-dir", str(gemini_dir)])
    assert un_abort.returncode != 0
    assert "antigravity-companion" in json.loads(hooks_path.read_text(encoding="utf-8"))

    # Uninstall --yes removes only companion group and preserves unrelated groups
    un_res = _run_py(UNINSTALL_HOOKS, ["--gemini-dir", str(gemini_dir), "--yes"])
    assert un_res.returncode == 0, un_res.stderr
    after_uninstall = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert after_uninstall == existing_payload


def test_uninstall_hooks_empty_object_cleanup_and_keep_empty(tmp_path: Path) -> None:
    gemini_dir = tmp_path / ".gemini"
    hooks_path = gemini_dir / "config" / "hooks.json"

    # Install fresh (no pre-existing groups)
    res = _run_py(INSTALL_HOOKS, ["--gemini-dir", str(gemini_dir), "--yes"])
    assert res.returncode == 0, res.stderr
    assert hooks_path.exists()

    # Default uninstall removes empty hooks.json after creating backup
    un_res = _run_py(UNINSTALL_HOOKS, ["--gemini-dir", str(gemini_dir), "--yes"])
    assert un_res.returncode == 0, un_res.stderr
    assert not hooks_path.exists()
    assert len(list(hooks_path.parent.glob("hooks.json.bak.*"))) == 1

    # Re-install and test --keep-empty
    assert _run_py(INSTALL_HOOKS, ["--gemini-dir", str(gemini_dir), "--yes"]).returncode == 0
    un_keep = _run_py(UNINSTALL_HOOKS, ["--gemini-dir", str(gemini_dir), "--yes", "--keep-empty"])
    assert un_keep.returncode == 0, un_keep.stderr
    assert hooks_path.exists()
    assert json.loads(hooks_path.read_text(encoding="utf-8")) == {}

    # Uninstalling again when no companion hooks exist is a clean no-op
    un_noop = _run_py(UNINSTALL_HOOKS, ["--gemini-dir", str(gemini_dir), "--yes"])
    assert un_noop.returncode == 0


def test_startup_powershell_scripts_safety_contracts() -> None:
    assert INSTALL_STARTUP.exists()
    assert UNINSTALL_STARTUP.exists()

    install_text = INSTALL_STARTUP.read_text(encoding="utf-8")
    uninstall_text = UNINSTALL_STARTUP.read_text(encoding="utf-8")

    # Both require SupportsShouldProcess + ConfirmImpact='High' + -Apply
    for text in (install_text, uninstall_text):
        assert "SupportsShouldProcess" in text
        assert "ConfirmImpact = 'High'" in text or 'ConfirmImpact="High"' in text
        assert "[switch]$Apply" in text
        assert "$PSCmdlet.ShouldProcess" in text
        assert "powercfg" not in text.lower()

    # Interactive user logon (WinSta0\Default), never Session 0 SYSTEM
    assert "-LogonType Interactive" in install_text
    assert "$Tray" in install_text
    assert "$Port" in install_text
    assert "$HostAddress" in install_text
    assert "$TaskName" in install_text


def test_repository_hygiene_gitignore_example_config_and_personal_paths() -> None:
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("__pycache__/", "*.db", "*.pem", "*.key", "config.local.json", "spool/", "android/.gradle/"):
        assert pattern in gitignore, f"Missing {pattern} in .gitignore"

    cfg_example = json.loads((REPO_ROOT / "config.example.json").read_text(encoding="utf-8"))
    assert cfg_example["auth_token"] == "REPLACE_WITH_GENERATED_TOKEN"
    assert cfg_example["hmac_secret"] == "REPLACE_WITH_GENERATED_SECRET"
    assert cfg_example["data_dir"] == ""
    assert cfg_example["gemini_dir"] == ""

    # Construct forbidden personal path tokens dynamically to avoid self-matching
    forbidden_tokens = [
        "Dwar" + "agesh",
        "d:" + "\\\\" + "remote_anti",
        "d:" + "\\" + "remote_anti",
        "d:" + "/" + "remote_anti",
    ]
    scan_roots = [
        REPO_ROOT / "antigravity_companion",
        REPO_ROOT / "scripts",
        REPO_ROOT / "hook_entry.py",
        REPO_ROOT / "tests",
        REPO_ROOT / "android",
    ]
    files_to_scan: list[Path] = []
    for root in scan_roots:
        if root.is_file():
            files_to_scan.append(root)
        elif root.is_dir():
            for p in root.rglob("*"):
                if p.is_file() and "__pycache__" not in p.parts and p.suffix in (
                    ".py", ".ps1", ".kt", ".kts", ".xml", ".json", ".pro", ".properties"
                ):
                    files_to_scan.append(p)

    leaks: list[str] = []
    for fpath in files_to_scan:
        text = fpath.read_text(encoding="utf-8", errors="replace")
        for tok in forbidden_tokens:
            if tok.lower() in text.lower():
                leaks.append(f"{fpath.relative_to(REPO_ROOT)} contains '{tok}'")
    assert not leaks, f"Personal path leaks detected: {leaks}"


def test_phase0_evidence_preserved_and_git_tracked_files_clean() -> None:
    required_phase0 = [
        "DISCOVERY_REPORT.md",
        "CAPABILITY_MATRIX.md",
        "DATA_SOURCE_MAP.md",
        "HOOK_EVENT_REFERENCE.md",
        "EXPERIMENT_RESULTS.md",
        "SECURITY_AND_LIMITATIONS.md",
        "probe.py",
        "tested_global_hooks.json",
        "logs",
        "sandbox_ws",
        "sandbox_ws2",
    ]
    for rel in required_phase0:
        assert (REPO_ROOT / rel).exists(), f"Missing Phase 0 artifact: {rel}"

    git_exe = shutil.which("git")
    if not git_exe:
        pytest.skip("git executable not found")

    proc = subprocess.run(
        [git_exe, "ls-files"],
        cwd=str(REPO_ROOT),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    tracked = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    forbidden_tracked = [
        f
        for f in tracked
        if f.endswith((".pyc", ".db", ".pem", ".key"))
        or f == "config.local.json"
        or f.startswith("spool/")
    ]
    assert not forbidden_tracked, f"Forbidden files tracked in git: {forbidden_tracked}"


def test_measure_baseline_cli_help() -> None:
    proc = _run_py(MEASURE_BASELINE, ["--help"])
    assert proc.returncode == 0
    assert "--watch-seconds" in proc.stdout
    assert "--json" in proc.stdout
