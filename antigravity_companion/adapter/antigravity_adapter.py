"""Unified Layer A Antigravity Adapter facade.

Isolates all Antigravity-specific paths, schemas, SQLite readers, incremental
JSONL transcripts, presence locks, process liveness, and hook spool handling.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, Iterable

from antigravity_companion.adapter.compat import check_compatibility
from antigravity_companion.adapter.liveness import (
    check_presence_lock,
    infer_agent_platform,
    list_backend_processes,
    summarize_backend_liveness,
)
from antigravity_companion.adapter.paths import (
    AppDataRoot,
    discover_app_data_roots,
    extract_workspace_name,
    load_project_workspace_map,
    normalize_workspace_uri,
    read_annotation_title,
)
from antigravity_companion.adapter.sqlite_reader import (
    AdapterReadResult,
    ConversationDbSnapshot,
    SummaryRow,
    read_conversation_db,
    read_conversation_summaries,
)
from antigravity_companion.adapter.transcript_reader import (
    TranscriptCheckpoint,
    TranscriptReadResult,
    read_incremental_transcript,
)
from antigravity_companion.config import CompanionConfig
from antigravity_companion.models import AgentPlatform, CompatibilityReport


@dataclass(slots=True)
class SpoolItem:
    path: Path
    record: dict[str, Any] | None
    corrupt: bool = False
    error: str | None = None


@dataclass(slots=True)
class ConversationSummaryCandidate:
    root: AppDataRoot
    summary: SummaryRow
    workspace_uri: str
    workspace_name: str
    agent_platform: AgentPlatform
    presence_lock: str  # "missing" | "locked" | "unlocked" | "error" | "skipped"
    title: str

    @property
    def signature(self) -> tuple[Any, ...]:
        return (
            self.root.name,
            self.summary.step_count,
            self.summary.last_modified_time,
            self.summary.status,
            self.summary.not_fully_idle,
            self.summary.killed,
        )


@dataclass(slots=True)
class AdapterScanBatch:
    roots: list[AppDataRoot]
    ide_migration_present: bool
    processes: list[dict[str, Any]]
    backend_summary: dict[str, bool]
    candidates: list[ConversationSummaryCandidate]
    db_errors: list[tuple[str, str, str]] = field(default_factory=list)  # (root_name, error_kind, message)


@dataclass(slots=True)
class ConversationDetailSnapshot:
    conv_db_result: AdapterReadResult[ConversationDbSnapshot]
    transcript_result: TranscriptReadResult
    annotation_title: str | None = None


class AntigravityAdapter:
    def __init__(self, config: CompanionConfig) -> None:
        self.config = config

    def check_compatibility(self) -> CompatibilityReport:
        return check_compatibility(self.config)

    def read_spool_items(self, limit: int = 500) -> list[SpoolItem]:
        spool_dir = self.config.spool_dir
        if not spool_dir.exists():
            return []
        try:
            files = sorted(
                (p for p in spool_dir.iterdir() if p.is_file() and p.suffix == ".json"),
                key=lambda p: p.name,
            )[:limit]
        except OSError:
            return []

        items: list[SpoolItem] = []
        for fpath in files:
            try:
                raw = fpath.read_text(encoding="utf-8", errors="replace")
                obj = json.loads(raw)
                if not isinstance(obj, dict):
                    items.append(SpoolItem(path=fpath, record=None, corrupt=True, error="Not a JSON object"))
                else:
                    items.append(SpoolItem(path=fpath, record=obj))
            except (OSError, json.JSONDecodeError) as exc:
                items.append(SpoolItem(path=fpath, record=None, corrupt=True, error=str(exc)))
        return items

    def ack_spool_files(self, paths: Iterable[Path]) -> int:
        deleted = 0
        for p in paths:
            try:
                p.unlink(missing_ok=True)
                deleted += 1
            except OSError:
                pass
        return deleted

    def scan_summaries(
        self,
        *,
        priority_cids: set[str] | None = None,
        previous_signatures: dict[str, tuple[Any, ...]] | None = None,
        check_all_locks: bool = False,
    ) -> AdapterScanBatch:
        roots, ide_migrated = discover_app_data_roots(
            self.config.gemini_dir, self.config.app_data_dirs
        )
        procs = list_backend_processes()
        backend_summary = summarize_backend_liveness(procs)
        proj_map = load_project_workspace_map(self.config.gemini_dir)
        priority_cids = priority_cids or set()
        previous_signatures = previous_signatures or {}

        candidates_by_cid: dict[str, tuple[tuple[Any, ...], ConversationSummaryCandidate]] = {}
        db_errors: list[tuple[str, str, str]] = []

        for root in roots:
            res = read_conversation_summaries(
                root.summaries_db,
                limit=300,
                default_app_data_dir=root.name,
            )
            if not res.ok:
                if res.error_kind != "missing":
                    db_errors.append((root.name, res.error_kind or "error", res.error_message or ""))
                continue

            for row in res.data or []:
                app_dir_name = row.app_data_dir or root.name
                raw_uri = row.workspace_uris[0] if row.workspace_uris else ""
                norm_uri = normalize_workspace_uri(raw_uri)
                ws_name = extract_workspace_name(norm_uri) if norm_uri else ""

                if (not norm_uri or ws_name == "unknown") and row.project_id and row.project_id in proj_map:
                    pname, puri = proj_map[row.project_id]
                    if not norm_uri and puri:
                        norm_uri = puri
                    if (not ws_name or ws_name == "unknown") and pname:
                        ws_name = pname
                if not ws_name:
                    ws_name = "unknown"

                is_active_row = (
                    (row.status != "" and row.status != "CASCADE_RUN_STATUS_IDLE")
                    or row.not_fully_idle
                )
                owner_match = 1 if app_dir_name == root.name else 0
                has_local_db = 1 if root.conversation_db(row.conversation_id).exists() else 0
                rank = (
                    1 if is_active_row else 0,
                    owner_match,
                    has_local_db,
                    row.step_count,
                    row.last_modified_time,
                )
                existing_entry = candidates_by_cid.get(row.conversation_id)
                if existing_entry is not None and existing_entry[0] >= rank:
                    continue

                sig = (
                    root.name,
                    row.step_count,
                    row.last_modified_time,
                    row.status,
                    row.not_fully_idle,
                    row.killed,
                )
                is_priority = row.conversation_id in priority_cids
                sig_changed = previous_signatures.get(row.conversation_id) != sig

                if check_all_locks or is_active_row or is_priority or sig_changed:
                    lock_state = check_presence_lock(root.presence_lock(row.conversation_id))
                else:
                    lock_state = "skipped"

                platform = infer_agent_platform(
                    app_dir_name,
                    source=row.source,
                    procs=procs,
                )

                title = row.title.strip()
                if not title:
                    title = ""

                cand = ConversationSummaryCandidate(
                    root=root,
                    summary=row,
                    workspace_uri=norm_uri,
                    workspace_name=ws_name,
                    agent_platform=platform,
                    presence_lock=lock_state,
                    title=title,
                )
                candidates_by_cid[row.conversation_id] = (rank, cand)

        candidates = [entry[1] for entry in candidates_by_cid.values()]

        return AdapterScanBatch(
            roots=roots,
            ide_migration_present=ide_migrated,
            processes=procs,
            backend_summary=backend_summary,
            candidates=candidates,
            db_errors=db_errors,
        )

    def read_conversation_details(
        self,
        root: AppDataRoot,
        cid: str,
        *,
        transcript_checkpoint: TranscriptCheckpoint | None = None,
        fetch_truncated_preview: bool = False,
        read_annotation: bool = False,
    ) -> ConversationDetailSnapshot:
        conv_db_res = read_conversation_db(root.conversation_db(cid))
        transcript_res = read_incremental_transcript(
            root.transcript_path(cid),
            checkpoint=transcript_checkpoint,
            full_transcript_path=root.transcript_full_path(cid),
            brain_dir=root.brain_dir(cid),
            chunks_dir=root.transcript_chunks_dir(cid),
            max_preview_len=self.config.max_preview_len,
            fetch_truncated_preview=fetch_truncated_preview,
        )
        ann_title = read_annotation_title(root.annotation_file(cid)) if read_annotation else None
        return ConversationDetailSnapshot(
            conv_db_result=conv_db_res,
            transcript_result=transcript_res,
            annotation_title=ann_title,
        )

    def resolve_root_for_app_dir(self, app_data_dir: str) -> AppDataRoot:
        name = (app_data_dir or "antigravity").strip() or "antigravity"
        return AppDataRoot(name=name, path=self.config.gemini_dir / name)

    def infer_platform_from_hook(self, record: dict[str, Any]) -> tuple[AgentPlatform, str]:
        env_meta = record.get("env_meta") if isinstance(record.get("env_meta"), dict) else {}
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        app_dir = str(env_meta.get("ANTIGRAVITY_APP_DATA_DIR") or "")
        if not app_dir:
            tpath = str(payload.get("transcriptPath") or payload.get("artifactDirectoryPath") or "")
            lower_t = tpath.lower()
            if "antigravity-cli" in lower_t:
                app_dir = "antigravity-cli"
            elif "antigravity-ide" in lower_t:
                app_dir = "antigravity-ide"
            else:
                app_dir = "antigravity"
        platform = infer_agent_platform(app_dir, env_meta=env_meta)
        return platform, app_dir
