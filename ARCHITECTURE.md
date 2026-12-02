# Antigravity Companion — Stage 1 Architecture

Antigravity Companion is structured into five independent layers (**A–E**) connected through explicit normalized domain models and observer seams (`EventSink`, `NotificationProvider`). All Antigravity-specific paths, schemas, enum codes, and version quirks are isolated inside Layer A.

```text
  Antigravity (IDE / 2.0 Desktop / agy CLI)
    ├── Global Hooks ──▶ hook_entry.py (stdlib-only, <50ms) ──▶ spool/*.json + UDP wakeup
    ├── SQLite Stores (?mode=ro) ──▶ conversation_summaries.db, conversations/<cid>.db
    ├── JSONL Transcripts ──▶ brain/<cid>/.system_generated/logs/transcript.jsonl
    └── Presence Locks & Processes ──▶ presence/<cid>.lock + psutil process list
             │
             ▼
  [Layer A: antigravity_companion/adapter/]
             │ Normalized AdapterScanBatch / HookRecords
             ▼
  [Layer B: antigravity_companion/engine/ + storage/]
    ├── StateMachine (14 states, confidence, turn-anchored deterministic event_id)
    ├── MonitorLoop (watchdog + UDP wakeup, selective polling, EventSink dispatcher)
    └── CompanionStore (app-owned SQLite WAL: companion.db, 6 tables, bounded retention)
             │ EventSink (on_event, on_state_change, on_health_warning)
             ▼
  [Layer C: antigravity_companion/notifications/]
    ├── NotificationEngine (Categories A-G, dedup_key, quiet hours, filters)
    └── Retry Pump (exponential backoff: [2, 5, 15, 30, 60, 120]s, max 6 -> dead_letter)
             │ NotificationProvider
             ├── LocalTestProvider / WindowsToastProvider
             └── CommsDispatchProvider
                      │
                      ▼
  [Layer D: antigravity_companion/comms/]
    ├── FastAPI HTTPS + WSS Server (/api/v1/*, WS /ws/v1/events)
    ├── Auth (Bearer + X-Timestamp replay guard + HMAC-SHA256 canonical signing)
    └── HeartbeatTracker (4-state connection health evaluation)
                      │ HTTPS / WSS (LAN or Tailscale WireGuard)
                      ▼
  [Layer E: android/ (Kotlin Companion)]
    ├── CompanionForegroundService (WSS) + HeartbeatWorker (WorkManager catch-up)
    ├── TlsPinning (SHA-256 leaf pin) + AuthSigner (matching canonical HMAC-SHA256)
    ├── NotificationRepository (notification_id dedup) + ConnectionMonitor (local Cat G)
    └── ChannelManager (versioned cat_<name>_v<n> channels) + Home/Settings/History UI
```

## Layer A: Antigravity Adapter (`antigravity_companion/adapter/`)

- **`hook_handler.py` & `hook_entry.py`**: Strictly stdlib-only (`json`, `os`, `socket`, `sys`, `time`, `uuid`, `pathlib`, `re`). `antigravity_companion/__init__.py` and `adapter/__init__.py` remain empty/lazy so hook startup never imports `pydantic`, `psutil`, `sqlite3`, `watchdog`, or `fastapi`.
  - Enforces the verified non-interfering stdout contract: `PreToolUse` (opt-in only) writes **0 bytes** and exits `0`; `SessionStart`, `PreInvocation`, `PostInvocation`, `PostToolUse`, `Stop` write `{}` and exit `0`.
  - Redacts secret keys/values, truncates previews (`max_preview_len=300`), atomically writes `<spool_dir>/<ts>_<mono>_<pid>_<uuid8>.json.tmp` -> `.json` (FIFO capped at `max_spool_files=5000`), and sends a non-blocking UDP wakeup datagram (`timeout=0`, ignoring `OSError`).
- **`paths.py`**: Dynamically discovers `antigravity` and `antigravity-cli` (and `antigravity-ide` only if `.ide_migration` is absent), normalizes `workspace_uri` (`file:///d%3A/...` / `d:\...` -> `file:///d:/...`), and extracts `workspace_name`.
- **`compat.py`**: Detects Antigravity IDE (`package.json`), Antigravity 2.0 (`Antigravity.exe` file version via `pywin32`), `agy` CLI (`agy.version.json`, `daemon/hub_*.json` dropping `csrfToken`), and SQLite schema compatibility (`PRAGMA table_info`). Emits `degraded` / `incompatible` health warnings rather than silently reporting `IDLE`.
- **`sqlite_reader.py`**: Opens Antigravity DBs strictly with `?mode=ro` and bounded exponential lock retry (`retry_on_locked`). Orders active/non-idle rows first in `conversation_summaries.db`.
- **`transcript_reader.py`**: Incremental byte-offset reader with partial-line buffering and truncation/rotation detection (`size < byte_offset` resets cleanly to `0`). Extracts `PLANNER_RESPONSE` fields and structured `update_steps` checklist counts (never fabricating percentages).
- **`liveness.py`**: Inspects `presence/<cid>.lock` (`PermissionError` -> `"locked"`) and backend processes via `psutil.process_iter` (no PowerShell subprocesses, never inspects `environ`).

## Layer B: Normalized Models, State Machine & Persistence

