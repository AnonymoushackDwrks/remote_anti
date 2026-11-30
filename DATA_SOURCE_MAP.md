# Antigravity Notifier — Local Data Source Map

All paths, schemas, encodings, and update behaviors below were inspected **read-only** on `2026-12-01` (Windows 11).

---

## 1. Root Directory Layout

| Directory | Purpose | Observed Active Host | Status |
|---|---|---|---|
| `%USERPROFILE%\.gemini\antigravity\` | Unified agent store for **Antigravity IDE** (`--app_data_dir=antigravity`) and **Antigravity 2.0** | Antigravity IDE (`PID 8008`, `14568`) | `VERIFIED` |
| `%USERPROFILE%\.gemini\antigravity-cli\` | Standalone **Antigravity CLI** (`agy -p`, `agy acp`) store (created on first standalone CLI run) | `agy.exe -p` / `agy.exe acp` | `VERIFIED` |
| `%USERPROFILE%\.gemini\antigravity-ide\` | Legacy pre-migration IDE store; contains `.ide_migration` (`2026-10-29`) | Inactive (migrated) | `VERIFIED` |
| `%USERPROFILE%\.gemini\config\` | Global `config.json`, `mcp_config.json`, `plugins\`, `sidecars\`, `projects\*.json`, optional `hooks.json` | All surfaces | `VERIFIED` |
| `%APPDATA%\Antigravity IDE\` | VS Code / Electron host user data (`User\settings.json`, `globalStorage\state.vscdb`, `workspaceStorage\<hash>\state.vscdb`, `logs\`) | `Antigravity IDE.exe` | `VERIFIED` |
| `%APPDATA%\Antigravity\` | Antigravity 2.0 Electron user data (`Preferences`, `Local State`, `app_storage.json`, `logs\main.log`, `logs\language_server.log`) | `Antigravity.exe` (last active Oct 8, 2026) | `VERIFIED` |
| `%LOCALAPPDATA%\Programs\Antigravity IDE\` | Antigravity IDE binaries (`Antigravity IDE.exe`, `resources\app\extensions\agy\`) | Installed (`2.8.0`) | `VERIFIED` |
| `%LOCALAPPDATA%\Programs\Antigravity\` | Antigravity 2.0 binaries (`Antigravity.exe`, `resources\app.asar`, `resources\bin\language_server.exe`) | Installed (`2.21.0`) | `VERIFIED` |
| `%LOCALAPPDATA%\Microsoft\Windows\Notifications\wpndatabase.db` | Windows WPN notification store; has handlers `Google.Antigravity` (`358`) and `Google.AntigravityIDE` (`453`) | Windows OS | `VERIFIED` |

---

## 2. Primary Agent Data Stores (`<app_data_dir>` = `antigravity` or `antigravity-cli`)

### 2.1 `conversation_summaries.db` (SQLite, WAL mode)
- **Path**: `%USERPROFILE%\.gemini\<app_data_dir>\conversation_summaries.db` (accompanied by `-wal` / `-shm`).
- **Tables**:
  - `conversation_summaries` (`157` rows in `antigravity`):
    `conversation_id` (PK), `title`, `preview`, `step_count`, `last_modified_time` (`datetime`), `workspace_uris` (JSON array string), `status`, `source`, `project_id`, `agent_name`, `parent_conversation_id`, `nesting_depth`, `battle_id`, `winning_conversation_id`, `not_fully_idle` (numeric `0`/`1`), `killed` (numeric `0`/`1`), `last_user_input_time`, `last_user_input_step_index`, `app_data_dir`, `raw_summary` (protobuf `blob`), `group_id`.
  - `conversations_fts` (FTS5 virtual table indexing `title`, `workspace`, `project`, `user_body`, `agent_body`).
  - `conversation_parents` (`conversation_id`, `parent_id`).
- **Observed `status` values (`VERIFIED`)**:
  - `'CASCADE_RUN_STATUS_RUNNING'` (`not_fully_idle=1` while active)
  - `'CASCADE_RUN_STATUS_IDLE'` (`not_fully_idle=0` when idle, OR `not_fully_idle=1` if background tasks active)
- **Critical format & timing quirks (`VERIFIED`)**:
  - **URI mismatch**: IDE Hub writes percent-encoded drive colons (`["file:///d%3A/remote_anti"]`), whereas CLI writes unencoded colons (`["file:///d:/remote_anti/sandbox_ws"]`).
  - **Initial timestamp quirk**: Newly created CLI conversations start with `last_modified_time = '0001-01-01 00:00:00+00:00'`. Sorting by `last_modified_time DESC LIMIT N` drops active runs behind older completed sessions.
  - **Stale status on crash**: Abruptly killed sessions (e.g., `cc1c3e46` on timeout) remain stuck at `status='CASCADE_RUN_STATUS_RUNNING', not_fully_idle=1` indefinitely.

### 2.2 Per-Conversation Database (`conversations/<cid>.db`, SQLite WAL)
- **Path**: `%USERPROFILE%\.gemini\<app_data_dir>\conversations\<cid>.db` (legacy sessions before current architecture used binary `.pb` protobuf files: 59 `.pb` vs 101 `.db` in `antigravity\conversations\`).
- **Tables**:
  - `trajectory_meta` (`trajectory_id` PK, `cascade_id`, `trajectory_type`, `source`)
  - `steps` (`idx` PK, `step_type` integer, `status` integer, `has_subtrajectory`, `metadata` blob, `error_details` blob, `permissions` blob, `task_details` blob, `render_info` blob, `step_payload` blob, `step_format`)
  - `gen_metadata`, `executor_metadata`, `parent_references`, `trajectory_metadata_blob`, `battle_mode_infos`
- **Verified integer enum mappings (`VERIFIED` by correlating with `transcript.jsonl` & `stream-json`)**:
  - `step_type`: `14` = `USER_INPUT`, `15` = `PLANNER_RESPONSE`, `101` = `SYSTEM_MESSAGE`, `132` = `GENERIC` (tool execution / result).
  - `status`: `1` = `PENDING` / `QUEUED`, `2` = `RUNNING` / `ACTIVE`, `3` = `DONE`, `6` = `CANCELLED` (observed in `a385c4f0` after `CTRL_BREAK_EVENT`), `7` = `ERROR` (paired with non-NULL `error_details`, observed in `e3cad7d2`, `c8259030`, and step 133).
- **Update frequency**: Updated in real time per step transition (with active WAL `-wal` writes even slightly ahead of `transcript.jsonl`).

### 2.3 Conversation Transcripts (`transcript.jsonl` & `transcript_full.jsonl`)
- **Path**: `%USERPROFILE%\.gemini\<app_data_dir>\brain\<cid>\.system_generated\logs\transcript.jsonl` (compact) and `transcript_full.jsonl` (untruncated), plus rotated 100 KB chunks in `chunks\transcript\00000000.jsonl`, etc.
- **Format**: UTF-8 JSONL (one JSON object per step).
- **Observed keys (`VERIFIED`)**: `step_index`, `source` (`USER_EXPLICIT`, `MODEL`, `SYSTEM`), `type` (`USER_INPUT`, `PLANNER_RESPONSE`, `GENERIC`, `SYSTEM_MESSAGE`), `status` (`DONE`, `RUNNING`, `ERROR`), `created_at` (RFC 3339 UTC), `model`, `input_tokens`, `cache_read_tokens`, `output_tokens`, `thinking`, `content` (**note: response text is in `content`, NOT `text`**), `tool_calls` (`[{"name": ..., "args": ...}]`), `truncated_fields` (present in `transcript.jsonl` when a field was truncated; full text resides on the corresponding line of `transcript_full.jsonl`).
- **Discrepancy noted (`VERIFIED`)**: Hook payloads put `transcript_full.jsonl` in `transcriptPath`, whereas `hooks.md` examples cite `transcript.jsonl`.

### 2.4 Step Outputs & Artifacts (`brain/<cid>/`)
- **Tool outputs**: `brain\<cid>\.system_generated\steps\<step_idx>\output.txt` (stores full command stdout/exit code/tool output, e.g., test runner output).
- **Subagent messages**: `brain\<cid>\.system_generated\messages\*.json` and `read.json`.
- **Structured task progress**:
  - **Current mechanism (`VERIFIED`)**: `update_steps` tool calls inside `transcript.jsonl` (`tool_calls[].args.steps`, JSON array of `{"status": "pending|in_progress|done|skipped|failed", "title": "..."}`) and `PreToolUse`/`PostToolUse` hook payloads.
  - **Legacy artifacts (`VERIFIED` historical decline)**: `task.md`, `implementation_plan.md`, `walkthrough.md` (+ `*.metadata.json`) exist in only 6–9 older conversations and **stopped appearing after April 2026** (`2026-04-12` / `2026-04-22`), except when an agent explicitly writes a file with `ArtifactMetadata`.

### 2.5 Presence Locks, Annotations, Metadata & Logs
- **`presence\<cid>.lock`** (`VERIFIED` in `antigravity` & `antigravity-cli`): 0-byte file held with an OS exclusive lock (`PermissionError` / Win32 sharing violation on `open(..., "rb")`) while the conversation process is live; readable/unlocked when idle/dead.
- **`annotations\<cid>.pbtxt`** (`VERIFIED`): Protobuf text format containing `title:"..."` and `last_user_view_time:{seconds:... nanos:...}`.
- **`daemon\hub_<port>.json`** (`VERIFIED` in `antigravity`): Internal discovery JSON containing `pid`, `httpPort`, `httpsPort`, `lsVersion`, and `csrfToken` (internal secret—do not extract in external notifier).
- **`cache\conversation_metadata.json`** (`VERIFIED` in `antigravity-cli`): JSON summary cache (`ID`, `Title`, `Preview`, `NumSteps`, `WorkspaceURIs`, `ProjectID`, `PermissionPreset`, `AgentMode`).
- **`cli.log` & `log\cli-*.log`** (`VERIFIED`): Go glog-formatted backend logs (`llm_monitor.go`, `runner.go`, `manager.go`, `server.go`).
- **`%USERPROFILE%\.gemini\config\projects\<project_uuid>.json`** (`VERIFIED`): Maps `projectId` to `name` and `projectResources.resources[].folderUri`.

---

## 3. Host IDE & OS Data Stores

- **IDE Workspace Mapping**: `%APPDATA%\Antigravity IDE\User\workspaceStorage\<hash>\workspace.json` maps workspace hash to folder URI (`{"folder": "file:///d%3A/remote_anti"}`), and its sibling `state.vscdb` (`ItemTable`) stores `google.google-antigravity` -> `{"lastConversationId":"<cid>"}` (`VERIFIED`).
- **IDE Global State**: `%APPDATA%\Antigravity IDE\User\globalStorage\state.vscdb` (`ItemTable`) records `antigravity.notification.agent-finished-<cid>-<ts>` entries when IDE finishes turns (`VERIFIED`).
- **IDE Extension Logs**: `%APPDATA%\Antigravity IDE\logs\<session>\window<N>\exthost\output_logging_*\1-Antigravity LS.log` logs webview/extension postmessage-RPC traffic (`OnDidStartConversation`, `OnDidSendChatMessage`, `OnDidChangeConversations`, `ShowBrowserNotification`), though response payloads are `{}` (`VERIFIED`).
