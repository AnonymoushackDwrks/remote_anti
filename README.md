# Antigravity Companion (Stage 1)

Production-oriented monitoring service, Antigravity adapter, persistent notification engine, authenticated HTTPS/WSS communication layer, and lightweight Android companion for Google Antigravity on Windows.

Stage 1 delivers real-time agent state tracking and minimal-metadata mobile alerts across workspaces without modifying Antigravity's internal databases or execution policies.

## What Stage 1 Monitors

- **Platforms**: Antigravity IDE, Antigravity 2.0 Desktop, and standalone `agy` CLI (`antigravity` & `antigravity-cli` data directories).
- **14 Normalized States**: `IDLE`, `RUNNING`, `GENERATING_RESPONSE`, `EXECUTING_TOOL`, `WAITING_FOR_USER_INPUT`, `WAITING_FOR_APPROVAL`, `WAITING_FOR_ARTIFACT_REVIEW`, `BACKGROUND_TASK_RUNNING`, `RESPONSE_COMPLETED`, `TASK_COMPLETED`, `CANCELLED`, `ERROR`, `OFFLINE`, `UNKNOWN` (with `confirmed` / `inferred` / `uncertain` confidence).
- **7 Notification Categories (A–G)**:
  - `A`: `response_completed` (distinguishes active background tasks and incomplete checklists)
  - `B`: `task_completed` (only on verified/idle completion, never on `Stop(fullyIdle=false)`)
  - `C`: `user_input_required` (`ask_question`)
  - `D`: `approval_required` (`confirmed` permission blob vs `possible_attention_required` stalled execution)
  - `E`: `error` (`terminal` vs `recoverable`; recoverable tool errors suppressed by default)
  - `F`: `cancellation`
  - `G`: `connection_lost` (Android heartbeat loss + service shutdown/health warnings)

## Quickstart (Windows)

### 1. Environment & Dependencies

Requires Python `>=3.11` (verified on Python `3.14.2` on Windows 11). From `<repo_root>`:

```powershell
# Optional: create/activate a virtual environment, or use your Python environment
pip install -e .[dev]
# Or run directly from <repo_root> without installing (pyproject.toml sets pythonpath = ["."])
python -m antigravity_companion doctor
```

Runtime data, SQLite store (`companion.db`), spool files (`spool/`), rotating logs (`logs/companion.log`), and self-signed TLS certs (`certs/`) are stored outside the repository in `%LOCALAPPDATA%\AntigravityCompanion\` (override with `AGY_COMPANION_DATA_DIR`).

### 2. Generate Credentials & TLS Pairing Payload

```powershell
python -m antigravity_companion pair
```

This generates a random Bearer token, HMAC-SHA256 secret, and self-signed TLS certificate (`cert_sha256` fingerprint), saves `%LOCALAPPDATA%\AntigravityCompanion\config.json` and `pairing.json`, and detects your Tailscale IPv4 or LAN IP automatically. Keep `pairing.json` private.

For reference defaults without secrets, see `config.example.json`.

### 3. Install Global Antigravity Hooks (Safe Merge + Backup)

Preview changes first without touching disk:

```powershell
python scripts/install_hooks.py --dry-run
```

Apply the global hook installation (creates a timestamped backup `hooks.json.bak.<timestamp>` if `<USERPROFILE>\.gemini\config\hooks.json` exists, and preserves all unrelated hook groups):

```powershell
python scripts/install_hooks.py --yes
```

By default, 5 verified non-interfering events are installed: `SessionStart`, `PreInvocation`, `PostInvocation`, `PostToolUse`, `Stop`. `PreToolUse` is omitted by default (opt-in only via `--include-pretooluse`, using the verified zero-byte stdout pass-through contract).

Verify hook status:

```powershell
python -m antigravity_companion hooks status
```

### 4. Start the Monitoring Service

```powershell
python -m antigravity_companion run
# Optional Windows system tray icon:
python -m antigravity_companion run --tray
```

Other helpful CLI commands:

- `python -m antigravity_companion status` — show tracked conversations & compatibility
- `python -m antigravity_companion snapshot` — inspect live Antigravity adapter state (read-only)
- `python -m antigravity_companion test-notify --toast` — verify notification pipeline
- `python -m antigravity_companion.engine.monitor_loop --once` — M1 terminal diagnostic scan

### 5. Android Companion Pairing

1. Build/install the Android project from `android/` (requires JDK 17 + Android SDK `compileSdk 35`; see `STAGE1_STATUS.md`).
2. Ensure phone and laptop share either the same Wi-Fi LAN or your Tailscale WireGuard mesh (`tailscale up`).
3. Open **Settings** in the Android app, tap **Paste Pairing JSON** to import the JSON from `pairing.json` (generated in step 2), tap **Save & Connect**, and tap **Test Connection**.
4. Configure per-category sound, vibration, LED/flash, priority, Quiet Hours, recoverable-error alerts, and subagent alerts.

## Background Operation & Display-Off Guidance

The service runs independently of window focus (Antigravity minimized or backgrounded).

### Optional Interactive-Logon Startup Task

To launch the service automatically when you sign in to Windows (runs in interactive session `WinSta0\Default` with `%USERPROFILE%` and optional tray/toast access — never Session 0):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_startup.ps1 -WhatIf
powershell -ExecutionPolicy Bypass -File .\scripts\install_startup.ps1 -Apply -Tray
```

### Display Off Without Sleep (Manual Windows Guidance)

This project **never** modifies Windows power settings automatically. To let your laptop turn off its screen while keeping Antigravity and the monitoring service running:

1. Open **Windows Settings -> System -> Power & battery -> Screen, sleep, & hibernate timeouts** (or Control Panel -> Power Options).
2. Under **Plugged in (AC)**:
   - Set **Turn my screen off after** to your preferred idle time (e.g., `5 minutes`).
   - Set **Make my device sleep after** to **Never** (when plugged in).
3. **Important Sleep Caveat**: When Windows enters Sleep or Hibernation, CPU execution and network sockets pause—both Antigravity agents and Antigravity Companion stop executing until wake.

## Uninstallation

```powershell
# 1. Remove only antigravity-companion entries from hooks.json (creates backup; removes empty hooks.json)
python scripts/uninstall_hooks.py --yes

# 2. Remove optional Windows Scheduled Task (if installed)
powershell -ExecutionPolicy Bypass -File .\scripts\uninstall_startup.ps1 -Apply

# 3. Optional: remove runtime data directory
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\AntigravityCompanion"
```
