# Antigravity Lifecycle Hooks — Experimental Reference

All behaviors below were verified using `d:\remote_anti\probe.py hook` (`108.7 ms` direct latency) against workspace `.agents\hooks.json` (`agy -p`, `agy acp`) and temporary global `~/.gemini/config/hooks.json` (`agy -p` in `sandbox_ws2` + live **Antigravity IDE Hub** `79fa0bee`). Temporary global `hooks.json` was removed and verified absent after testing.

---

## 1. Supported Events & Verified Behavior

| Event | When It Actually Fires (VERIFIED) | Actual `stdin` Top-Level Keys (VERIFIED) | Key Discrepancies vs Official Docs |
|---|---|---|---|
| `SessionStart` | **Once** at creation of a **brand-new** conversation (`initialNumSteps == 1`), before first `PreInvocation`. **Does NOT fire on `--resume`** (`VERIFIED` on `1794d1d2`). | `artifactDirectoryPath`, `conversationId`, `cwd`, `hookEventName`, `lastUserInput`, `modelName`, `transcriptPath`, `workspacePaths` | `transcriptPath` points to `transcript_full.jsonl`, whereas `hooks.md` examples show `transcript.jsonl`. |
| `PreInvocation` | Before each model invocation in the turn (`invocationNum` starts at **`0`**). Resets to `0` on automatic background-task resumption (`75924622`). | `artifactDirectoryPath`, `conversationId`, `cwd`, `hookEventName`, `initialNumSteps`, `invocationNum`, `lastUserInput`, `modelName`, `transcriptPath`, `workspacePaths` | Docs example shows `invocationNum: 3`; zero-based `0` indexing confirmed on first call. |
| `PreToolUse` | Immediately before each tool execution (`stepIdx`, `toolCall: {id, name, args}`). Matches regex against tool step name (`update_steps`, `read_file`, `write_file`, `run_command`). | `artifactDirectoryPath`, `conversationId`, `cwd`, `hookEventName`, `lastUserInput`, `modelName`, `stepIdx`, `toolCall`, `transcriptPath`, `workspacePaths` | **CRITICAL:** Returning `{}` **denies** the tool (`"tool call denied by pre-tool hook:"`). Docs say `decision` is required; **0-byte blank stdout (exit 0) is the true pass-through** (`VERIFIED`). Model may invoke `read_file` even though `init.tools` advertises `view_file`. |
| `PostToolUse` | After a tool finishes (`error` is `""` on success, or error string e.g. `"file does not exist"` on failure). Does **not** include tool stdout/result. | `artifactDirectoryPath`, `conversationId`, `cwd`, `error`, `hookEventName`, `lastUserInput`, `modelName`, `stepIdx`, `toolCall`, `transcriptPath`, `workspacePaths` | **Does NOT fire** when `PreToolUse` denies (`a1afb7dc`), when headless permission is auto-denied (`c8259030`), or on `CTRL_BREAK_EVENT` interrupt (`a385c4f0`). For async background commands (`75924622`), fires **after** `Stop(fullyIdle=false)`! |
| `PostInvocation` | After the model invocation **and its synchronous tool calls** complete (or immediately after `PreInvocation` when a command backgrounds under `WaitMsBeforeAsync`). | Same 10 keys as `PreInvocation` | Live website `hooks.md` inaccurately says "immediately after each model invocation completes"; actual timing matches builtin `agy-customizations/docs/hooks.md` ("after tool calls finish"). Does **not** include assistant text. |
| `Stop` | When an execution loop ends (`executionNum` starts at **`0`**). Fires **twice** when a command backgrounds (`fullyIdle: false`, then `fullyIdle: true` after wakeup). | `artifactDirectoryPath`, `continuationActive`, `conversationId`, `cwd`, `error`, `executionNum`, `fullyIdle`, `hookEventName`, `lastUserInput`, `modelName`, `terminationReason`, `transcriptPath`, `workspacePaths` | Uses enum-stripped `terminationReason: "NO_TOOL_CALL"` (website `hooks.md` erroneously writes `"model_stop"`). **Does NOT fire** on `CTRL_BREAK_EVENT` (`a385c4f0`) or headless permission auto-denial (`c8259030`). |

