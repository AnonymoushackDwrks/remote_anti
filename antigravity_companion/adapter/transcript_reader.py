"""Incremental JSONL transcript reader with truncation recovery & update_steps extraction."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import re
from typing import Any

from antigravity_companion.models import ChecklistCounts

_TASK_MD_CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[([ xX/\-~!])\]\s+(.+)$")


@dataclass(slots=True)
class TranscriptCheckpoint:
    byte_offset: int = 0
    file_size: int = 0
    mtime_ns: int = 0
    partial_buffer: str = ""
    last_step_index: int | None = None
    last_step_type: str | None = None
    last_step_status: str | None = None
    last_step_created_at: str | None = None
    last_model: str | None = None
    last_planner_step_index: int | None = None
    last_planner_status: str | None = None
    last_planner_has_content: bool = False
    last_planner_content_preview: str | None = None
    last_planner_tool_names: list[str] = field(default_factory=list)
    last_planner_has_artifact_write: bool = False
    checklist_counts: dict[str, int] | None = None
    saw_update_steps: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> TranscriptCheckpoint:
        if not data:
            return cls()
        return cls(
            byte_offset=int(data.get("byte_offset", 0)),
            file_size=int(data.get("file_size", 0)),
            mtime_ns=int(data.get("mtime_ns", 0)),
            partial_buffer=str(data.get("partial_buffer", "")),
            last_step_index=data.get("last_step_index"),
            last_step_type=data.get("last_step_type"),
            last_step_status=data.get("last_step_status"),
            last_step_created_at=data.get("last_step_created_at"),
            last_model=data.get("last_model"),
            last_planner_step_index=data.get("last_planner_step_index"),
            last_planner_status=data.get("last_planner_status"),
            last_planner_has_content=bool(data.get("last_planner_has_content", False)),
            last_planner_content_preview=data.get("last_planner_content_preview"),
            last_planner_tool_names=list(data.get("last_planner_tool_names") or []),
            last_planner_has_artifact_write=bool(data.get("last_planner_has_artifact_write", False)),
            checklist_counts=data.get("checklist_counts"),
            saw_update_steps=bool(data.get("saw_update_steps", False)),
        )


@dataclass(slots=True)
class TranscriptStepRecord:
    step_index: int | None
    step_type: str
    source: str
    status: str
    created_at: str | None
    model: str | None
    has_content: bool
    content_preview: str | None
    tool_names: list[str] = field(default_factory=list)
    has_artifact_write: bool = False
    truncated_fields: list[str] = field(default_factory=list)


@dataclass(slots=True)
class TranscriptReadResult:
    exists: bool
    restarted_read: bool = False
    new_steps: list[TranscriptStepRecord] = field(default_factory=list)
    checkpoint: TranscriptCheckpoint = field(default_factory=TranscriptCheckpoint)
    checklist: ChecklistCounts | None = None
    malformed_lines: int = 0
    error: str | None = None


def parse_update_steps_args(args: Any) -> ChecklistCounts | None:
    if not isinstance(args, dict):
        return None
    steps = args.get("steps")
    if not isinstance(steps, list):
        return None
    counts = ChecklistCounts(total=len(steps))
    for item in steps:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "pending").strip().lower()
        if status in ("done", "completed"):
            counts.done += 1
        elif status == "in_progress":
            counts.in_progress += 1
        elif status == "skipped":
            counts.skipped += 1
        elif status == "failed":
            counts.failed += 1
        else:
            counts.pending += 1
    return counts


def parse_legacy_task_md(task_md_path: Path) -> ChecklistCounts | None:
    """Low-priority fallback for legacy conversations that lack update_steps."""
    if not task_md_path.exists():
        return None
    try:
        lines = task_md_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    counts = ChecklistCounts()
    matched = False
    for line in lines:
        m = _TASK_MD_CHECKBOX_RE.match(line)
        if not m:
            continue
        matched = True
        counts.total += 1
        mark = m.group(1)
        if mark in ("x", "X"):
            counts.done += 1
        elif mark == "/":
            counts.in_progress += 1
        elif mark in ("-", "~"):
            counts.skipped += 1
        elif mark == "!":
            counts.failed += 1
        else:
            counts.pending += 1
    return counts if matched else None


def lookup_full_transcript_content(
    full_transcript_path: Path | None,
    step_index: int | None,
    *,
    max_preview_len: int = 300,
) -> str | None:
    if full_transcript_path is None or step_index is None or not full_transcript_path.exists():
        return None
    try:
        with full_transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict) and obj.get("step_index") == step_index:
                    content = obj.get("content")
                    if isinstance(content, str) and content:
                        return content[:max_preview_len]
    except OSError:
        return None
    return None


def _has_artifact_write(tool_calls: list[Any]) -> bool:
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        name = str(tc.get("name") or "")
        args = tc.get("args")
        if name in ("write_to_file", "write_file") and isinstance(args, dict):
            if args.get("ArtifactMetadata") or args.get("IsArtifact") or args.get("artifactMetadata"):
                return True
    return False


def read_incremental_transcript(
    transcript_path: Path,
    checkpoint: TranscriptCheckpoint | None = None,
    *,
    full_transcript_path: Path | None = None,
    brain_dir: Path | None = None,
    chunks_dir: Path | None = None,
    max_preview_len: int = 300,
    fetch_truncated_preview: bool = False,
) -> TranscriptReadResult:
    cp = TranscriptCheckpoint.from_dict(checkpoint.to_dict() if checkpoint else None)

    if not transcript_path.exists():
        return TranscriptReadResult(exists=False, checkpoint=cp)

    try:
        stat = transcript_path.stat()
    except OSError as exc:
        return TranscriptReadResult(exists=True, checkpoint=cp, error=str(exc))

    current_size = stat.st_size
    current_mtime_ns = stat.st_mtime_ns
    restarted_read = False

    if current_size < cp.byte_offset:
        # Truncation or rotation detected
        restarted_read = True
        cp.byte_offset = 0
        cp.partial_buffer = ""
        # Check rotated chunks if present and nothing parsed yet
        if chunks_dir and chunks_dir.exists() and not cp.saw_update_steps:
            pass  # Chunks remain readable if needed; primary read resets cleanly from 0

    if current_size == cp.byte_offset and current_mtime_ns == cp.mtime_ns:
        checklist = ChecklistCounts.from_dict(cp.checklist_counts)
        if checklist is None and not cp.saw_update_steps and brain_dir is not None:
            checklist = parse_legacy_task_md(brain_dir / "task.md")
        return TranscriptReadResult(
            exists=True,
            restarted_read=False,
            new_steps=[],
            checkpoint=cp,
            checklist=checklist,
        )

    bytes_to_read = max(0, current_size - cp.byte_offset)
    if bytes_to_read == 0:
        cp.file_size = current_size
        cp.mtime_ns = current_mtime_ns
        return TranscriptReadResult(
            exists=True,
            restarted_read=restarted_read,
            new_steps=[],
            checkpoint=cp,
            checklist=ChecklistCounts.from_dict(cp.checklist_counts),
        )

    try:
        with transcript_path.open("rb") as fh:
            fh.seek(cp.byte_offset)
            raw_bytes = fh.read(bytes_to_read)
    except OSError as exc:
        return TranscriptReadResult(exists=True, restarted_read=restarted_read, checkpoint=cp, error=str(exc))

    decoded = raw_bytes.decode("utf-8", errors="replace")
    combined = cp.partial_buffer + decoded

    complete_lines: list[str]
    if combined.endswith("\n"):
        complete_lines = combined.splitlines()
        new_partial = ""
    else:
        parts = combined.splitlines()
        if parts:
            new_partial = parts[-1]
            complete_lines = parts[:-1]
        else:
            new_partial = combined
            complete_lines = []

    cp.byte_offset = cp.byte_offset + len(raw_bytes)
    cp.file_size = current_size
    cp.mtime_ns = current_mtime_ns
    cp.partial_buffer = new_partial

    new_steps: list[TranscriptStepRecord] = []
    malformed = 0

    for raw_line in complete_lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(obj, dict):
            malformed += 1
            continue

        step_index = obj.get("step_index")
        step_type = str(obj.get("type") or "")
        source = str(obj.get("source") or "")
        status = str(obj.get("status") or "")
        created_at = str(obj.get("created_at")) if obj.get("created_at") else None
        model = str(obj.get("model")) if obj.get("model") else None
        truncated_fields = [str(f) for f in (obj.get("truncated_fields") or [])]

        content_raw = obj.get("content")
        has_content = isinstance(content_raw, str) and bool(content_raw.strip())
        content_preview = (
            content_raw[:max_preview_len] if isinstance(content_raw, str) and content_raw else None
        )
        if (
            fetch_truncated_preview
            and "content" in truncated_fields
            and full_transcript_path is not None
        ):
            full_prev = lookup_full_transcript_content(
                full_transcript_path, step_index, max_preview_len=max_preview_len
            )
            if full_prev:
                has_content = True
                content_preview = full_prev

        tool_calls = obj.get("tool_calls") if isinstance(obj.get("tool_calls"), list) else []
        tool_names = [str(tc.get("name")) for tc in tool_calls if isinstance(tc, dict) and tc.get("name")]
        has_artifact_write = _has_artifact_write(tool_calls)

        for tc in tool_calls:
            if isinstance(tc, dict) and tc.get("name") == "update_steps":
                parsed_counts = parse_update_steps_args(tc.get("args"))
                if parsed_counts is not None:
                    cp.saw_update_steps = True
                    cp.checklist_counts = parsed_counts.to_dict()

        rec = TranscriptStepRecord(
            step_index=step_index if isinstance(step_index, int) else None,
            step_type=step_type,
            source=source,
            status=status,
            created_at=created_at,
            model=model,
            has_content=has_content,
            content_preview=content_preview,
            tool_names=tool_names,
            has_artifact_write=has_artifact_write,
            truncated_fields=truncated_fields,
        )
        new_steps.append(rec)

        cp.last_step_index = rec.step_index
        cp.last_step_type = rec.step_type
        cp.last_step_status = rec.status
        cp.last_step_created_at = rec.created_at
        if rec.model:
            cp.last_model = rec.model
        if rec.step_type == "PLANNER_RESPONSE":
            cp.last_planner_step_index = rec.step_index
            cp.last_planner_status = rec.status
            cp.last_planner_has_content = rec.has_content
            cp.last_planner_content_preview = rec.content_preview
            cp.last_planner_tool_names = list(rec.tool_names)
            cp.last_planner_has_artifact_write = rec.has_artifact_write

    checklist = ChecklistCounts.from_dict(cp.checklist_counts)
    if checklist is None and not cp.saw_update_steps and brain_dir is not None:
        checklist = parse_legacy_task_md(brain_dir / "task.md")

    return TranscriptReadResult(
        exists=True,
        restarted_read=restarted_read,
        new_steps=new_steps,
        checkpoint=cp,
        checklist=checklist,
        malformed_lines=malformed,
    )
