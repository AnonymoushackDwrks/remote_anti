# Antigravity Notifier — Controlled Experiment Results

All automated experiments ran in dedicated sandbox directories (`d:\remote_anti\sandbox_ws`, `d:\remote_anti\sandbox_ws2`) using harmless commands and `d:\remote_anti\probe.py`. Sanitized event logs are preserved in `d:\remote_anti\logs\`.

---

## Summary Table of All 12 Cases

| # | Test Case | Status | Conversation ID(s) | Observed Behavior & Latency Summary |
|---|---|---|---|---|
| 1 | Normal response completion | **VERIFIED** (CLI + IDE Hub) | `1794d1d2` (CLI), `50d7394b` (CLI global ws2), `79fa0bee` (IDE Hub) | `SessionStart` -> `PreInvocation(0)` -> `PostInvocation(0)` -> `Stop(NO_TOOL_CALL, fullyIdle=True)`. IDE Hub `79fa0bee` completed in ~1.56s (`01:27:35.25` to `01:27:36.81`). |
| 2 | Multi-step coding task | **VERIFIED** (CLI) | `511c6c03` (`--mode accept-edits`), `c8259030` (default `request-review`) | `511c6c03` ran `update_steps` x3, `read_file`, `write_file` (`25.82s` wall, `17.79s` turn). `probe.py watch` tracked `RUNNING` (`steps=7` -> `9` -> `10`) -> `RESPONSE_COMPLETED`. In `c8259030`, headless `write_file` auto-denied cleanly after `PreToolUse` without `PostToolUse`/`Stop`. |
| 3 | Long-running & background terminal command | **VERIFIED** (CLI) | `62db6d17` (5s sync sleep), `75924622` (`WaitMsBeforeAsync=500` bg sleep) | `probe.py watch` caught `62db6d17` in `EXECUTING_TOOL` at `01:16:22.334` (`+3.77s` from start) before `RESPONSE_COMPLETED` at `01:16:33.423`. `75924622` proved `Stop(fullyIdle=False)` fires at `01:17:45.811` before `PostToolUse` (`01:17:48.022`) and final `Stop(fullyIdle=True)` (`01:17:50.915`). |
| 4 | User question (`ask_question`) | **VERIFIED** (IDE Hub DB/transcript); **INFERRED** (external watch) | `792dfb06` (step `220`, `01:26:02`–`01:27:03`) | During 61s user wait, `conversation_summaries.db` remained `CASCADE_RUN_STATUS_RUNNING` and `transcript.jsonl` paused after step `220` (`PLANNER_RESPONSE`, `tool_calls: ['ask_question']`) with no `GENERIC` result step until answer arrived. |
| 5 | Command approval request | **VERIFIED** (`agy acp` RPC); **UNKNOWN** (IDE/App UI pause) | `a309d4b5` (ACP), `cc1c3e46` (CLI `request-review`) | `agy acp` emitted `session/request_permission` JSON-RPC request in real time on `write_file` (`01:18:33`). Interactive IDE/App UI approval pause was not run interactively (global policy is `Eager`). |
| 6 | Artifact review request | **UNKNOWN** | — | Global policy is `ARTIFACT_REVIEW_MODE_TURBO`; interactive Planning-mode review pause was not run. Legacy `task.md`/`implementation_plan.md` absent in post-April 2026 conversations. |
| 7 | Manual cancellation | **VERIFIED** (CLI `CTRL_BREAK_EVENT`); **DOCUMENTED** (GUI `USER_CANCELED`) | `a385c4f0` (CLI) | `CTRL_BREAK_EVENT` (`01:17:27`) stopped `agy -p` (`error: "interrupted"`), wrote `db_status=6` in `conversations/a385c4f0.db`, and left `Stop` hook **unfired**. GUI `Esc`/Stop `USER_CANCELED` not executed interactively. |
| 8 | Tool execution error | **VERIFIED** (CLI) | `e3cad7d2`, `a1afb7dc` | Nonexistent file in `e3cad7d2` emitted `PostToolUse(error="file does not exist")`, wrote `db_status=7` + `error_details`, and recovered to `Stop(NO_TOOL_CALL)`. PreToolUse `{}` denial in `a1afb7dc` triggered `TOOL_ERROR` `"tool call denied by pre-tool hook:"`. |
| 9 | Two parallel conversations | **VERIFIED** (CLI) | `d501807a` (4s cmd) + `a527c03a` (`read_file`) | Both spawned concurrently; `probe.py watch` logged simultaneous `RUNNING` (`01:16:40.687` and `01:16:40.712`) and `EXECUTING_TOOL` on `d501807a` (`01:16:42.894`); hooks remained cleanly separated by `conversationId`. |
| 10 | Minimized Antigravity | **INFERRED** (hooks/DB backend); **UNSUPPORTED** (IDE Windows Toast) | — | Not physically minimized during interactive `WinSta0\Default` watch. Code inspection proved IDE `showWindowsNotification` exits `1` silently on this machine; backend hooks/DB run independently of window state. |
| 11 | Laptop display off without sleep | **UNKNOWN** | — | Not physically executed. Backend processes & hooks operate independently of display DPMS unless OS enters Sleep/Modern Standby (`INFERRED`). |
| 12 | Application restart & hot reload | **VERIFIED** (IDE Hub new-conv hot reload + crash recovery); **DOCUMENTED** (full App restart) | `792dfb06` vs `79fa0bee`, `cc1c3e46` | Active IDE conversation `792dfb06` ignored newly created global `hooks.json`; new IDE Hub conversation `79fa0bee` fired global hooks **without restarting IDE**. Crashed `cc1c3e46` demonstrated `CASCADE_RUN_STATUS_RUNNING` stuck in DB while `presence/*.lock` released. |

---

## Detailed Experiment Traces

### Experiment A — `PreToolUse` Stdout Non-Interference Matrix (`a1afb7dc`, `ff1db998`, `662179ef`, `cc1c3e46`)
- **`{}` (`empty` JSON)** (`a1afb7dc`): `PreToolUse` fired at `stepIdx=2` (`read_file`), returned `{}` -> Antigravity **hard-denied** `read_file` and `run_command` (`"tool call denied by pre-tool hook:"`), skipped `PostToolUse`, and wrote `db_status=7`.
- **`<empty>` (`0` bytes stdout, exit `0`)** (`ff1db998` & `cc1c3e46`): `read_file` succeeded (`0.36s`), `PostToolUse` fired; `run_command` in `request-review` was **not** auto-approved (`cc1c3e46` nested sandbox returned `-1073741502`, then model tried `BypassSandbox: true`, then timed out at 45s leaving stale `RUNNING` state in DB until process died).
- **`{"decision": "ask"}`** (`662179ef`): Workspace `read_file` still executed without prompting (respecting workspace read permission), confirming `ask` consults Antigravity's permission cache.

### Experiment B — Background Command Dual-`Stop` Sequence (`75924622`, `EXP 3C`)
Prompt instructed model to launch a 6s Python sleep with `WaitMsBeforeAsync=500` and reply immediately:
1. `01:17:35.072` `SessionStart`
2. `01:17:35.211` `PreInvocation (inv=0)`
3. `01:17:38.642` `PreToolUse (run_command)`
4. `01:17:42.329` `PostInvocation (inv=0)` *(command backgrounded after 500 ms wait)*
5. `01:17:42.447` `PreInvocation (inv=1)` -> `01:17:45.687` `PostInvocation (inv=1)`
6. `01:17:45.811` **`Stop (terminationReason="NO_TOOL_CALL", fullyIdle=False)`** *(Model output: `"STARTED_BG"`)*
7. `01:17:48.022` **`PostToolUse (run_command)`** *(6s sleep completed; `db step 4` system wakeup injected)*
8. `01:17:48.176` `PreInvocation (inv=0)` -> `01:17:50.802` `PostInvocation (inv=0)`
9. `01:17:50.915` **`Stop (terminationReason="NO_TOOL_CALL", fullyIdle=True)`**

### Experiment C — Global Hooks Across Workspaces & Live IDE Hub (`50d7394b` + `79fa0bee`)
- Verified `~/.gemini/config/hooks.json` did not exist (`False`), installed non-interfering config (copy preserved at `d:\remote_anti\tested_global_hooks.json`).
- **CLI in `sandbox_ws2`** (`50d7394b`, no local `.agents/hooks.json`): Fired all 4 turn hooks (`01:25:27.41`–`01:25:30.74`).
- **Active IDE conversation** (`792dfb06`): Ignored global `hooks.json` mid-conversation.
- **New IDE Hub conversation** (`79fa0bee` via `ConversationService/CreateConversation`): Immediately fired `SessionStart` (`01:27:35.25`), `PreInvocation` (`01:27:35.38`), `PostInvocation` (`01:27:36.67`), `Stop` (`01:27:36.81`).
- Deleted temporary `~/.gemini/config/hooks.json` immediately afterward and verified `exists() == False`.

### Experiment D — `agy acp` JSON-RPC Stdio Probe (`a309d4b5`)
- `initialize` returned `protocolVersion: 1`, `loadSession: true`, `sessionCapabilities: {resume, close, load, list, additionalDirectories}`.
- `session/list` returned `15` CLI sessions (`['sessionId', 'cwd', 'title', 'updatedAt']`).
- `session/prompt` streamed `session_info_update`, `usage_update`, `tool_call`, `tool_call_update`, `agent_message_chunk`, and `result(stopReason="end_turn")`.
- On `write_file`, ACP emitted `session/request_permission` with structured `options`; replying `deny` caused `tool_call_update(status="failed")` cleanly. ACP sessions also fired `.agents/hooks.json` hooks (`a309d4b5`).