- **14 Normalized States**: `IDLE`, `RUNNING`, `GENERATING_RESPONSE`, `EXECUTING_TOOL`, `WAITING_FOR_USER_INPUT`, `WAITING_FOR_APPROVAL`, `WAITING_FOR_ARTIFACT_REVIEW`, `BACKGROUND_TASK_RUNNING`, `RESPONSE_COMPLETED`, `TASK_COMPLETED`, `CANCELLED`, `ERROR`, `OFFLINE`, `UNKNOWN`, each paired with `StateConfidence` (`confirmed | inferred | uncertain`) and `state_reason`.
- **Turn-Anchored Deterministic Event IDs**:
  - `turn_anchor` is anchored to `initialNumSteps` (`PreInvocation`/`PostInvocation`), `step:{stepIdx}` (`PreToolUse`/`PostToolUse`), or the tracked turn start step count for `Stop`/`SessionStart`. This prevents duplicate suppression across turns when Antigravity resets `executionNum=0` and `invocationNum=0`.
  - Exact duplicate hook deliveries within the same turn produce identical SHA-256 `event_id`s and are suppressed before notification dispatch.
- **Reconciliation & Selective Polling (`monitor_loop.py`)**:
  - Polls per-conversation DBs and transcripts selectively for active, priority, hook-triggered, or signature-changed conversations.
  - Marks pre-existing idle conversations at startup with `is_historical_baseline=True` to prevent notification floods; reconciles stale `RUNNING` rows without live locks/processes to `OFFLINE`.
  - Commits events and conversation states to `companion.db` before deleting consumed `.json` spool files.
- **App-Owned SQLite WAL Store (`storage/db.py`)**: 6 tables (`events`, `conversation_states`, `notification_history`, `delivery_status`, `user_preferences`, `monitoring_checkpoints`) with bounded retention (`retention_days=14`, `max_events=20000`, `max_notifications=5000`).

## Layer C: Notification Engine (`antigravity_companion/notifications/`)

- Maps normalized events/transitions into Categories **A–G** with minimal metadata (`short_description <= 160` chars; never transmits prompts, code, terminal output, or full transcripts).
- Deduplicates via `dedup_key` against `notification_history`.
- Enforces `user_preferences`: per-category toggles, Quiet Hours (`HH:MM`–`HH:MM`, including midnight wrap), `notify_recoverable_errors` (default `false`), and `notify_subagents` (default `true`).
- Tracks per-provider `delivery_status` and retries transient failures with bounded backoff `[2, 5, 15, 30, 60, 120]` seconds (max `6` attempts before `dead_letter`).

## Layer D: Communication Layer (`antigravity_companion/comms/`)

### Transport Selection Rationale

| Option | Same Wi-Fi | Mobile Data | Cloud / Cost | Background / Doze | Verdict |
|---|---|---|---|---|---|
| Direct LAN HTTP/WS only | Yes | No | $0, zero cloud | Good via Foreground Service | Insufficient off-LAN |
| Firebase Cloud Messaging | Yes | Yes | External cloud project + keys | High-priority Doze wakeup | Violates no-external-cloud gate |
| **HTTPS/WSS (`FastAPI`) over LAN / Tailscale** | **Yes** | **Yes (Tailscale WireGuard)** | **$0, zero cloud** | **Foreground Service WS + WorkManager catch-up** | **Selected Single Stack** |

### Auth, TLS & Endpoints

- **Canonical Request Signing**: Authenticated HTTP endpoints and `WS /ws/v1/events` upgrade requests require:
  - `Authorization: Bearer <auth_token>`
  - `X-Timestamp: <unix_epoch_sec>` (`±300s` replay window)
  - `X-Signature: hex(HMAC-SHA256(hmac_secret, "{ts}\n{METHOD}\n{path}\n{body_sha256}"))`
- **TLS**: Self-signed certificate with SHA-256 leaf fingerprint pinning (`cert_sha256`) generated via `pair`. Plain HTTP/WS is restricted to localhost/Tailscale/LAN profiles.
- **Endpoints**: `GET /api/v1/health` (minimal unauthenticated liveness only), `GET /api/v1/status`, `GET /api/v1/heartbeat`, `GET /api/v1/notifications?since=&limit=`, `POST /api/v1/notifications/{id}/ack`, `GET/PUT /api/v1/preferences`, `WS /ws/v1/events`.
- **4-State Health Model**: `connected` (`<=45s`), `temporarily_unreachable` (`45s < age <= 180s` or offline phone/transient error), `monitoring_service_offline` (`>180s` while phone online, port closed, or `service_shutting_down` frame), `unknown` (unpaired).

## Layer E: Android Companion (`android/`)

- **Minimum / Target SDK**: `minSdk = 26`, `targetSdk = 35`, Kotlin + ViewBinding + Material 3 + OkHttp 4 + WorkManager.
- **Sync & Deduplication**: `CompanionForegroundService` (`dataSync`) maintains `WS /ws/v1/events`; `HeartbeatWorker` performs periodic 15-minute and connectivity-triggered HTTP catch-up via `/api/v1/notifications?since=`. `NotificationRepository` deduplicates by `notification_id`.
- **Versioned Notification Channels**: `ChannelManager` versions OS channels (`cat_<category>_v<n>`) when user preferences (sound, vibration, LED/flash, priority) change inside Settings, and respects OS DND / Quiet Hours via `setSilent(true)`.
- **Local Category G**: `ConnectionMonitor` emits a debounced (`30s`) local `connection_lost` alert once per disconnect episode when transitioning to `temporarily_unreachable` or `monitoring_service_offline`.
