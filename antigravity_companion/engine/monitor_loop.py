"""Layer B monitoring loop: watchdog + UDP wakeup, selective polling, EventSink, and CLI diagnostic mode."""

from __future__ import annotations

import argparse
from pathlib import Path
import socket
import sys
import threading
import time
from typing import Any

from antigravity_companion.adapter.antigravity_adapter import (
    AdapterScanBatch,
    AntigravityAdapter,
    ConversationDetailSnapshot,
    ConversationSummaryCandidate,
)
from antigravity_companion.adapter.paths import AppDataRoot
from antigravity_companion.config import CompanionConfig, load_config
from antigravity_companion.engine.state_machine import ReconciliationOutcome, StateMachine
from antigravity_companion.models import (
    ACTIVE_STATES,
    CompatibilityReport,
    ConversationState,
    EventSink,
    NormalizedEvent,
    TrackedConversation,
)
from antigravity_companion.storage.db import CompanionStore


class _WakeupHandler:
    """Watchdog event handler bridge that sets a threading.Event on relevant filesystem activity."""

    _ALLOWED_EVENT_TYPES = frozenset({"created", "modified", "moved"})
    _IGNORED_SUFFIXES = ("-shm", ".tmp", ".bak")
    _RELEVANT_SUFFIXES = (".json", ".db", "-wal", ".jsonl", ".lock")

    def __init__(self, wake_event: threading.Event) -> None:
        self._wake_event = wake_event

    def dispatch(self, event: Any) -> None:
        if getattr(event, "is_directory", False):
            return

        event_type = str(getattr(event, "event_type", "") or "").lower()
        if event_type not in self._ALLOWED_EVENT_TYPES:
            return

        raw_path = getattr(event, "dest_path", None) if event_type == "moved" else None
        if not raw_path:
            raw_path = getattr(event, "src_path", None)
        if not raw_path:
            return

        if isinstance(raw_path, bytes):
            raw_path = raw_path.decode("utf-8", errors="ignore")

        name = Path(str(raw_path)).name.lower()
        if not name or name.endswith(self._IGNORED_SUFFIXES):
            return

        if name.endswith(self._RELEVANT_SUFFIXES):
            self._wake_event.set()


