# Antigravity Notifier — Phase 0: Technical Discovery Report

**Audit Date:** 2026-12-01 (Asia/Calcutta, +05:30)  
**Target Workspace:** `d:\remote_anti` (sandboxed test workspaces: `d:\remote_anti\sandbox_ws`, `d:\remote_anti\sandbox_ws2`)  
**Scope:** Read-only technical feasibility discovery on the actual installed Windows Antigravity environment. No mobile app, remote control, binary patching, credential extraction, or destructive edits performed.

---

## 1. Executive Summary

This machine hosts **four distinct Antigravity surfaces** (`Antigravity IDE`, `Antigravity 2.0`, `agy` CLI/Hub, and `google-antigravity` Python SDK) whose backends have converged onto a unified data directory (`%USERPROFILE%\.gemini\antigravity`) and SQLite + JSONL storage engine:

1. **Primary verified finding — Hybrid Hook + Read-Only Local Store is the simplest, most reliable production architecture.**
   - **Lifecycle hooks (`hooks.json`)** are `VERIFIED` across both standalone CLI (`agy -p`, `agy acp`) and the live **Antigravity IDE Hub** (`agy.exe --hub --app_data_dir=antigravity`). They deliver push-based, low-latency (~109 ms per Python invocation) event triggers for `SessionStart`, `PreInvocation`, `PostInvocation`, `PreToolUse`, `PostToolUse`, and `Stop`—with `Stop.fullyIdle` solving the background-task false-completion trap.
   - **Hooks alone are insufficient** for full monitoring: `PostInvocation` and `Stop` do **not** include the assistant's text response, `PreToolUse` returning `{}` unexpectedly **denies** tools (must output 0 bytes / empty stdout for pass-through), `SessionStart` does **not** fire on `--resume`, and abrupt interrupts (`CTRL_BREAK_EVENT`) or headless permission denials terminate **without firing `Stop`**.
   - **Read-only local storage** (`conversation_summaries.db`, `conversations/<cid>.db`, `brain/<cid>/.system_generated/logs/transcript.jsonl`, and OS-locked `presence/<cid>.lock`) fills every gap: live step progress, `update_steps` task checklists, assistant response text, error codes (`db_status=7`), cancellation markers (`db_status=6`), and crash/orphan detection (`presence/*.lock` unlocked despite stale `CASCADE_RUN_STATUS_RUNNING`).

2. **Critical Windows-specific discovery — Antigravity IDE native Windows Toast notifications are broken on this host.**
   - Code inspection of `extensions\agy\vscode\extension.js` (`VERIFIED`) shows `showWindowsNotification` searches `Get-StartApps` for `Microsoft.VisualStudioCode` or `*Visual Studio Code*` and silently exits (`exit 1`) if neither exists. Because this host only registers `Google.Antigravity` and `Google.AntigravityIDE` (`VERIFIED`), **relying on Windows Toast interception for IDE monitoring will fail**. By contrast, Antigravity 2.0 (`v2.21.0`) uses Electron `new Notification()` (`dist/ipcHandlers.js`, `VERIFIED` in `app.asar`).

3. **Critical artifact discovery — Legacy `task.md` / `implementation_plan.md` files are no longer the primary progress store.**
   - Across 33+ conversations in `.gemini\antigravity\brain`, `task.md` and `implementation_plan.md` stopped appearing after April 2026 (`latest_mtime`: `2026-04-12` / `2026-04-22`). Modern Antigravity (`agy 1.5.20`, `lsVersion 2.36.0`) records structured checklists via the `update_steps` tool directly in `transcript.jsonl` (`VERIFIED`).

---

## 2. Installed Environment Identification

