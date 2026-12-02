"""Antigravity filesystem path discovery & workspace URI normalization."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Iterable
import urllib.parse

_DRIVE_URI_RE = re.compile(r"^file:///([A-Za-z]):(?:/(.*))?$")
_DRIVE_PATH_RE = re.compile(r"^([A-Za-z]):(?:[\\/](.*))?$")
_PBTXT_TITLE_RE = re.compile(r'title\s*:\s*"((?:\\.|[^"\\])*)"')


def normalize_workspace_uri(uri_or_path: str | None) -> str:
    """Canonicalize file:///d%3A/foo, file:///D:/foo/, and d:\\foo to file:///d:/foo."""
    if not uri_or_path:
        return ""
    raw = str(uri_or_path).strip()
    if not raw:
        return ""

    if raw.lower().startswith("file://"):
        # Unquote percent-encoded characters such as %3A and spaces
        unquoted = urllib.parse.unquote(raw)
        # Strip file:// prefix variants (file:///d:/... or file://d:/...)
        if unquoted.lower().startswith("file:///"):
            rest = unquoted[8:]
        else:
            rest = unquoted[7:].lstrip("/")
        rest = rest.replace("\\", "/")
        m_drive = _DRIVE_PATH_RE.match(rest)
        if m_drive:
            drive = m_drive.group(1).lower()
            tail = (m_drive.group(2) or "").strip("/")
            return f"file:///{drive}:/{tail}" if tail else f"file:///{drive}:/"
        clean = rest.strip("/")
        return f"file:///{clean}" if clean else ""

    # Plain filesystem path
    norm = raw.replace("\\", "/")
    m_path = _DRIVE_PATH_RE.match(norm)
    if m_path:
        drive = m_path.group(1).lower()
        tail = (m_path.group(2) or "").strip("/")
        return f"file:///{drive}:/{tail}" if tail else f"file:///{drive}:/"

    clean = norm.rstrip("/")
    if clean.startswith("/"):
        return f"file://{clean}"
    return f"file:///{clean}"


def extract_workspace_name(uri_or_path: str | None) -> str:
    """Extract final path segment as workspace_name from URI or local path."""
    norm = normalize_workspace_uri(uri_or_path)
    if not norm:
        return "unknown"
    tail = norm.split(":///", 1)[-1].rstrip("/")
    if not tail:
        return "unknown"
    # Handle bare drive like "d:"
    if re.fullmatch(r"[a-zA-Z]:", tail):
        return tail.rstrip(":")
    parts = [p for p in tail.split("/") if p]
    return parts[-1] if parts else "unknown"


@dataclass(frozen=True, slots=True)
class AppDataRoot:
    name: str
    path: Path
    ide_migrated: bool = False

    @property
    def summaries_db(self) -> Path:
        return self.path / "conversation_summaries.db"

    def conversation_db(self, cid: str) -> Path:
        return self.path / "conversations" / f"{cid}.db"

    def brain_dir(self, cid: str) -> Path:
        return self.path / "brain" / cid

    def transcript_path(self, cid: str) -> Path:
        return self.brain_dir(cid) / ".system_generated" / "logs" / "transcript.jsonl"

    def transcript_full_path(self, cid: str) -> Path:
        return self.brain_dir(cid) / ".system_generated" / "logs" / "transcript_full.jsonl"

    def transcript_chunks_dir(self, cid: str) -> Path:
        return self.brain_dir(cid) / ".system_generated" / "logs" / "chunks" / "transcript"

    def step_output_path(self, cid: str, step_idx: int) -> Path:
        return self.brain_dir(cid) / ".system_generated" / "steps" / str(step_idx) / "output.txt"

    def presence_lock(self, cid: str) -> Path:
        return self.path / "presence" / f"{cid}.lock"

    def annotation_file(self, cid: str) -> Path:
        return self.path / "annotations" / f"{cid}.pbtxt"

    def daemon_dir(self) -> Path:
        return self.path / "daemon"


def discover_app_data_roots(
    gemini_dir: Path,
    configured_dirs: Iterable[str] = ("antigravity", "antigravity-cli"),
) -> tuple[list[AppDataRoot], bool]:
    """Dynamically discover active Antigravity app_data_dir roots.

    Returns (active_roots, ide_migration_present).
    Reads `antigravity-ide` only if `.ide_migration` is absent.
    """
    roots: list[AppDataRoot] = []
    seen: set[str] = set()
    ide_migration_present = (gemini_dir / "antigravity-ide" / ".ide_migration").exists()

    for name in configured_dirs:
        if name in seen:
            continue
        seen.add(name)
        candidate = gemini_dir / name
        if name == "antigravity-ide" and ide_migration_present:
            continue
        if candidate.exists():
            roots.append(AppDataRoot(name=name, path=candidate, ide_migrated=ide_migration_present))

    # Also auto-discover antigravity-cli if created after service startup
    if "antigravity-cli" not in seen:
        cli_dir = gemini_dir / "antigravity-cli"
        if cli_dir.exists():
            roots.append(AppDataRoot(name="antigravity-cli", path=cli_dir, ide_migrated=ide_migration_present))

    # Include legacy antigravity-ide ONLY if it exists AND .ide_migration is absent
    if "antigravity-ide" not in seen and not ide_migration_present:
        ide_dir = gemini_dir / "antigravity-ide"
        if ide_dir.exists():
            roots.append(AppDataRoot(name="antigravity-ide", path=ide_dir, ide_migrated=False))

    return roots, ide_migration_present


def load_project_workspace_map(gemini_dir: Path) -> dict[str, tuple[str, str]]:
    """Load optional ~/.gemini/config/projects/*.json mapping projectId -> (name, normalized_uri)."""
    projects_dir = gemini_dir / "config" / "projects"
    mapping: dict[str, tuple[str, str]] = {}
    if not projects_dir.exists():
        return mapping
    try:
        for json_path in projects_dir.glob("*.json"):
            try:
                data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            pid = str(data.get("projectId") or json_path.stem)
            name = str(data.get("name") or "")
            folder_uri = ""
            resources = data.get("projectResources")
            if isinstance(resources, dict):
                res_list = resources.get("resources")
                if isinstance(res_list, list):
                    for item in res_list:
                        if isinstance(item, dict) and item.get("folderUri"):
                            folder_uri = normalize_workspace_uri(str(item["folderUri"]))
                            break
            if not name and folder_uri:
                name = extract_workspace_name(folder_uri)
            if pid and (name or folder_uri):
                mapping[pid] = (name or "unknown", folder_uri)
    except OSError:
        return mapping
    return mapping


def read_annotation_title(pbtxt_path: Path) -> str | None:
    """Read optional title from annotations/<cid>.pbtxt."""
    if not pbtxt_path.exists():
        return None
    try:
        content = pbtxt_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = _PBTXT_TITLE_RE.search(content)
    if not m:
        return None
    raw = m.group(1)
    try:
        return bytes(raw, "utf-8").decode("unicode_escape")
    except Exception:
        return raw