class MonitorLoop:
    """Coordinates AntigravityAdapter, StateMachine, CompanionStore, and EventSinks."""

    def __init__(
        self,
        config: CompanionConfig,
        store: CompanionStore,
        *,
        adapter: AntigravityAdapter | None = None,
        state_machine: StateMachine | None = None,
        sinks: list[EventSink] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.adapter = adapter or AntigravityAdapter(config)
        self.state_machine = state_machine or StateMachine(
            approval_stall_sec=config.approval_stall_sec
        )
        self._sinks: list[EventSink] = list(sinks or [])
        self._prev_signatures: dict[str, tuple[Any, ...]] = {}
        self._first_scan = True
        self._cycle_count = 0
        self._last_compat_status: str | None = None
        self._last_compat_report: CompatibilityReport | None = None
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._udp_sock: socket.socket | None = None
        self._observer: Any = None

        # Restore previously persisted conversation states on startup
        persisted = self.store.list_conversations(include_baseline=True, limit=500)
        if persisted:
            self.state_machine.restore_conversations(persisted)

    @property
    def last_compatibility_report(self) -> CompatibilityReport | None:
        return self._last_compat_report

    def add_sink(self, sink: EventSink) -> None:
        if sink not in self._sinks:
            self._sinks.append(sink)

    def remove_sink(self, sink: EventSink) -> None:
        if sink in self._sinks:
            self._sinks.remove(sink)

    def check_compatibility(self, *, notify_if_unhealthy: bool = True) -> CompatibilityReport:
        report = self.adapter.check_compatibility()
        self._last_compat_report = report
        if notify_if_unhealthy and (
            report.overall_status != "compatible"
            and report.overall_status != self._last_compat_status
        ):
            self._emit_health_warning(report)
        self._last_compat_status = report.overall_status
        return report

    def run_once(self) -> list[ReconciliationOutcome]:
        """Execute a single monitoring reconciliation cycle."""
        self._cycle_count += 1
        if self._first_scan and self._last_compat_report is None:
            self.check_compatibility(notify_if_unhealthy=True)

        outcomes: list[ReconciliationOutcome] = []

        # 1. Read pending spool files (not deleted until SQLite commit succeeds)
        spool_items = self.adapter.read_spool_items(limit=500)
        valid_hooks = [item for item in spool_items if not item.corrupt and item.record is not None]
        corrupt_paths = [item.path for item in spool_items if item.corrupt]

        hook_cids: set[str] = set()
        hook_app_dirs: dict[str, str] = {}
        for item in valid_hooks:
            rec = item.record or {}
            cid = str(rec.get("conversation_id") or "").strip()
            if cid:
                hook_cids.add(cid)
                _, app_dir = self.adapter.infer_platform_from_hook(rec)
                hook_app_dirs[cid] = app_dir

        active_tracked_cids = {
            cid
            for cid, ctx in self.state_machine.contexts.items()
            if ctx.conversation.state in ACTIVE_STATES
        }

        # 2. Scan conversation_summaries.db across active roots
        priority_cids = hook_cids | active_tracked_cids
        batch = self.adapter.scan_summaries(
            priority_cids=priority_cids,
            previous_signatures=self._prev_signatures,
            check_all_locks=self._first_scan,
        )

        candidate_by_cid: dict[str, ConversationSummaryCandidate] = {
            c.summary.conversation_id: c for c in batch.candidates
        }

        # 3. Pre-load transcript metadata (e.g. update_steps checklist) for hook-triggered cids
        preloaded_details: dict[str, ConversationDetailSnapshot] = {}
        for cid in hook_cids:
            cand = candidate_by_cid.get(cid)
            root = cand.root if cand else self.adapter.resolve_root_for_app_dir(hook_app_dirs.get(cid, "antigravity"))
            details = self._read_and_checkpoint_details(root, cid, read_annotation=False)
            preloaded_details[cid] = details
            tr = details.transcript_result
            if tr.exists:
                self.state_machine.preload_transcript_metadata(
                    cid,
                    checklist=tr.checklist,
                    model_name=tr.checkpoint.last_model,
                    step_count=(
                        details.conv_db_result.data.total_steps
                        if details.conv_db_result.ok and details.conv_db_result.data
                        else None
                    ),
                )

        # 4. Process hooks in order, commit to SQLite, then delete consumed spool files
        consumed_paths: list[Path] = list(corrupt_paths)
        for item in valid_hooks:
            rec = item.record or {}
            platform, app_dir = self.adapter.infer_platform_from_hook(rec)
            outcome = self.state_machine.process_hook_record(
                rec,
                agent_platform=platform,
                app_data_dir=app_dir,
            )
            if outcome is not None:
                hook_event = str(
                    rec.get("hook_event")
                    or (rec.get("payload") or {}).get("hookEventName")
                    or ""
                )
                cid = outcome.conversation.conversation_id
                if hook_event == "Stop" and cid in candidate_by_cid:
                    cand = candidate_by_cid[cid]
                    details = preloaded_details.get(cid)
                    conv_db = (
                        details.conv_db_result.data
                        if (details and details.conv_db_result.ok)
                        else None
                    )
                    db_tail_status = (
                        conv_db.tail_steps[-1].status
                        if (conv_db and conv_db.tail_steps)
                        else None
                    )
                    st = outcome.conversation.state
                    contradicted_by_db = bool(
                        ((cand.summary.killed or db_tail_status == 6) and st != ConversationState.CANCELLED)
                        or (db_tail_status == 7 and st != ConversationState.ERROR)
                        or (
                            cand.summary.status == "CASCADE_RUN_STATUS_IDLE"
                            and cand.summary.not_fully_idle
                            and st
                            not in (
                                ConversationState.BACKGROUND_TASK_RUNNING,
                                ConversationState.CANCELLED,
                                ConversationState.ERROR,
                            )
                        )
                    )
                    if contradicted_by_db:
                        outcome.suppress_notifications = True
                self._commit_and_dispatch(outcome)
                outcomes.append(outcome)
            consumed_paths.append(item.path)

        if consumed_paths:
            self.adapter.ack_spool_files(consumed_paths)

        # 5. Selective polling of DB + transcript for active/priority/changed conversations
        is_startup = self._first_scan
        small_fixture_startup = is_startup and len(batch.candidates) <= 25
        next_signatures: dict[str, tuple[Any, ...]] = {}

        for cand in batch.candidates:
            cid = cand.summary.conversation_id
            sig = cand.signature
            next_signatures[cid] = sig

            needs_detail = (
                cand.summary.status != "CASCADE_RUN_STATUS_IDLE"
                or cand.summary.not_fully_idle
                or cand.presence_lock == "locked"
                or cid in priority_cids
                or self._prev_signatures.get(cid) != sig
                or small_fixture_startup
            )

            details: ConversationDetailSnapshot | None = None
            if needs_detail:
                if cid in preloaded_details:
                    details = preloaded_details[cid]
                else:
                    details = self._read_and_checkpoint_details(
                        cand.root,
                        cid,
                        read_annotation=(not cand.title),
                    )

            outcome = self.state_machine.reconcile_candidate(
                cand,
                details,
                batch,
                is_startup_baseline=is_startup,
            )
            self._commit_and_dispatch(outcome)
            outcomes.append(outcome)

        self._prev_signatures = next_signatures
        self._first_scan = False

        # 6. Check for schema/corrupt DB errors reported during scan
        if any(kind in ("schema_incompatible", "corrupt") for _, kind, _ in batch.db_errors):
            self.check_compatibility(notify_if_unhealthy=True)

        # 7. Periodic bounded retention pruning
        if self._cycle_count % 300 == 0:
            self.store.prune_old_records(
                retention_days=self.config.retention_days,
                max_events=self.config.max_events,
                max_notifications=self.config.max_notifications,
            )

        return outcomes

    def _read_and_checkpoint_details(
        self,
        root: AppDataRoot,
        cid: str,
        *,
        read_annotation: bool = False,
    ) -> ConversationDetailSnapshot:
        cp = self.store.get_transcript_checkpoint(root.name, cid)
        details = self.adapter.read_conversation_details(
            root,
            cid,
            transcript_checkpoint=cp,
            read_annotation=read_annotation,
        )
        tr = details.transcript_result
        if tr.exists and (tr.new_steps or tr.restarted_read or cp is None):
            self.store.set_transcript_checkpoint(root.name, cid, tr.checkpoint)
        return details

    def _commit_and_dispatch(self, outcome: ReconciliationOutcome) -> None:
        inserted_events: list[NormalizedEvent] = []
        for ev in outcome.events:
            if self.store.insert_event(ev):
                inserted_events.append(ev)

        self.store.upsert_conversation(outcome.conversation)

        if outcome.suppress_notifications:
            return

        for ev in inserted_events:
            self._emit_event(ev, outcome.conversation)

        if outcome.state_changed and inserted_events:
            self._emit_state_change(outcome.previous, outcome.conversation, inserted_events[-1])
        elif outcome.state_changed and not outcome.events:
            # e.g. startup live-running discovery without hook
            pass

    def _emit_event(self, event: NormalizedEvent, conv: TrackedConversation) -> None:
        for sink in list(self._sinks):
            try:
                sink.on_event(event, conv)
            except Exception:
                pass

    def _emit_state_change(
        self,
        previous: TrackedConversation | None,
        current: TrackedConversation,
        event: NormalizedEvent,
    ) -> None:
        for sink in list(self._sinks):
            try:
                sink.on_state_change(previous, current, event)
            except Exception:
                pass

    def _emit_health_warning(self, report: CompatibilityReport) -> None:
        for sink in list(self._sinks):
            try:
                sink.on_health_warning(report)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Wakeup Listeners (UDP + Watchdog) & Continuous Loop
    # ------------------------------------------------------------------

    def _start_wakeups(self) -> None:
        self.config.ensure_data_dirs()
        if self.config.wakeup_port > 0:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.bind(("127.0.0.1", self.config.wakeup_port))
                sock.setblocking(False)
                self._udp_sock = sock
            except OSError:
                self._udp_sock = None

        try:
            from watchdog.observers import Observer

            observer = Observer()
            handler = _WakeupHandler(self._wake_event)
            if self.config.spool_dir.exists():
                observer.schedule(handler, str(self.config.spool_dir), recursive=False)
            for name in self.config.app_data_dirs:
                app_dir = self.config.gemini_dir / name
                if app_dir.exists():
                    observer.schedule(handler, str(app_dir), recursive=False)
            observer.daemon = True
            observer.start()
            self._observer = observer
        except Exception:
            self._observer = None

    def _drain_udp_wakeup(self) -> bool:
        if self._udp_sock is None:
            return False
        woke = False
        while True:
            try:
                self._udp_sock.recvfrom(1024)
                woke = True
            except BlockingIOError:
                break
            except OSError:
                break
        return woke

    def request_stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def close(self) -> None:
        self.request_stop()
        if self._observer is not None:
            try:
                self._observer.stop()
                self._observer.join(timeout=2.0)
            except Exception:
                pass
            self._observer = None
        if self._udp_sock is not None:
            try:
                self._udp_sock.close()
            except OSError:
                pass
            self._udp_sock = None

    def run_forever(
        self,
        *,
        duration_sec: float = 0.0,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._stop_event.clear()
        self._start_wakeups()
        start = time.monotonic()
        try:
            while not self._stop_event.is_set():
                if stop_event is not None and stop_event.is_set():
                    break
                self.run_once()
                if duration_sec > 0 and (time.monotonic() - start) >= duration_sec:
                    break
                # Poll UDP socket briefly or wait on watchdog/stop event
                deadline = time.monotonic() + self.config.poll_interval_sec
                while time.monotonic() < deadline:
                    if self._stop_event.is_set() or (stop_event is not None and stop_event.is_set()):
                        break
                    if self._drain_udp_wakeup() or self._wake_event.is_set():
                        self._wake_event.clear()
                        break
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        finally:
            self.close()


class _TerminalDiagnosticSink:
    """Simple terminal observer used when running monitor_loop directly."""

    def on_event(self, event: NormalizedEvent, conversation: TrackedConversation) -> None:
        print(
            f"[EVENT] {event.occurred_at} cid={conversation.conversation_id[:8]} "
            f"ws={conversation.workspace_name} type={event.event_type} "
            f"state={conversation.state.value}({conversation.state_confidence.value})",
            flush=True,
        )

    def on_state_change(
        self,
        previous: TrackedConversation | None,
        current: TrackedConversation,
        event: NormalizedEvent,
    ) -> None:
        prev_s = previous.state.value if previous else "NONE"
        print(
            f"[TRANSITION] cid={current.conversation_id[:8]} {prev_s} -> {current.state.value} "
            f"[{current.state_confidence.value}] reason={current.state_reason}",
            flush=True,
        )

    def on_health_warning(self, report: CompatibilityReport) -> None:
        print(
            f"[HEALTH:{report.overall_status.upper()}] warnings={report.schema_warnings} "
            f"unsupported={report.unsupported_reasons}",
            flush=True,
        )


def _print_diagnostic_summary(loop: MonitorLoop) -> None:
    report = loop.last_compatibility_report or loop.check_compatibility(notify_if_unhealthy=False)
    print(f"Compatibility: {report.overall_status}")
    for s in report.surfaces:
        print(f"  - {s.surface_name}: status={s.status} installed={s.installed} version={s.version}")
    if report.schema_warnings:
        print(f"  Warnings: {report.schema_warnings}")
    if report.unsupported_reasons:
        print(f"  Unsupported: {report.unsupported_reasons}")

    convs = loop.store.list_conversations(include_baseline=True, limit=50)
    active = [c for c in convs if c.state in ACTIVE_STATES]
    print(f"Tracked conversations: {len(convs)} (active: {len(active)})")
    for c in convs[:20]:
        chk = ""
        if c.checklist_counts:
            chk = f" checklist={c.checklist_counts.done}/{c.checklist_counts.total}"
        base = " [baseline]" if c.is_historical_baseline else ""
        print(
            f"  {c.conversation_id[:8]} | {c.state.value:<24} | {c.state_confidence.value:<9} | "
            f"{c.workspace_name:<18} | {c.agent_platform.value}{chk}{base} | {c.state_reason}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Antigravity Companion M1 MonitorLoop diagnostic runner")
    parser.add_argument("--config", default=None, help="Optional config.json path")
    parser.add_argument("--once", action="store_true", help="Run a single reconciliation scan and exit")
    parser.add_argument("--duration", type=float, default=0.0, help="Watch duration in seconds (0=forever)")
    parser.add_argument("--interval", type=float, default=None, help="Override poll interval seconds")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    if args.interval is not None:
        cfg.poll_interval_sec = args.interval
    cfg.ensure_data_dirs()

    with CompanionStore(cfg.db_path) as store:
        sink = _TerminalDiagnosticSink()
        loop = MonitorLoop(cfg, store, sinks=[sink])
        if args.once:
            loop.run_once()
            _print_diagnostic_summary(loop)
            return 0
        try:
            loop.run_forever(duration_sec=args.duration)
        except KeyboardInterrupt:
            loop.request_stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