| Component | Installed Version / Build | Install / Binary Path | Latest Official Docs (`changelog.md`) | Parity Status |
|---|---|---|---|---|
| **Antigravity IDE** | `2.8.0` (VS Code `1.107.0`, Electron `39.2.3`, builtin `google-antigravity` ext `1.12.0`) | `C:\Users\Dwaragesh k\AppData\Local\Programs\Antigravity IDE\Antigravity IDE.exe` | `v2.8.0` (Nov 19, 2026) (`DOCUMENTED`) | **Up to date** (`VERIFIED`) |
| **Antigravity CLI / Hub (`agy`)** | `1.5.20` (bundled LS reports `lsVersion: 2.36.0` / `cli-2.36.0`) | `C:\Users\Dwaragesh k\.gemini\bin\agy.exe` (manifest: `agy.version.json`) | `v1.5.16` (Nov 24, 2026) (`DOCUMENTED`) | **Newer than public CLI changelog** (`VERIFIED`) |
| **Antigravity 2.0 Desktop App** | `2.21.0` (`2.21.0.0`, `language_server.exe` binary bundled) | `C:\Users\Dwaragesh k\AppData\Local\Programs\Antigravity\Antigravity.exe` | `v2.36.0` (Nov 27, 2026) (`DOCUMENTED`) | **Behind by 15 minor versions** (`VERIFIED`) |
| **Antigravity Python SDK** | `google-antigravity 0.1.21` (with `bin\localharness.exe`) | `C:\Users\Dwaragesh k\AppData\Local\Python\pythoncore-3.14-64\Lib\site-packages\google\antigravity` | `v0.1.24` (Nov 16, 2026) (`DOCUMENTED`) | **3 versions behind** (lacks `beta.workflows` & `gemini-4-hydrogen` default) (`VERIFIED`) |
| **Python Runtime** | `3.14.2` (64-bit) | `C:\Users\Dwaragesh k\AppData\Local\Python\pythoncore-3.14-64\python.exe` | — | Operational (`VERIFIED`) |

### Running Processes & Responsibilities (Observed Live)

- `Antigravity IDE.exe` (`PID 4300` main; `crashpad-handler`, `gpu-process`, `NetworkService`, `AudioService`, `renderer` windows, `node.mojom.NodeService` extension hosts `PID 9496`, `28444`, etc.): Desktop IDE shell & extension host (`VERIFIED`).
- `agy.exe --hub --hub-port=63294 --app_data_dir=antigravity --add-dir=d:\remote_anti` (`PID 8008`, child of `Antigravity IDE.exe` `PID 28444`) and `agy.exe --hub --hub-port=60191 ...` (`PID 14568`, child of `PID 9496`): Active agent hubs serving Connect HTTP+JSON & HTTPS RPCs on `127.0.0.1` (`VERIFIED`).
- `Antigravity.exe` (`v2.21.0`): **Not running** during discovery; when active, spawns `resources\bin\language_server.exe --app_data_dir antigravity` (`VERIFIED` via `app.asar` `dist/languageServer.js` & `AppData\Roaming\Antigravity\logs\language_server.log`).
- Note on migration: `C:\Users\Dwaragesh k\.gemini\antigravity-ide\.ide_migration` (dated `2026-10-29`) consolidated Antigravity IDE agent storage into `%USERPROFILE%\.gemini\antigravity` (`VERIFIED` in `exthost.log` & `--app_data_dir=antigravity` process args). Consequently, **live `hooks.md` documentation claiming IDE resolves `<app_data_dir>` to `~/.gemini/antigravity-ide` is outdated for this migrated installation**; it resolves to `~/.gemini/antigravity` (`VERIFIED` in IDE hub payload `79fa0bee`).

### Relevant Configuration & API Surfaces

- **Global Customization Config**: `C:\Users\Dwaragesh k\.gemini\config\config.json` (exists; sets `autoExecutionPolicy: "CASCADE_COMMANDS_AUTO_EXECUTION_EAGER"`, `artifactReviewMode: "ARTIFACT_REVIEW_MODE_TURBO"`), `projects\*.json` (maps UUIDs like `72bba449-e389-4d55-bbfa-2dd4d0b7c393` to `file:///d%3A/remote_anti`), `mcp_config.json` (0 B).
- **Hooks Config**: No global `~/.gemini/config/hooks.json` existed prior to audit (and temporary test file was deleted and verified absent post-test). Workspace sandbox hook verified at `d:\remote_anti\sandbox_ws\.agents\hooks.json`.
- **Official Public APIs / Protocols**:
  1. **Lifecycle Hooks (`hooks.json`)**: `VERIFIED` in CLI & IDE Hub.
  2. **Antigravity CLI (`agy -p --output-format stream-json`)**: `VERIFIED` NDJSON streaming (`init`, `step_update`, `result`).
  3. **Agent Client Protocol (`agy acp`)**: `VERIFIED` JSON-RPC 2.0 over stdio (`initialize`, `session/new`, `session/list`, `session/prompt`, `session/update`, `session/request_permission`, `session/cancel`).
  4. **`ConversationService` (Connect HTTP+JSON)**: `DOCUMENTED` in builtin `conversations` skill for agent-spawned tools/scripts (`ANTIGRAVITY_LS_ADDRESS` + `ANTIGRAVITY_CSRF_TOKEN`); `VERIFIED` from agent shell (`GetConversation`, `CreateConversation` -> `200 OK`). **Not** a public external API (requires reading `daemon/hub_*.json` CSRF token).
  5. **Python SDK (`google-antigravity`)**: Spawns its own isolated `localharness.exe` over WebSocket (`VERIFIED` in `local_connection.py`); **cannot** attach to external Antigravity IDE/App/CLI conversations (`UNSUPPORTED` for external monitoring).

