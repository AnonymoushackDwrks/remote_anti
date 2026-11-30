# Antigravity Notifier — Security Analysis & Technical Limitations

## 1. Security Invariants Verified During Discovery

1. **Zero Credential / Token Extraction (`VERIFIED`)**:
   - Antigravity's local hubs write `csrfToken` into `%USERPROFILE%\.gemini\antigravity\daemon\hub_<port>.json` and inject `ANTIGRAVITY_CSRF_TOKEN` into agent-spawned shells. An external desktop monitor does **not** need and **must not** extract `csrfToken` from `daemon/hub_*.json` or process command lines/environments.
   - `probe.py` explicitly drops `csrfToken` when inspecting daemon metadata, ignores all non-Antigravity rows in `wpndatabase.db`, and redacts keys matching `token|csrf|secret|password|api_key|authorization|cookie|credential|bearer`.
2. **Read-Only Database Access (`VERIFIED`)**:
   - `conversation_summaries.db`, `conversations/<cid>.db`, `state.vscdb`, and `wpndatabase.db` are opened exclusively via SQLite URI `?mode=ro` (`timeout=1.0`), avoiding write locks or WAL corruption while Antigravity writes concurrently.
3. **Hook Non-Interference Safety (`VERIFIED`)**:
   - `PreToolUse` must **never** return `{"decision": "allow"}` (auto-approves commands) or `{}` (denies every tool call: `"tool call denied by pre-tool hook:"`). Only **0-byte stdout (exit 0)** acts as a safe pass-through—or better yet, omit `PreToolUse` completely if only `PostToolUse`, `PreInvocation`, `PostInvocation`, and `Stop` are needed, eliminating any risk of blocking or altering tool approvals!
   - `Stop` must **never** return `"decision": "continue"`, and `PreInvocation`/`PostInvocation` must **never** populate `injectSteps` or `terminationBehavior`.
4. **Workspace Isolation & Sandbox Safety**:
   - All experiments used isolated sandbox directories (`d:\remote_anti\sandbox_ws`, `d:\remote_anti\sandbox_ws2`) and read-only queries filtered by workspace URI or current `cid`. Temporary `~/.gemini/config/hooks.json` was removed and verified absent after testing.

---

## 2. Verified Technical Limitations & Edge Cases

| Limitation / Risk | Severity | Evidence & Impact | Mitigation for Production Notifier |
|---|---|---|---|
| **Agent shell desktop isolation (`exebox-*` vs `WinSta0\Default`)** | High (for testing/UI tools) | Agent-run PowerShell runs on `ThreadDesktop: exebox-...`, so `EnumWindows`/`MainWindowHandle` return `0` from agent shells (`VERIFIED`), even though `SessionId=9` matches. | Always run the production Antigravity Notifier daemon in the interactive user desktop (`WinSta0\Default`), not inside an agent sandbox shell. |
| **Antigravity IDE Windows Toast bug** | High | `extensions\agy\vscode\extension.js` (`VERIFIED`) checks `Get-StartApps` for `Microsoft.VisualStudioCode` or `*Visual Studio Code*` and silently exits (`exit 1`) when absent. Neither exists on this PC, so IDE emits **zero** Windows Toast notifications. | Do not use Windows Notification Listener / `wpndatabase.db` as a data source for Antigravity IDE. |
| **`Stop` fires with `fullyIdle: false` on background tasks** | High | In `75924622`, `Stop(NO_TOOL_CALL, fullyIdle=false)` fired before `PostToolUse` completed (`VERIFIED`). Treating any `Stop` as completion causes premature mobile alerts. | Require `fullyIdle == true` before sending a "Task Completed" notification; treat `fullyIdle == false` as `BACKGROUND_TASK_RUNNING`. |
| **Stale `RUNNING` state after crash / kill** | High | Killed `cc1c3e46` left `conversation_summaries.db` stuck at `CASCADE_RUN_STATUS_RUNNING, not_fully_idle=1` permanently (`VERIFIED`). | Cross-check `presence/<cid>.lock` (OS lock held -> live) and running `agy.exe`/`language_server.exe` PIDs before reporting `RUNNING`. |
| **Hooks skipped on abrupt interrupt or headless denial** | Medium | `CTRL_BREAK_EVENT` (`a385c4f0`) and headless permission denial (`c8259030`) skipped `PostToolUse` and `Stop` (`VERIFIED`). | Never rely on hooks alone; pair hooks with read-only polling of `conversations/<cid>.db` (`status=6` cancelled, `status=7` error) and `presence/*.lock`. |
| **`SessionStart` skipped on `--resume`** | Medium | Resuming `1794d1d2` skipped `SessionStart` (`VERIFIED`). | Track active sessions from `PreInvocation` and `conversation_summaries.db`, not solely `SessionStart`. |
| **Hook `process_cwd` trap & payload omissions** | Medium | Hook `cwd` is the directory containing `hooks.json`, not `payload.cwd`; hook payloads omit assistant text (`PostInvocation`/`Stop`) and tool stdout (`PostToolUse`). | Always write/configure absolute paths in `hooks.json`; read `transcriptPath` (`transcript_full.jsonl`) and `steps/<idx>/output.txt` for text/results. |
| **App version & CLI/IDE URI divergence** | Medium | Antigravity 2.0 (`2.21.0`) is 15 minor versions behind `2.36.0`; IDE uses `file:///d%3A/...` while CLI uses `file:///d:/...`; CLI initializes `last_modified_time` to `0001-01-01`. | Match both URI encodings, sort active statuses before timestamps, and monitor both `antigravity` and `antigravity-cli` if user uses CLI too. |
| **Waiting-state ambiguity (`WAITING_FOR_APPROVAL`, `ARTIFACT_REVIEW`)** | Medium | IDE/App `conversation_summaries.db` has no dedicated `WAITING_*` enum (`status` stays `CASCADE_RUN_STATUS_RUNNING`). Interactive approval/artifact-review pauses and display-off DPMS were not triggered in UI. | Detect `WAITING_FOR_USER_INPUT` via trailing `ask_question` step; treat long-stalled `PreToolUse` / non-auto tools cautiously (never claim certainty when unverified). |
| **Windows Modern Standby / Sleep** | High | If Windows enters Sleep/Modern Standby when the lid closes or idle timer triggers, Python monitors and local agents pause regardless of hook configuration (`INFERRED`). | Configure laptop AC power plan to turn display off without sleeping during unattended runs, and emit a heartbeat/stale warning (`OFFLINE`/`UNKNOWN`) if no updates occur. |
