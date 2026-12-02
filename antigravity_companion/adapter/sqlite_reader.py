"""Read-only (?mode=ro) SQLite readers with bounded lock retry."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable, Generic, TypeVar
import urllib.parse

T = TypeVar("T")

STEP_TYPE_NAMES: dict[int, str] = {
    14: "USER_INPUT",
    15: "PLANNER_RESPONSE",
    101: "SYSTEM_MESSAGE",
    132: "GENERIC",
}

STEP_STATUS_NAMES: dict[int, str] = {
    1: "PENDING",
    2: "RUNNING",
    3: "DONE",
    6: "CANCELLED",
    7: "ERROR",
}

REQUIRED_SUMMARY_COLUMNS = frozenset(
    {
        "conversation_id",
        "status",
        "not_fully_idle",
        "killed",
        "workspace_uris",
        "last_modified_time",
    }
)

OPTIONAL_SUMMARY_COLUMNS = (
    "title",
    "step_count",
    "parent_conversation_id",
    "nesting_depth",
    "project_id",
    "last_user_input_time",
    "app_data_dir",
    "source",
)

REQUIRED_STEPS_COLUMNS = frozenset({"idx", "step_type", "status"})
OPTIONAL_STEPS_COLUMNS = (
    "error_details",
    "permissions",
    "task_details",
    "render_info",
    "has_subtrajectory",
)


@dataclass(slots=True)
class AdapterReadResult(Generic[T]):
    ok: bool
    data: T | None = None
    error_kind: str | None = None  # None | "missing" | "locked" | "corrupt" | "schema_incompatible" | "error"
    error_message: str | None = None


@dataclass(slots=True)
class SummaryRow:
    conversation_id: str
    status: str
    not_fully_idle: bool
    killed: bool
    workspace_uris: list[str]
    last_modified_time: str
    title: str = ""
    step_count: int = 0
    parent_conversation_id: str | None = None
    nesting_depth: int = 0
    project_id: str | None = None
    last_user_input_time: str | None = None
    app_data_dir: str = ""
    source: str | None = None


@dataclass(slots=True)
class StepRow:
    idx: int
    step_type: int
    status: int
    step_type_name: str
    status_name: str
    has_error_details: bool = False
    has_permissions_blob: bool = False
    has_task_details: bool = False
    has_render_info: bool = False
    has_subtrajectory: bool = False


@dataclass(slots=True)
class ConversationDbSnapshot:
    total_steps: int
    active_steps: list[StepRow] = field(default_factory=list)
    tail_steps: list[StepRow] = field(default_factory=list)


def open_sqlite_ro(db_path: Path, timeout: float = 0.5) -> sqlite3.Connection:
    resolved = db_path.resolve()
    quoted = urllib.parse.quote(str(resolved), safe=":/\\")
    uri = f"file:{quoted}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=timeout)


def _classify_sqlite_error(exc: Exception) -> str:
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        return "locked"
    if "malformed" in msg or "corrupt" in msg or "not a database" in msg:
        return "corrupt"
    if "no such table" in msg or "no such column" in msg:
        return "schema_incompatible"
    return "error"


def retry_on_locked(
    fn: Callable[[], T],
    *,
    max_attempts: int = 4,
    base_delay: float = 0.05,
) -> AdapterReadResult[T]:
    last_exc: Exception | None = None
    last_kind = "error"
    for attempt in range(max_attempts):
        try:
            return AdapterReadResult(ok=True, data=fn())
        except sqlite3.OperationalError as exc:
            last_exc = exc
            kind = _classify_sqlite_error(exc)
            last_kind = kind
            is_transient = kind == "locked" or "database is malformed" in str(exc).lower()
            if is_transient and attempt < max_attempts - 1:
                time.sleep(base_delay * (2**attempt))
                continue
            return AdapterReadResult(ok=False, error_kind=kind, error_message=str(exc))
        except sqlite3.DatabaseError as exc:
            last_exc = exc
            kind = _classify_sqlite_error(exc)
            if kind == "corrupt" and attempt < max_attempts - 1:
                time.sleep(base_delay * (2**attempt))
                continue
            return AdapterReadResult(ok=False, error_kind=kind, error_message=str(exc))
        except Exception as exc:
            return AdapterReadResult(ok=False, error_kind="error", error_message=str(exc))
    return AdapterReadResult(
        ok=False,
        error_kind=last_kind,
        error_message=str(last_exc) if last_exc else "unknown sqlite error",
    )


def get_table_columns(db_path: Path, table_name: str) -> AdapterReadResult[set[str]]:
    if not db_path.exists():
        return AdapterReadResult(ok=False, error_kind="missing", error_message=f"Missing DB: {db_path.name}")

    def _op() -> set[str]:
        conn = open_sqlite_ro(db_path)
        try:
            rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
            return {str(r[1]) for r in rows}
        finally:
            conn.close()

    return retry_on_locked(_op)


def _parse_workspace_uris(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            import json

            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if x]
        except Exception:
            pass
        return [text]
    return []


def read_conversation_summaries(
    db_path: Path,
    *,
    limit: int = 200,
    default_app_data_dir: str = "",
) -> AdapterReadResult[list[SummaryRow]]:
    if not db_path.exists():
        return AdapterReadResult(ok=False, error_kind="missing", error_message="conversation_summaries.db missing")

    def _op() -> list[SummaryRow]:
        conn = open_sqlite_ro(db_path)
        try:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
            if not cols:
                raise sqlite3.OperationalError("no such table: conversation_summaries")
            missing = REQUIRED_SUMMARY_COLUMNS - cols
            if missing:
                raise sqlite3.OperationalError(
                    f"no such column: missing required columns {sorted(missing)}"
                )

            selected = list(sorted(REQUIRED_SUMMARY_COLUMNS))
            present_opt = [c for c in OPTIONAL_SUMMARY_COLUMNS if c in cols]
            selected.extend(present_opt)

            sql = (
                f"SELECT {', '.join(selected)} FROM conversation_summaries "
                "ORDER BY (CASE WHEN (status != '' AND status != 'CASCADE_RUN_STATUS_IDLE') OR not_fully_idle = 1 "
                "THEN 0 ELSE 1 END) ASC, last_modified_time DESC LIMIT ?"
            )
            raw_rows = conn.execute(sql, (limit,)).fetchall()
            idx_map = {col: i for i, col in enumerate(selected)}
            out: list[SummaryRow] = []
            for row in raw_rows:
                def _val(col: str, default: Any = None) -> Any:
                    pos = idx_map.get(col)
                    return row[pos] if pos is not None else default

                out.append(
                    SummaryRow(
                        conversation_id=str(_val("conversation_id") or ""),
                        status=str(_val("status") or ""),
                        not_fully_idle=bool(_val("not_fully_idle", 0)),
                        killed=bool(_val("killed", 0)),
                        workspace_uris=_parse_workspace_uris(_val("workspace_uris")),
                        last_modified_time=str(_val("last_modified_time") or ""),
                        title=str(_val("title") or ""),
                        step_count=int(_val("step_count") or 0),
                        parent_conversation_id=(
                            str(_val("parent_conversation_id")) if _val("parent_conversation_id") else None
                        ),
                        nesting_depth=int(_val("nesting_depth") or 0),
                        project_id=str(_val("project_id")) if _val("project_id") else None,
                        last_user_input_time=(
                            str(_val("last_user_input_time")) if _val("last_user_input_time") else None
                        ),
                        app_data_dir=str(_val("app_data_dir") or default_app_data_dir),
                        source=str(_val("source")) if _val("source") else None,
                    )
                )
            return out
        finally:
            conn.close()

    return retry_on_locked(_op)


def read_conversation_db(
    db_path: Path,
    *,
    tail_limit: int = 8,
) -> AdapterReadResult[ConversationDbSnapshot]:
    if not db_path.exists():
        return AdapterReadResult(ok=False, error_kind="missing", error_message=f"Missing {db_path.name}")

    def _op() -> ConversationDbSnapshot:
        conn = open_sqlite_ro(db_path)
        try:
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(steps)").fetchall()}
            if not cols:
                raise sqlite3.OperationalError("no such table: steps")
            missing = REQUIRED_STEPS_COLUMNS - cols
            if missing:
                raise sqlite3.OperationalError(
                    f"no such column: missing required steps columns {sorted(missing)}"
                )

            total_steps = int(conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0])

            err_expr = "error_details IS NOT NULL" if "error_details" in cols else "0"
            perm_expr = "permissions IS NOT NULL" if "permissions" in cols else "0"
            task_expr = "task_details IS NOT NULL" if "task_details" in cols else "0"
            render_expr = "render_info IS NOT NULL" if "render_info" in cols else "0"
            sub_expr = "has_subtrajectory" if "has_subtrajectory" in cols else "0"

            select_cols = (
                f"idx, step_type, status, {err_expr}, {perm_expr}, {task_expr}, {render_expr}, {sub_expr}"
            )

            active_raw = conn.execute(
                f"SELECT {select_cols} FROM steps WHERE status NOT IN (3, 6, 7) ORDER BY idx ASC"
            ).fetchall()

            tail_raw = conn.execute(
                f"SELECT {select_cols} FROM steps ORDER BY idx DESC LIMIT ?",
                (tail_limit,),
            ).fetchall()

            def _to_step(r: tuple[Any, ...]) -> StepRow:
                st = int(r[1])
                ss = int(r[2])
                return StepRow(
                    idx=int(r[0]),
                    step_type=st,
                    status=ss,
                    step_type_name=STEP_TYPE_NAMES.get(st, f"STEP_{st}"),
                    status_name=STEP_STATUS_NAMES.get(ss, f"STATUS_{ss}"),
                    has_error_details=bool(r[3]),
                    has_permissions_blob=bool(r[4]),
                    has_task_details=bool(r[5]),
                    has_render_info=bool(r[6]),
                    has_subtrajectory=bool(r[7]),
                )

            return ConversationDbSnapshot(
                total_steps=total_steps,
                active_steps=[_to_step(r) for r in active_raw],
                tail_steps=[_to_step(r) for r in reversed(tail_raw)],
            )
        finally:
            conn.close()

    return retry_on_locked(_op)