---

## 2. Non-Interfering Output Contract (VERIFIED)

To monitor without altering agent behavior, auto-approving commands, injecting instructions, or blocking stop:

| Event | Required Safe `stdout` | Observed Effect if `{}` Is Returned |
|---|---|---|
| `SessionStart` | `{}` | Safe pass-through (`VERIFIED`). |
| `PreInvocation` | `{}` | Safe pass-through (`VERIFIED`). |
| `PreToolUse` | **Empty stdout (`0` bytes, exit `0`)** or omit `PreToolUse` | `{}` **hard-denies every tool call** (`VERIFIED` in `a1afb7dc`). `{"decision":"ask"}` works for read-only workspace tools (`662179ef`), whereas 0-byte stdout cleanly delegates to Antigravity's native policy (`ff1db998` allowed `read_file`; `cc1c3e46` still blocked `run_command` in `request-review`). |
| `PostToolUse` | `{}` | Safe pass-through (`VERIFIED`). |
| `PostInvocation` | `{}` | Safe pass-through (`VERIFIED`). |
| `Stop` | `{}` | Allows execution to stop normally (`VERIFIED`). Never emit `"decision": "continue"`. |

---

## 3. Scope, Concurrency, Restart & Process Environment

- **Global cross-workspace scope**: `VERIFIED`. Temporary `~/.gemini/config/hooks.json` fired in both `d:\remote_anti\sandbox_ws2` (CLI `-p`, no local `.agents/hooks.json`) and `d:\remote_anti` (live Antigravity IDE Hub `79fa0bee`).
- **Multiple concurrent conversations**: `VERIFIED`. Parallel CLI sessions `d501807a` and `a527c03a` fired interleaved hooks tagged cleanly with distinct `conversationId` UUIDs and shared JSONL output without corruption.
- **Application restart requirement**: `VERIFIED` nuanced behavior:
  - **Already-running** Antigravity IDE conversation (`792dfb06`) did **not** hot-reload newly added `~/.gemini/config/hooks.json`.
  - **Brand-new** conversation on the **same running Antigravity IDE Hub** (`79fa0bee`, created via `ConversationService` without restarting `Antigravity IDE.exe` or `agy.exe --hub`) **immediately loaded and fired `~/.gemini/config/hooks.json`**.
- **Minimized / Display-off**: `INFERRED` supported (hooks are spawned via `cmd /c` by the headless Go backend `agy.exe`/`language_server.exe`, independent of UI focus/minimize; verified headless in `exebox` session without interactive window). Not physically tested under Windows display DPMS off (`UNKNOWN`).
- **Working directory & environment inside hook process**:
  - `process_cwd` is the directory containing `hooks.json` (e.g., `d:\remote_anti\sandbox_ws\.agents` or `C:\Users\Dwaragesh k\.gemini\config`), **not** the agent workspace (`payload.cwd`). Always use absolute paths for hook log targets.
  - `ANTIGRAVITY_CONVERSATION_ID` is injected into hook env; in IDE Hub (`79fa0bee`), `ANTIGRAVITY_VSCODE_HOST=1` and `AGY_ENABLE_HUB=1` are set, while `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` are **omitted** from hook child environments (`VERIFIED`).
- **Cancellation, errors & waiting states**:
  - **Tool execution error**: Detected reliably via `PostToolUse.error` (`"file does not exist"` in `e3cad7d2`).
  - **Background waiting**: Detected reliably via `Stop.fullyIdle == false` (`75924622`).
  - **Interruption / Permission denial**: `CTRL_BREAK_EVENT` (`a385c4f0`) and headless permission denial (`c8259030`) abort **without firing `PostToolUse` or `Stop`**. UI `USER_CANCELED` (`Stop`) is `DOCUMENTED` only.
