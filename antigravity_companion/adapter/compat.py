"""Version, capability, and SQLite schema compatibility detector."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any

from antigravity_companion.adapter.paths import AppDataRoot, discover_app_data_roots
from antigravity_companion.adapter.sqlite_reader import (
    REQUIRED_STEPS_COLUMNS,
    REQUIRED_SUMMARY_COLUMNS,
    get_table_columns,
)
from antigravity_companion.config import CompanionConfig
from antigravity_companion.models import CompatibilityReport, SurfaceCapability, utc_now_iso

_SEMVER_RE = re.compile(r"(\d+\.\d+\.\d+)")


def _parse_version_tuple(ver: str | None) -> tuple[int, ...] | None:
    if not ver:
        return None
    m = _SEMVER_RE.search(ver)
    if not m:
        return None
    return tuple(int(x) for x in m.group(1).split("."))


def _read_exe_file_version(exe_path: Path) -> str | None:
    if not exe_path.exists() or os.name != "nt":
        return None
    try:
        import win32api  # type: ignore[import-untyped]

        info = win32api.GetFileVersionInfo(str(exe_path), "\\")
        ms = info["FileVersionMS"]
        ls = info["FileVersionLS"]
        return f"{win32api.HIWORD(ms)}.{win32api.LOWORD(ms)}.{win32api.HIWORD(ls)}"
    except Exception:
        return None


def _read_asar_package_version(asar_path: Path) -> str | None:
    if not asar_path.exists():
        return None
    try:
        # Read small prefix of asar header without loading full archive
        with asar_path.open("rb") as fh:
            header_bytes = fh.read(16384)
        text = header_bytes.decode("utf-8", errors="ignore")
        m = re.search(r'"version"\s*:\s*"(\d+\.\d+\.\d+)"', text)
        return m.group(1) if m else None
    except OSError:
        return None


def read_safe_daemon_ls_versions(app_dir: Path) -> list[str]:
    """Read only lsVersion from daemon/hub_*.json; explicitly ignores csrfToken."""
    daemon_dir = app_dir / "daemon"
    if not daemon_dir.exists():
        return []
    versions: list[str] = []
    try:
        for p in sorted(daemon_dir.glob("hub_*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:5]:
            try:
                raw = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, dict):
                # Explicitly never read or store csrfToken
                ls_ver = raw.get("lsVersion")
                if ls_ver:
                    versions.append(str(ls_ver))
    except OSError:
        pass
    return versions


def _inspect_ide_surface(config: CompanionConfig, ide_migrated: bool) -> SurfaceCapability:
    pkg_json = config.local_programs_dir / "Antigravity IDE" / "resources" / "app" / "package.json"
    exe_path = config.local_programs_dir / "Antigravity IDE" / "Antigravity IDE.exe"
    state_db = config.roaming_app_data_dir / "Antigravity IDE" / "User" / "globalStorage" / "state.vscdb"

    installed = pkg_json.exists() or exe_path.exists()
    version: str | None = None
    notes: list[str] = []

    if pkg_json.exists():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict) and data.get("version"):
                version = str(data["version"])
        except (OSError, json.JSONDecodeError):
            notes.append("Failed to parse Antigravity IDE package.json")
    if not version and exe_path.exists():
        version = _read_exe_file_version(exe_path)

    if state_db.exists():
        notes.append("IDE globalStorage state.vscdb present")
    if ide_migrated:
        notes.append("IDE storage migrated (.ide_migration present -> reading ~/.gemini/antigravity)")

    status = "compatible" if installed else "absent"
    return SurfaceCapability(
        surface_name="antigravity_ide",
        app_data_dir="antigravity" if ide_migrated else "antigravity-ide",
        installed=installed,
        version=version,
        status=status,
        notes=notes,
    )


def _inspect_desktop_surface(config: CompanionConfig) -> SurfaceCapability:
    exe_path = config.local_programs_dir / "Antigravity" / "Antigravity.exe"
    asar_path = config.local_programs_dir / "Antigravity" / "resources" / "app.asar"
    installed = exe_path.exists() or asar_path.exists()
    version = _read_exe_file_version(exe_path) or _read_asar_package_version(asar_path)
    notes: list[str] = []
    status = "absent"
    if installed:
        status = "compatible"
        vt = _parse_version_tuple(version)
        if vt is not None and vt < (2, 36, 0):
            status = "degraded"
            notes.append(f"Antigravity 2.0 version {version} is older than reference 2.36.0")
    return SurfaceCapability(
        surface_name="antigravity_desktop",
        app_data_dir="antigravity",
        installed=installed,
        version=version,
        status=status,
        notes=notes,
    )


def _inspect_cli_surface(config: CompanionConfig) -> SurfaceCapability:
    ver_file = config.gemini_dir / "bin" / "agy.version.json"
    cli_dir = config.gemini_dir / "antigravity-cli"
    installed = ver_file.exists() or cli_dir.exists()
    version: str | None = None
    notes: list[str] = []

    if ver_file.exists():
        try:
            data = json.loads(ver_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                version = str(data.get("version") or data.get("agyVersion") or "") or None
        except (OSError, json.JSONDecodeError):
            notes.append("Failed to parse agy.version.json")

    ls_versions = read_safe_daemon_ls_versions(config.gemini_dir / "antigravity")
    if ls_versions:
        notes.append(f"Observed hub lsVersion: {ls_versions[0]}")

    status = "compatible" if installed else "absent"
    return SurfaceCapability(
        surface_name="antigravity_cli",
        app_data_dir="antigravity-cli",
        installed=installed,
        version=version,
        status=status,
        notes=notes,
    )


def check_schema_for_root(root: AppDataRoot) -> tuple[bool, list[str], list[str]]:
    """Return (compatible, warnings, incompatible_reasons) for a single app_data_dir root."""
    warnings: list[str] = []
    incompatible: list[str] = []

    if not root.summaries_db.exists():
        warnings.append(f"{root.name}: conversation_summaries.db not found yet")
        return True, warnings, incompatible

    res = get_table_columns(root.summaries_db, "conversation_summaries")
    if not res.ok:
        if res.error_kind == "locked":
            warnings.append(f"{root.name}: conversation_summaries.db temporarily locked during compat check")
            return True, warnings, incompatible
        incompatible.append(f"{root.name}: conversation_summaries.db unreadable ({res.error_kind}: {res.error_message})")
        return False, warnings, incompatible

    cols = res.data or set()
    if not cols:
        incompatible.append(f"{root.name}: missing table conversation_summaries")
        return False, warnings, incompatible

    missing_req = sorted(REQUIRED_SUMMARY_COLUMNS - cols)
    if missing_req:
        incompatible.append(
            f"{root.name}: conversation_summaries missing required columns: {', '.join(missing_req)}"
        )
        return False, warnings, incompatible

    # Sample up to 3 recent conversation DBs for steps table schema compatibility
    conv_dir = root.path / "conversations"
    if conv_dir.exists():
        try:
            dbs = sorted(conv_dir.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
        except OSError:
            dbs = []
        for db_file in dbs:
            sres = get_table_columns(db_file, "steps")
            if not sres.ok:
                if sres.error_kind == "locked":
                    warnings.append(f"{root.name}/{db_file.name}: temporarily locked during compat check")
                    continue
                incompatible.append(
                    f"{root.name}/{db_file.name}: steps table unreadable ({sres.error_kind}: {sres.error_message})"
                )
                return False, warnings, incompatible
            scols = sres.data or set()
            if not scols:
                incompatible.append(f"{root.name}/{db_file.name}: missing table steps")
                return False, warnings, incompatible
            missing_steps = sorted(REQUIRED_STEPS_COLUMNS - scols)
            if missing_steps:
                incompatible.append(
                    f"{root.name}/{db_file.name}: steps missing required columns: {', '.join(missing_steps)}"
                )
                return False, warnings, incompatible

    return True, warnings, incompatible


def check_compatibility(
    config: CompanionConfig,
    roots: list[AppDataRoot] | None = None,
    ide_migration_present: bool | None = None,
) -> CompatibilityReport:
    if roots is None or ide_migration_present is None:
        discovered_roots, discovered_mig = discover_app_data_roots(config.gemini_dir, config.app_data_dirs)
        if roots is None:
            roots = discovered_roots
        if ide_migration_present is None:
            ide_migration_present = discovered_mig

    surfaces = [
        _inspect_ide_surface(config, ide_migration_present),
        _inspect_desktop_surface(config),
        _inspect_cli_surface(config),
    ]

    schema_warnings: list[str] = []
    unsupported_reasons: list[str] = []

    if not roots:
        schema_warnings.append(f"No Antigravity data directories found under {config.gemini_dir}")

    for root in roots:
        ok, warns, incomp = check_schema_for_root(root)
        schema_warnings.extend(warns)
        unsupported_reasons.extend(incomp)

    if unsupported_reasons:
        overall = "incompatible"
    elif schema_warnings or any(s.status == "degraded" for s in surfaces):
        overall = "degraded"
    elif not any(s.installed for s in surfaces) and not roots:
        overall = "degraded"
    else:
        overall = "compatible"

    return CompatibilityReport(
        overall_status=overall,
        surfaces=surfaces,
        schema_warnings=schema_warnings,
        unsupported_reasons=unsupported_reasons,
        checked_at=utc_now_iso(),
    )
