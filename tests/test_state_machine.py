"""Tests for Layer B StateMachine & MonitorLoop (Scenarios 1-11, 14-15, 17-18, 23)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest import mock

from antigravity_companion.adapter.hook_handler import write_spool_record
from antigravity_companion.config import CompanionConfig
from antigravity_companion.engine.monitor_loop import MonitorLoop, _WakeupHandler
from antigravity_companion.engine.state_machine import StateMachine
from antigravity_companion.models import (
    AgentPlatform,
    CompatibilityReport,
    ConversationState,
    NormalizedEvent,
    StateConfidence,
    TrackedConversation,
)
from antigravity_companion.storage.db import CompanionStore
from tests.fixtures.builders import (
    create_conversation_db,
    create_summaries_db,
    make_hook_payload,
    write_transcript_jsonl,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[tuple[NormalizedEvent, TrackedConversation]] = []
        self.transitions: list[tuple[TrackedConversation | None, TrackedConversation, NormalizedEvent]] = []
        self.warnings: list[CompatibilityReport] = []

    def on_event(self, event: NormalizedEvent, conversation: TrackedConversation) -> None:
        self.events.append((event, TrackedConversation.from_dict(conversation.to_dict())))

    def on_state_change(
        self,
        previous: TrackedConversation | None,
        current: TrackedConversation,
        event: NormalizedEvent,
    ) -> None:
        prev_copy = TrackedConversation.from_dict(previous.to_dict()) if previous else None
        self.transitions.append((prev_copy, TrackedConversation.from_dict(current.to_dict()), event))

    def on_health_warning(self, report: CompatibilityReport) -> None:
        self.warnings.append(report)


def test_scenario_1_normal_response_completion() -> None:
    sm = StateMachine()
    cid = "cid-s1"
    for ev_name in ("SessionStart", "PreInvocation", "PostInvocation", "Stop"):
        rec = make_hook_payload(ev_name, cid, fully_idle=True, termination_reason="NO_TOOL_CALL")
        out = sm.process_hook_record(rec, agent_platform=AgentPlatform.ANTIGRAVITY_CLI)
        assert out is not None

    ctx = sm.contexts[cid]
    assert ctx.conversation.state == ConversationState.RESPONSE_COMPLETED
    assert ctx.conversation.state_confidence == StateConfidence.CONFIRMED
    assert ctx.conversation.latest_event_type == "response_completed"


def test_scenario_2_multi_step_checklist_complete_vs_incomplete(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    sink = RecordingSink()

    # Case A: All checklist steps done -> TASK_COMPLETED
    cid_done = "cid-s2-done"
    write_transcript_jsonl(
        app_dir / "brain" / cid_done / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "model": "gemini-3.8-flash-low",
                "content": "All done.",
                "tool_calls": [
                    {
                        "name": "update_steps",
                        "args": {
                            "steps": [
                                {"status": "done", "title": "Step 1"},
                                {"status": "skipped", "title": "Step 2"},
                            ]
                        },
                    }
                ],
            },
        ],
    )
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {
                "conversation_id": cid_done,
                "status": "CASCADE_RUN_STATUS_IDLE",
                "not_fully_idle": 0,
                "step_count": 4,
            }
        ],
    )
    create_conversation_db(
        app_dir / "conversations" / f"{cid_done}.db",
        steps=[{"idx": 0, "step_type": 14, "status": 3}, {"idx": 1, "step_type": 15, "status": 3}],
    )

    loop = MonitorLoop(tmp_companion_config, companion_store, sinks=[sink])
    loop.run_once()  # Startup baseline pass (empty spool)

    write_spool_record(
        tmp_companion_config.spool_dir,
        make_hook_payload("PreInvocation", cid_done, initial_num_steps=1, invocation_num=0),
    )
    write_spool_record(
        tmp_companion_config.spool_dir,
        make_hook_payload("Stop", cid_done, fully_idle=True, termination_reason="NO_TOOL_CALL"),
    )
    loop.run_once()

    conv_done = companion_store.get_conversation(cid_done)
    assert conv_done is not None
    assert conv_done.state == ConversationState.TASK_COMPLETED
    assert conv_done.checklist_counts is not None
    assert conv_done.checklist_counts.is_all_finished is True
    # Spool files deleted after SQLite commit
    assert list(tmp_companion_config.spool_dir.glob("*.json")) == []

    # Case B: Incomplete checklist -> RESPONSE_COMPLETED (NOT TASK_COMPLETED!)
    cid_inc = "cid-s2-inc"
    write_transcript_jsonl(
        app_dir / "brain" / cid_inc / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "content": "Step 1 complete, step 2 pending.",
                "tool_calls": [
                    {
                        "name": "update_steps",
                        "args": {
                            "steps": [
                                {"status": "done", "title": "Step 1"},
                                {"status": "pending", "title": "Step 2"},
                            ]
                        },
                    }
                ],
            }
        ],
    )
    write_spool_record(
        tmp_companion_config.spool_dir,
        make_hook_payload("PreInvocation", cid_inc, initial_num_steps=1, invocation_num=0),
    )
    write_spool_record(
        tmp_companion_config.spool_dir,
        make_hook_payload("Stop", cid_inc, fully_idle=True, termination_reason="NO_TOOL_CALL"),
    )
    loop.run_once()

    conv_inc = companion_store.get_conversation(cid_inc)
    assert conv_inc is not None
    assert conv_inc.state == ConversationState.RESPONSE_COMPLETED
    stop_events = [e for e, _ in sink.events if e.conversation_id == cid_inc and e.event_type == "response_completed"]
    assert stop_events and stop_events[-1].payload_summary.get("checklist_incomplete") is True


def test_scenario_3_background_task_dual_stop() -> None:
    """75924622 dual-Stop model: Stop(fullyIdle=False) -> BACKGROUND_TASK_RUNNING -> PostToolUse -> Stop(fullyIdle=True) -> TASK_COMPLETED."""
    sm = StateMachine()
    cid = "cid-s3"

    sm.process_hook_record(make_hook_payload("SessionStart", cid))
    sm.process_hook_record(make_hook_payload("PreInvocation", cid, initial_num_steps=1, invocation_num=0))
    sm.process_hook_record(
        make_hook_payload("PreToolUse", cid, step_idx=2, tool_name="run_command")
    )
    sm.process_hook_record(make_hook_payload("PostInvocation", cid, initial_num_steps=1, invocation_num=0))

    # First Stop with fullyIdle=False MUST NOT complete task
    out_bg = sm.process_hook_record(
        make_hook_payload("Stop", cid, execution_num=0, fully_idle=False, termination_reason="NO_TOOL_CALL")
    )
    assert out_bg is not None
    assert out_bg.conversation.state == ConversationState.BACKGROUND_TASK_RUNNING
    assert out_bg.conversation.background_task_status == "running"
    assert out_bg.events[-1].event_type == "response_completed"
    assert out_bg.events[-1].payload_summary["background_active"] is True
    bg_stop_id = out_bg.events[-1].event_id

    # Background command finishes -> PostToolUse -> automatic wakeup invocation -> final Stop
    out_post = sm.process_hook_record(
        make_hook_payload("PostToolUse", cid, step_idx=2, tool_name="run_command", error="")
    )
    assert out_post is not None
    assert out_post.conversation.state == ConversationState.BACKGROUND_TASK_RUNNING

    sm.process_hook_record(make_hook_payload("PreInvocation", cid, initial_num_steps=3, invocation_num=0))
    sm.process_hook_record(make_hook_payload("PostInvocation", cid, initial_num_steps=3, invocation_num=0))
    out_final = sm.process_hook_record(
        make_hook_payload("Stop", cid, execution_num=0, fully_idle=True, termination_reason="NO_TOOL_CALL")
    )
    assert out_final is not None
    assert out_final.conversation.state == ConversationState.TASK_COMPLETED
    assert out_final.conversation.background_task_status == "completed"
    assert out_final.events[-1].event_id != bg_stop_id


def test_scenario_4_5_6_waiting_states(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    loop = MonitorLoop(tmp_companion_config, companion_store)

    # Scenario 4: ask_question -> WAITING_FOR_USER_INPUT (confirmed)
    cid_q = "cid-q"
    write_transcript_jsonl(
        app_dir / "brain" / cid_q / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "tool_calls": [{"name": "ask_question", "args": {"question": "Proceed?"}}],
            }
        ],
    )
    create_conversation_db(
        app_dir / "conversations" / f"{cid_q}.db",
        steps=[{"idx": 0, "step_type": 14, "status": 3}, {"idx": 1, "step_type": 15, "status": 3}],
    )

    # Scenario 5a: permissions blob -> WAITING_FOR_APPROVAL (confirmed)
    cid_perm = "cid-perm"
    create_conversation_db(
        app_dir / "conversations" / f"{cid_perm}.db",
        steps=[{"idx": 2, "step_type": 132, "status": 2, "has_permissions_blob": True}],
    )

    # Scenario 5b: stalled tool step without PreToolUse -> WAITING_FOR_APPROVAL (uncertain)
    cid_stall = "cid-stall"
    create_conversation_db(
        app_dir / "conversations" / f"{cid_stall}.db",
        steps=[{"idx": 2, "step_type": 132, "status": 2, "has_permissions_blob": False}],
    )

    # Scenario 6: artifact review stall -> WAITING_FOR_ARTIFACT_REVIEW (uncertain)
    cid_art = "cid-art"
    write_transcript_jsonl(
        app_dir / "brain" / cid_art / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "tool_calls": [
                    {
                        "name": "write_to_file",
                        "args": {"ArtifactMetadata": {"Summary": "Plan", "UserFacing": True}},
                    }
                ],
            }
        ],
    )
    create_conversation_db(
        app_dir / "conversations" / f"{cid_art}.db",
        steps=[{"idx": 1, "step_type": 15, "status": 3}],
    )

    # First run with empty summaries to pass startup baseline
    loop.run_once()

    # Now populate summaries + presence locks
    for cid in (cid_q, cid_perm, cid_stall, cid_art):
        lock_p = app_dir / "presence" / f"{cid}.lock"
        lock_p.parent.mkdir(parents=True, exist_ok=True)
        lock_p.write_bytes(b"")

    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {"conversation_id": cid_q, "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2},
            {"conversation_id": cid_perm, "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 3},
            {"conversation_id": cid_stall, "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 3},
            {"conversation_id": cid_art, "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2},
        ],
    )

    with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"):
        loop.run_once()
        assert companion_store.get_conversation(cid_q).state == ConversationState.WAITING_FOR_USER_INPUT
        assert companion_store.get_conversation(cid_q).state_confidence == StateConfidence.CONFIRMED
        assert companion_store.get_conversation(cid_perm).state == ConversationState.WAITING_FOR_APPROVAL
        assert companion_store.get_conversation(cid_perm).state_confidence == StateConfidence.CONFIRMED
        assert companion_store.get_conversation(cid_stall).state == ConversationState.EXECUTING_TOOL

        # Advance monotonic clock past approval_stall_sec (15s) -> possible_attention_required
        for cid in (cid_stall, cid_art):
            loop.state_machine.contexts[cid].last_step_progress_monotonic -= 20.0
        loop.run_once()

        stalled_conv = companion_store.get_conversation(cid_stall)
        assert stalled_conv.state == ConversationState.WAITING_FOR_APPROVAL
        assert stalled_conv.state_confidence == StateConfidence.UNCERTAIN
        assert "possible_attention_required" in stalled_conv.state_reason

        art_conv = companion_store.get_conversation(cid_art)
        assert art_conv.state == ConversationState.WAITING_FOR_ARTIFACT_REVIEW
        assert art_conv.state_confidence == StateConfidence.UNCERTAIN


def test_scenario_7_8_9_cancellation_and_recoverable_vs_terminal_errors(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    sm = StateMachine()

    # Scenario 7a: Stop(USER_CANCELED)
    out_c = sm.process_hook_record(
        make_hook_payload("Stop", "cid-cancel-hook", termination_reason="USER_CANCELED")
    )
    assert out_c is not None
    assert out_c.conversation.state == ConversationState.CANCELLED
    assert out_c.conversation.state_confidence == StateConfidence.CONFIRMED

    # Scenario 8: Recoverable tool error followed by recovery & Stop(NO_TOOL_CALL)
    cid_rec = "cid-rec-err"
    sm.process_hook_record(make_hook_payload("SessionStart", cid_rec))
    sm.process_hook_record(make_hook_payload("PreInvocation", cid_rec, initial_num_steps=1, invocation_num=0))
    out_tool_err = sm.process_hook_record(
        make_hook_payload("PostToolUse", cid_rec, step_idx=2, tool_name="read_file", error="file does not exist")
    )
    assert out_tool_err is not None
    assert out_tool_err.conversation.state == ConversationState.RUNNING
    assert out_tool_err.events[-1].event_type == "tool_error_recoverable"
    assert out_tool_err.events[-1].payload_summary["severity"] == "recoverable"

    sm.process_hook_record(make_hook_payload("PreInvocation", cid_rec, initial_num_steps=3, invocation_num=1))
    out_rec_done = sm.process_hook_record(
        make_hook_payload("Stop", cid_rec, fully_idle=True, termination_reason="NO_TOOL_CALL")
    )
    assert out_rec_done is not None
    assert out_rec_done.conversation.state == ConversationState.RESPONSE_COMPLETED

    # Scenario 9a: Stop(ERROR)
    out_err = sm.process_hook_record(
        make_hook_payload("Stop", "cid-term-err", termination_reason="ERROR", error="command crashed")
    )
    assert out_err is not None
    assert out_err.conversation.state == ConversationState.ERROR
    assert out_err.conversation.state_confidence == StateConfidence.CONFIRMED

    # Scenario 7b & 9b via DB (c8259030 terminal error & a385c4f0 CTRL_BREAK_EVENT status=6)
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    loop = MonitorLoop(tmp_companion_config, companion_store)
    loop.run_once()

    create_conversation_db(
        app_dir / "conversations" / "cid-db-err.db",
        steps=[
            {"idx": 0, "step_type": 14, "status": 3},
            {"idx": 1, "step_type": 132, "status": 7, "has_error_details": True},
        ],
    )
    create_conversation_db(
        app_dir / "conversations" / "cid-db-cancel.db",
        steps=[
            {"idx": 0, "step_type": 14, "status": 3},
            {"idx": 1, "step_type": 132, "status": 6},
        ],
    )
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {"conversation_id": "cid-db-err", "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2},
            {"conversation_id": "cid-db-cancel", "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2},
        ],
    )
    loop.run_once()
    assert companion_store.get_conversation("cid-db-err").state == ConversationState.ERROR
    assert companion_store.get_conversation("cid-db-cancel").state == ConversationState.CANCELLED


def test_scenario_10_11_multi_conversation_and_workspace_isolation(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {
                "conversation_id": "cid-ws-a",
                "status": "CASCADE_RUN_STATUS_RUNNING",
                "not_fully_idle": 1,
                "workspace_uris": ["file:///d%3A/ws_a"],
                "step_count": 2,
            },
            {
                "conversation_id": "cid-ws-b",
                "status": "CASCADE_RUN_STATUS_RUNNING",
                "not_fully_idle": 1,
                "workspace_uris": ["file:///d:/ws_b"],
                "step_count": 2,
            },
        ],
    )
    loop = MonitorLoop(tmp_companion_config, companion_store)
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
         mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
        loop.run_once()

    # Interleaved hook for cid-ws-a ONLY must NOT mutate cid-ws-b
    write_spool_record(
        tmp_companion_config.spool_dir,
        make_hook_payload("Stop", "cid-ws-a", workspace_path=r"D:\ws_a", fully_idle=True),
    )
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
         mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
        loop.run_once()

    ca = companion_store.get_conversation("cid-ws-a")
    cb = companion_store.get_conversation("cid-ws-b")
    assert ca.workspace_name == "ws_a"
    assert ca.workspace_uri == "file:///d:/ws_a"
    assert ca.state == ConversationState.RESPONSE_COMPLETED

    assert cb.workspace_name == "ws_b"
    assert cb.workspace_uri == "file:///d:/ws_b"
    assert cb.state == ConversationState.RUNNING


def test_scenario_14_and_18_stale_running_offline_and_missing_stop(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    sink = RecordingSink()
    loop = MonitorLoop(tmp_companion_config, companion_store, sinks=[sink])
    loop.run_once()  # Startup pass

    # Scenario 18: Live RUNNING conversation whose Stop hook is missed, then DB goes IDLE w/ content
    cid_miss = "cid-miss-stop"
    write_transcript_jsonl(
        app_dir / "brain" / cid_miss / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE"},
            {"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "Answer"},
        ],
    )
    create_conversation_db(
        app_dir / "conversations" / f"{cid_miss}.db",
        steps=[{"idx": 0, "step_type": 14, "status": 3}, {"idx": 1, "step_type": 15, "status": 3}],
    )
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[{"conversation_id": cid_miss, "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2}],
    )
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
         mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
        loop.run_once()
        # Inactivity alone while RUNNING must NEVER mark completed!
        loop.state_machine.contexts[cid_miss].last_step_progress_monotonic -= 5.0
        loop.run_once()
        assert companion_store.get_conversation(cid_miss).state == ConversationState.RUNNING

    # Now DB transitions to IDLE (Stop missed)
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[{"conversation_id": cid_miss, "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2}],
    )
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="unlocked"), \
         mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
        loop.run_once()
    c_miss = companion_store.get_conversation(cid_miss)
    assert c_miss.state == ConversationState.RESPONSE_COMPLETED
    assert c_miss.state_confidence == StateConfidence.INFERRED

    # Scenario 14: Backend crash leaves DB stuck RUNNING while presence lock becomes unlocked -> OFFLINE
    cid_crash = "cid-crash"
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[{"conversation_id": cid_crash, "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2}],
    )
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="unlocked"), \
         mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[]):
        loop.run_once()
    assert companion_store.get_conversation(cid_crash).state == ConversationState.OFFLINE


def test_scenario_17_duplicate_hooks_and_multi_turn_reset() -> None:
    """Duplicate Stop inside same turn deduplicates; Turn 2 Stop with executionNum=0 gets new event_id."""
    sm = StateMachine()
    cid = "cid-s17"

    # Turn 1
    sm.process_hook_record(make_hook_payload("SessionStart", cid))
    sm.process_hook_record(make_hook_payload("PreInvocation", cid, initial_num_steps=1, invocation_num=0))
    stop1 = make_hook_payload("Stop", cid, execution_num=0, last_user_input="continue")
    out1 = sm.process_hook_record(stop1)
    assert out1 is not None and len(out1.events) == 1
    ev_turn1 = out1.events[0].event_id

    # Exact duplicate delivery of Stop in Turn 1 -> suppressed
    out1_dup = sm.process_hook_record(stop1)
    assert out1_dup is not None
    assert out1_dup.events == []
    assert out1_dup.state_changed is False

    # Turn 2: Antigravity resets invocationNum=0 and executionNum=0, but initialNumSteps=3!
    sm.process_hook_record(make_hook_payload("PreInvocation", cid, initial_num_steps=3, invocation_num=0, last_user_input="continue"))
    stop2 = make_hook_payload("Stop", cid, execution_num=0, last_user_input="continue")
    out2 = sm.process_hook_record(stop2)
    assert out2 is not None and len(out2.events) == 1
    ev_turn2 = out2.events[0].event_id
    assert ev_turn2 != ev_turn1


def test_scenario_15_and_23_startup_baseline_and_service_restart(
    tmp_companion_config: CompanionConfig,
) -> None:
    """Scenario 23 (zero historical flood on startup) + Scenario 15 (restart without duplicate completion)."""
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    create_conversation_db(
        app_dir / "conversations" / "cid-hist-err.db",
        steps=[{"idx": 1, "step_type": 132, "status": 7, "has_error_details": True}],
    )
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {"conversation_id": "cid-hist-idle", "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 4},
            {"conversation_id": "cid-hist-err", "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2},
            {"conversation_id": "cid-hist-stale", "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 3},
            {"conversation_id": "cid-live-run", "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 2},
        ],
    )

    def _lock_side_effect(p: Path) -> str:
        return "locked" if "cid-live-run" in p.name else "unlocked"

    sink1 = RecordingSink()
    with CompanionStore(tmp_companion_config.db_path) as store1:
        loop1 = MonitorLoop(tmp_companion_config, store1, sinks=[sink1])
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", side_effect=_lock_side_effect), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop1.run_once()

        # Zero historical notifications/events emitted on startup!
        assert sink1.events == []
        assert store1.get_conversation("cid-hist-idle").is_historical_baseline is True
        assert store1.get_conversation("cid-hist-err").state == ConversationState.ERROR
        assert store1.get_conversation("cid-hist-err").is_historical_baseline is True
        assert store1.get_conversation("cid-hist-stale").state == ConversationState.OFFLINE
        assert store1.get_conversation("cid-live-run").state == ConversationState.RUNNING
        assert store1.get_conversation("cid-live-run").is_historical_baseline is False

        # Live conversation finishes -> emits completion once
        write_spool_record(
            tmp_companion_config.spool_dir,
            make_hook_payload("Stop", "cid-live-run", fully_idle=True, termination_reason="NO_TOOL_CALL"),
        )
        create_summaries_db(
            app_dir / "conversation_summaries.db",
            rows=[
                {"conversation_id": "cid-hist-idle", "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 4},
                {"conversation_id": "cid-hist-err", "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 2},
                {"conversation_id": "cid-hist-stale", "status": "CASCADE_RUN_STATUS_RUNNING", "not_fully_idle": 1, "step_count": 3},
                {"conversation_id": "cid-live-run", "status": "CASCADE_RUN_STATUS_IDLE", "not_fully_idle": 0, "step_count": 3},
            ],
        )
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="unlocked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop1.run_once()

        assert len([e for e, _ in sink1.events if e.event_type == "response_completed"]) == 1

    # Scenario 15: Restart monitoring service -> zero duplicate completion notifications
    sink2 = RecordingSink()
    with CompanionStore(tmp_companion_config.db_path) as store2:
        loop2 = MonitorLoop(tmp_companion_config, store2, sinks=[sink2])
        with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="unlocked"), \
             mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
            loop2.run_once()
        assert sink2.events == []
        assert store2.get_conversation("cid-live-run").state == ConversationState.RESPONSE_COMPLETED


def test_monitor_loop_cli_once_diagnostic(tmp_companion_config: CompanionConfig) -> None:
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {"conversation_id": "cid-diag-1", "title": "Diag Conv", "status": "CASCADE_RUN_STATUS_IDLE", "step_count": 2}
        ],
    )
    env = os.environ.copy()
    env["AGY_COMPANION_DATA_DIR"] = str(tmp_companion_config.data_dir)
    env["AGY_COMPANION_GEMINI_DIR"] = str(tmp_companion_config.gemini_dir)
    env["AGY_COMPANION_WAKEUP_PORT"] = "0"

    proc = subprocess.run(
        [sys.executable, "-m", "antigravity_companion.engine.monitor_loop", "--once"],
        cwd=str(REPO_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Tracked conversations: 1" in proc.stdout
    assert "cid-diag" in proc.stdout


def test_incompatible_schema_triggers_health_warning_sink(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    create_summaries_db(app_dir / "conversation_summaries.db", include_all_columns=False)
    sink = RecordingSink()
    loop = MonitorLoop(tmp_companion_config, companion_store, sinks=[sink])
    loop.run_once()
    assert len(sink.warnings) == 1
    assert sink.warnings[0].overall_status == "incompatible"


def test_monitor_loop_idle_wal_db_does_not_spin(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    """Regression: WAL -shm / .tmp / deleted watchdog events must not spin MonitorLoop.run_forever."""
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    db_path = create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {
                "conversation_id": "cid-idle-wal",
                "status": "CASCADE_RUN_STATUS_IDLE",
                "not_fully_idle": 0,
                "step_count": 2,
            }
        ],
    )

    tmp_companion_config.poll_interval_sec = 0.25

    # Hold a WAL connection open so -wal/-shm stay present while MonitorLoop reads ?mode=ro
    writer_conn = sqlite3.connect(str(db_path))
    try:
        writer_conn.execute("PRAGMA journal_mode=WAL")
        writer_conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()

        loop = MonitorLoop(tmp_companion_config, companion_store)
        loop.run_forever(duration_sec=0.6)
        assert loop._cycle_count <= 6
    finally:
        writer_conn.close()

    # Direct _WakeupHandler filtering assertions
    wake_ev = threading.Event()
    handler = _WakeupHandler(wake_ev)

    noisy_events = [
        SimpleNamespace(is_directory=True, event_type="modified", src_path=str(app_dir)),
        SimpleNamespace(is_directory=False, event_type="deleted", src_path=str(tmp_companion_config.spool_dir / "x.json")),
        SimpleNamespace(is_directory=False, event_type="opened", src_path=str(db_path)),
        SimpleNamespace(is_directory=False, event_type="closed", src_path=str(db_path)),
        SimpleNamespace(is_directory=False, event_type="modified", src_path=str(app_dir / "conversation_summaries.db-shm")),
        SimpleNamespace(is_directory=False, event_type="created", src_path=str(tmp_companion_config.spool_dir / "rec.json.tmp")),
        SimpleNamespace(is_directory=False, event_type="modified", src_path=str(app_dir / "state.bak")),
        SimpleNamespace(is_directory=False, event_type="moved", src_path=str(tmp_companion_config.spool_dir / "a.json"), dest_path=str(tmp_companion_config.spool_dir / "a.tmp")),
        SimpleNamespace(is_directory=False, event_type="created", src_path=""),
    ]
    for ev in noisy_events:
        handler.dispatch(ev)
        assert not wake_ev.is_set(), f"Unexpected wakeup for noisy event: {ev}"

    relevant_events = [
        SimpleNamespace(is_directory=False, event_type="created", src_path=str(tmp_companion_config.spool_dir / "hook.json")),
        SimpleNamespace(
            is_directory=False,
            event_type="moved",
            src_path=str(tmp_companion_config.spool_dir / "hook.json.tmp"),
            dest_path=str(tmp_companion_config.spool_dir / "hook.json"),
        ),
        SimpleNamespace(is_directory=False, event_type="modified", src_path=str(app_dir / "conversation_summaries.db-wal")),
        SimpleNamespace(is_directory=False, event_type="modified", src_path=str(db_path)),
    ]
    for ev in relevant_events:
        wake_ev.clear()
        handler.dispatch(ev)
        assert wake_ev.is_set(), f"Expected wakeup for relevant event: {ev}"

    # Verify live MonitorLoop still wakes immediately on a newly created .json spool file
    tmp_companion_config.poll_interval_sec = 5.0
    sink = RecordingSink()
    loop2 = MonitorLoop(tmp_companion_config, companion_store, sinks=[sink])
    stop_ev = threading.Event()
    t = threading.Thread(target=loop2.run_forever, kwargs={"duration_sec": 3.0, "stop_event": stop_ev}, daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 2.0
        while loop2._cycle_count < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert loop2._cycle_count >= 1

        write_spool_record(
            tmp_companion_config.spool_dir,
            make_hook_payload("Stop", "cid-wakeup-live", fully_idle=True, termination_reason="NO_TOOL_CALL"),
        )
        deadline = time.monotonic() + 2.0
        while companion_store.get_conversation("cid-wakeup-live") is None and time.monotonic() < deadline:
            time.sleep(0.02)
        conv = companion_store.get_conversation("cid-wakeup-live")
        assert conv is not None
        assert conv.state == ConversationState.RESPONSE_COMPLETED
    finally:
        stop_ev.set()
        loop2.request_stop()
        t.join(timeout=2.0)


def test_turn_rollover_clears_stale_ask_question_state(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    """Turn 1 ask_question must not bleed into Turn 2 RUNNING + USER_INPUT / tool before new PLANNER_RESPONSE."""
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    cid = "cid-ask-rollover"

    loop = MonitorLoop(tmp_companion_config, companion_store)
    loop.run_once()  # Startup pass

    # Turn 1: ask_question
    write_transcript_jsonl(
        app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "tool_calls": [{"name": "ask_question", "args": {"question": "Continue?"}}],
            },
        ],
    )
    create_conversation_db(
        app_dir / "conversations" / f"{cid}.db",
        steps=[{"idx": 0, "step_type": 14, "status": 3}, {"idx": 1, "step_type": 15, "status": 3}],
    )
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {
                "conversation_id": cid,
                "status": "CASCADE_RUN_STATUS_RUNNING",
                "not_fully_idle": 1,
                "step_count": 2,
                "last_user_input_time": "2026-12-01T10:00:00Z",
            }
        ],
    )
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
         mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
        loop.run_once()
    assert companion_store.get_conversation(cid).state == ConversationState.WAITING_FOR_USER_INPUT

    # Turn 2 begins with PreInvocation + new USER_INPUT / active tool before new PLANNER_RESPONSE is written
    write_spool_record(
        tmp_companion_config.spool_dir,
        make_hook_payload("Stop", cid, fully_idle=True, termination_reason="NO_TOOL_CALL"),
    )
    write_spool_record(
        tmp_companion_config.spool_dir,
        make_hook_payload("PreInvocation", cid, initial_num_steps=3, invocation_num=0),
    )
    create_conversation_db(
        app_dir / "conversations" / f"{cid}.db",
        steps=[
            {"idx": 0, "step_type": 14, "status": 3},
            {"idx": 1, "step_type": 15, "status": 3},
            {"idx": 2, "step_type": 14, "status": 3},
            {"idx": 3, "step_type": 132, "status": 2},
        ],
    )
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {
                "conversation_id": cid,
                "status": "CASCADE_RUN_STATUS_RUNNING",
                "not_fully_idle": 1,
                "step_count": 4,
                "last_user_input_time": "2026-12-01T10:01:00Z",
            }
        ],
    )
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
         mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
        loop.run_once()

    conv_t2 = companion_store.get_conversation(cid)
    assert conv_t2 is not None
    assert conv_t2.state == ConversationState.EXECUTING_TOOL

    # Also verify DB-only rollover (without PreInvocation hook) + rule 5b USER_INPUT guard
    cid2 = "cid-ask-db-rollover"
    write_transcript_jsonl(
        app_dir / "brain" / cid2 / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE"},
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "tool_calls": [{"name": "ask_question", "args": {"question": "OK?"}}],
            },
        ],
    )
    create_conversation_db(
        app_dir / "conversations" / f"{cid2}.db",
        steps=[{"idx": 0, "step_type": 14, "status": 3}, {"idx": 1, "step_type": 15, "status": 3}],
    )
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {
                "conversation_id": cid2,
                "status": "CASCADE_RUN_STATUS_RUNNING",
                "not_fully_idle": 1,
                "step_count": 2,
                "last_user_input_time": "2026-12-01T10:00:00Z",
            }
        ],
    )
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
         mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
        loop.run_once()
    assert companion_store.get_conversation(cid2).state == ConversationState.WAITING_FOR_USER_INPUT

    # New USER_INPUT arrives in conv_db and last_user_input_time changes (no hook fired)
    create_conversation_db(
        app_dir / "conversations" / f"{cid2}.db",
        steps=[
            {"idx": 0, "step_type": 14, "status": 3},
            {"idx": 1, "step_type": 15, "status": 3},
            {"idx": 2, "step_type": 14, "status": 3},
        ],
    )
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {
                "conversation_id": cid2,
                "status": "CASCADE_RUN_STATUS_RUNNING",
                "not_fully_idle": 1,
                "step_count": 3,
                "last_user_input_time": "2026-12-01T10:02:00Z",
            }
        ],
    )
    with mock.patch("antigravity_companion.adapter.antigravity_adapter.check_presence_lock", return_value="locked"), \
         mock.patch("antigravity_companion.adapter.antigravity_adapter.list_backend_processes", return_value=[{"name": "agy.exe", "pid": 1}]):
        loop.run_once()
    assert companion_store.get_conversation(cid2).state == ConversationState.RUNNING


def test_same_batch_stop_contradicted_by_db_suppresses_premature_completion(
    tmp_companion_config: CompanionConfig,
    companion_store: CompanionStore,
) -> None:
    """Stop(fullyIdle=True) in same run_once() as killed=1 or step.status=7 emits only CANCELLED/ERROR."""
    app_dir = tmp_companion_config.gemini_dir / "antigravity"
    sink = RecordingSink()
    loop = MonitorLoop(tmp_companion_config, companion_store, sinks=[sink])
    loop.run_once()  # Startup pass

    # Case 1: Stop(fullyIdle=True) contradicted by summaries.killed=1
    cid_kill = "cid-batch-kill"
    write_spool_record(
        tmp_companion_config.spool_dir,
        make_hook_payload("Stop", cid_kill, fully_idle=True, termination_reason="NO_TOOL_CALL"),
    )
    # Case 2: Stop(fullyIdle=True) contradicted by conv_db tail step status=7 (ERROR)
    cid_err = "cid-batch-err"
    write_spool_record(
        tmp_companion_config.spool_dir,
        make_hook_payload("Stop", cid_err, fully_idle=True, termination_reason="NO_TOOL_CALL"),
    )
    create_conversation_db(
        app_dir / "conversations" / f"{cid_err}.db",
        steps=[
            {"idx": 0, "step_type": 14, "status": 3},
            {"idx": 1, "step_type": 132, "status": 7, "has_error_details": True},
        ],
    )
    create_summaries_db(
        app_dir / "conversation_summaries.db",
        rows=[
            {
                "conversation_id": cid_kill,
                "status": "CASCADE_RUN_STATUS_IDLE",
                "not_fully_idle": 0,
                "killed": 1,
                "step_count": 2,
            },
            {
                "conversation_id": cid_err,
                "status": "CASCADE_RUN_STATUS_IDLE",
                "not_fully_idle": 0,
                "killed": 0,
                "step_count": 2,
            },
        ],
    )

    loop.run_once()

    kill_events = [e.event_type for e, _ in sink.events if e.conversation_id == cid_kill]
    err_events = [e.event_type for e, _ in sink.events if e.conversation_id == cid_err]
    assert kill_events == ["execution_cancelled"]
    assert err_events == ["execution_error"]
    assert companion_store.get_conversation(cid_kill).state == ConversationState.CANCELLED
    assert companion_store.get_conversation(cid_err).state == ConversationState.ERROR