---

## 3. Recommended Production Architecture (Simplest Verified Design)

Based exclusively on verified capabilities on this host, **Antigravity Notifier** should use a **Two-Tier Read-Only + Hook Push Architecture** (stdlib Python):

1. **Primary Event Trigger — Non-Interfering Global `~/.gemini/config/hooks.json` (`VERIFIED`)**:
   - Registers `SessionStart`, `PreInvocation`, `PostInvocation`, `PostToolUse`, and `Stop` (and optionally `PreToolUse` with **0-byte blank stdout**, **never** `{}` and **never** `"allow"`).
   - Hook script (`probe.py hook`-style lightweight writer) sanitizes and appends events to a local JSONL file / local named pipe / localhost UDP/HTTP event collector in `<120 ms` and immediately wakes the notifier daemon.
   - Emits immediate state triggers: `SessionStart`/`PreInvocation` -> `RUNNING`, `PostToolUse(error!="")` -> tool error alert, `Stop(fullyIdle=false)` -> `BACKGROUND_TASK_RUNNING`, `Stop(fullyIdle=true, terminationReason="NO_TOOL_CALL")` -> turn/task complete!
2. **State Reconciliation & Content Enrichment — Read-Only SQLite + JSONL Watcher (`VERIFIED`)**:
   - On hook wakeup (plus low-frequency 1–2 s fallback polling for crashed/aborted sessions or `ask_question` pauses where hooks don't fire):
     - Queries `~/.gemini/antigravity/conversation_summaries.db` (`?mode=ro`) ordered by active status first (never `last_modified_time DESC` alone, because newly started sessions initialize to `0001-01-01`).
     - Checks `presence/<cid>.lock` (OS exclusive file lock probe) + `agy.exe` / `language_server.exe` process existence to prevent stale `CASCADE_RUN_STATUS_RUNNING` false positives after crashes (`VERIFIED` via `cc1c3e46`).
     - Tails `brain/<cid>/.system_generated/logs/transcript.jsonl` to extract the latest user-facing response (`content` field on `PLANNER_RESPONSE`), `model`, and `update_steps` checklist progress.
     - Queries `conversations/<cid>.db` (`?mode=ro`, `steps` table) to distinguish `status=6` (`CANCELLED`), `status=7` (`ERROR`), and active steps (`status NOT IN (3, 6, 7)`).
3. **Why NOT use internal Hub RPCs, Windows Toasts, or UI Automation as primary sources**:
   - Hub RPC (`daemon/hub_*.json`) relies on extracting an internal `csrfToken` (`UNSUPPORTED` / fragile security boundary).
   - Windows Toasts (`wpndatabase.db`) fail silently on `Antigravity IDE` due to the `Microsoft.VisualStudioCode` AppID bug (`VERIFIED`).
   - UI Automation cannot inspect Chromium webview internals reliably and fails across isolated Windows desktops (`VERIFIED`).

---

## 4. Deliverables Index

- [CAPABILITY_MATRIX.md](file:///d:/remote_anti/CAPABILITY_MATRIX.md) — Required capability assessment table across all monitoring targets and 14 states.
- [DATA_SOURCE_MAP.md](file:///d:/remote_anti/DATA_SOURCE_MAP.md) — Verified paths, SQLite schemas, JSONL formats, update timing, and app data directory mappings.
- [HOOK_EVENT_REFERENCE.md](file:///d:/remote_anti/HOOK_EVENT_REFERENCE.md) — Empirically verified schemas, stdout non-interference contracts, invocation ordering, and doc discrepancies.
- [EXPERIMENT_RESULTS.md](file:///d:/remote_anti/EXPERIMENT_RESULTS.md) — Timestamped execution traces, conversation IDs, latency measurements, and explicit classification of tested vs untested cases.
- [SECURITY_AND_LIMITATIONS.md](file:///d:/remote_anti/SECURITY_AND_LIMITATIONS.md) — Security invariants, desktop isolation, false-completion edge cases, and unsupported boundaries.
- [probe.py](file:///d:/remote_anti/probe.py) — Python 3.14 standard-library-only non-interfering hook handler, snapshot diagnostic, and read-only live state watcher.
- [tested_global_hooks.json](file:///d:/remote_anti/tested_global_hooks.json) — Archival copy of the tested global `hooks.json` configuration (global `~/.gemini/config/hooks.json` was removed and verified absent).
