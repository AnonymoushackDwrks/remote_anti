# Antigravity Companion — Testing & Baseline Measurements

## 1. Automated Test Suite

Run the complete Python test suite (`54` tests across `7` test modules; zero modifications to global `~/.gemini/config/hooks.json`, Windows Task Scheduler, or power settings):

```powershell
python -m pytest -v
```

| Test Module | Tests | Scope |
|---|---|---|
| `tests/test_adapter.py` | 10 | URI normalization, dynamic `app_data_dir` discovery, stdlib-only hook import gate, `PreToolUse` 0-byte stdout & `<120 ms` latency, malformed hook input, SQLite `?mode=ro` lock retry, incremental JSONL partial/truncated recovery, presence lock & daemon `csrfToken` stripping, schema compatibility |
| `tests/test_storage.py` | 5 | SQLite WAL store, idempotent event dedup, state persistence, checkpoints, bounded retention pruning |
| `tests/test_state_machine.py` | 14 | All 14 states, confidence levels, multi-turn `executionNum=0` reset, dual-`Stop` background execution, `update_steps` checklist vs incomplete checklist, missing `Stop`, stale `RUNNING`, startup baseline suppression, WAL `-shm` idle-spin regression & `MonitorLoop` wakeup filtering |
| `tests/test_notifications.py` | 9 | Categories A–G mapping, minimal metadata (`<=160` chars), `dedup_key`, Quiet Hours, recoverable-error & subagent filters, exponential backoff `[2, 5, 15, 30, 60, 120]`s to `dead_letter`, `WindowsToastProvider` |
| `tests/test_comms.py` | 6 | Bearer + HMAC-SHA256 + timestamp replay rejection, unauthenticated `/api/v1/health` minimal exposure, WS push & reconnect catch-up, `/api/v1/preferences` sync, 4-state `HeartbeatTracker` |
| `tests/test_service_integration.py` | 3 | Full `hook_entry.py` -> spool -> `CompanionServiceRunner` -> TLS/WSS push E2E, multi-workspace isolation, restart zero-duplicate, CLI subcommands (`pair`, `test-notify`, `status`, `snapshot`, `doctor`, `hooks status`, `run`, `--plain-http`), missing TLS file fail-fast guard |
| `tests/test_scripts_and_hygiene.py` | 7 | `install_hooks.py` / `uninstall_hooks.py` dry-run, non-interactive abort, backup, preserved groups, empty-file cleanup, `.ps1` safety gates, `.gitignore`, secretless `config.example.json`, personal path scan, Phase 0 preservation |

### Android Unit Tests (`android/`)

4 JUnit 4 test suites are authored under `android/app/src/test/java/com/antigravity/companion/` (`AuthSignerTest.kt`, `ConnectionStateTest.kt`, `NotificationHistoryTest.kt`, `QuietHoursAndChannelTest.kt`). Once JDK 17 and Android SDK (`compileSdk 35`) are installed:

```powershell
cd android
.\gradlew.bat testDebugUnitTest
.\gradlew.bat assembleDebug
```

---

## 2. Verification Matrix (24 Scenarios from `s1.txt` Section 15)

| # | Scenario | Verification Type | Target / Evidence |
|---|---|---|---|
| 1 | Normal response completion | Automated | `test_state_machine.py` (`RESPONSE_COMPLETED`, `confirmed`) |
| 2 | Multi-step coding task | Automated | `test_state_machine.py` (`update_steps` complete -> `TASK_COMPLETED`, incomplete -> `RESPONSE_COMPLETED`) |
| 3 | Background terminal execution | Automated | `test_state_machine.py` (`Stop(fullyIdle=False)` -> `BACKGROUND_TASK_RUNNING` -> `Stop(fullyIdle=True)` -> `TASK_COMPLETED`) |
| 4 | Agent question (`ask_question`) | Automated | `test_state_machine.py`, `test_notifications.py` (`WAITING_FOR_USER_INPUT` -> Category C) |
| 5 | Interactive command approval | Automated + Manual | `test_state_machine.py` (`permissions` blob `confirmed` + stalled `step_type=132, status=2` `possible_attention_required`) + Section 3.1 |
| 6 | Artifact review | Automated (heuristic) + Manual | `test_state_machine.py` (`WAITING_FOR_ARTIFACT_REVIEW`, `uncertain`) + Section 3.1 (`TURBO` mode unsupported) |
| 7 | Manual cancellation | Automated | `test_state_machine.py`, `test_notifications.py` (`Stop(USER_CANCELED)` + missing-`Stop` `status=6` / `killed=1` -> Category F) |
| 8 | Recoverable tool error | Automated | `test_state_machine.py`, `test_notifications.py` (suppressed by default; notifies when enabled) |
| 9 | Terminal execution failure | Automated | `test_state_machine.py`, `test_notifications.py` (`Stop(ERROR)` + DB `status=7` -> Category E) |
| 10 | Two+ simultaneous conversations | Automated | `test_state_machine.py`, `test_service_integration.py` (isolated state contexts) |
| 11 | Multiple workspaces | Automated | `test_adapter.py`, `test_service_integration.py` (URI normalization across `file:///d%3A/...` & `file:///d:/...`) |
| 12 | Minimized Antigravity | Automated (headless) + Manual | `test_service_integration.py` + Section 3.2 |
| 13 | Laptop display off without sleep | Manual | Section 3.3 (Power settings never modified automatically) |
| 14 | Antigravity restart | Automated | `test_state_machine.py` (stale `RUNNING` + unlocked -> `OFFLINE`; new session tracks live) |
| 15 | Monitoring service restart | Automated | `test_storage.py`, `test_service_integration.py` (0 duplicate completion alerts) |
| 16 | Phone network disconnect & reconnect | Automated | `test_comms.py`, `ConnectionStateTest.kt` (4-state transition + `/api/v1/notifications?since=` catch-up) |
| 17 | Duplicate hook events | Automated | `test_state_machine.py`, `test_notifications.py` (turn-anchored `event_id` & `dedup_key`) |
| 18 | Missing `Stop` event | Automated | `test_state_machine.py` (`RUNNING` -> `IDLE(step=3)` -> `RESPONSE_COMPLETED`, `inferred`) |
| 19 | Malformed hook payload | Automated | `test_adapter.py` (exit `0`, `{}` stdout, `parse_error` captured in spool) |
| 20 | Temporary SQLite lock | Automated | `test_adapter.py` (`retry_on_locked` recovers cleanly) |
| 21 | Partial or truncated JSONL record | Automated | `test_adapter.py` (partial-line buffer + offset reset on truncation) |
| 22 | Service unavailable during hook | Automated | `test_adapter.py`, `test_service_integration.py` (exit `0`, spool queued, drained on startup) |
| 23 | Existing conversations on startup | Automated | `test_state_machine.py`, `test_service_integration.py` (`is_historical_baseline=True`, 0 flood) |
| 24 | Real Android delivery (screen locked) | Wire E2E + Manual | `test_service_integration.py` (TLS/WSS) + Section 3.4 |

---

## 3. Manual Verification Steps (Interactive & Hardware Scenarios)

### 3.1 Scenarios 5 & 6 — Interactive Approval & Artifact Review (Desktop/IDE)
1. Start the service: `python -m antigravity_companion run`.
2. In Antigravity IDE/Desktop with terminal approval enabled (not `TURBO`), trigger a command requiring user approval.
3. Wait `>15s` (`approval_stall_sec`) without clicking Approve; confirm `python -m antigravity_companion status` shows `WAITING_FOR_APPROVAL` (`confirmed` if `permissions` blob is present, or `uncertain` / `possible_attention_required` on stall) and emits a Category D alert.
4. For Planning-mode artifact review: if paused after `write_to_file` with `ArtifactMetadata`, verify `possible_attention_required` behavior; note that under `TURBO` mode no dedicated DB/hook marker exists (see `STAGE1_STATUS.md`).

### 3.2 Scenario 12 — Minimized Antigravity / Backgrounded Window
1. Start `python -m antigravity_companion run` and install hooks (`python scripts/install_hooks.py --yes`).
2. Start a multi-step prompt in Antigravity, then immediately minimize Antigravity and bring another app (e.g., browser) to the foreground.
3. Verify completion/question notifications still arrive within ~1 second after turn finish.

### 3.3 Scenario 13 — Laptop Display Off Without Sleep
1. Plug the laptop into AC power and set **Windows Settings -> System -> Power & battery -> Screen, sleep, & hibernate timeouts**:
   - **Turn my screen off after**: `1 minute` (for quick testing)
   - **Make my device sleep after**: `Never`
2. Start `python -m antigravity_companion run` and trigger a long-running Antigravity task.
3. Let the laptop display turn off (without closing the lid if lid-close triggers sleep).
4. Verify the notification still arrives on the phone/logs while the screen is off.

### 3.4 Scenario 24 — Real Android Phone Delivery (Screen Locked)
1. Ensure laptop and Android phone are on the same Wi-Fi LAN or both connected to Tailscale.
2. Run `python -m antigravity_companion pair` and `python scripts/install_hooks.py --yes`.
3. Build and install the APK from `android/` (once JDK 17 + Android SDK are installed), tap **Paste Pairing JSON** in Android **Settings** to load `pairing.json`, tap **Save & Connect**, tap **Test Connection**, and grant `POST_NOTIFICATIONS` permission.
4. Confirm Android **Home** shows `connected` and the persistent `CompanionForegroundService` notification is active.
5. Lock the phone screen, run `python -m antigravity_companion test-notify --category task_completed` (and then a live Antigravity prompt), and confirm the lock-screen notification arrives with sound/vibration.

---

## 4. Real Measured Baseline Metrics (`scripts/measure_baseline.py`)

Measured verbatim via `python scripts/measure_baseline.py --json` on Windows 11 (`win32`), Python `3.14.2`, with a `10.0s` steady-state watch window:

| # | Metric (`s1.txt` Section 15) | Measured Value | Notes |
|---|---|---|---|
| 1 | **Event detection accuracy** | **100.0%** (`17 / 17` cases) | Covers Scenarios 1–11, 14, 18, 19 against real `StateMachine`, `MonitorLoop`, and `hook_entry.py` |
| 2a | **Hook subprocess latency (`hook_entry.py`)** | **p50: `83.11 ms`**, **p95: `89.72 ms`** (`min: 78.71 ms`, `max: 90.5 ms`, `n=10`) | Stdlib-only cold start; well below `120 ms` target and Phase 0 `109 ms` baseline |
| 2b | **Spool-to-WSS E2E delivery latency** | **p50: `31.55 ms`**, **p95: `41.2 ms`** (`max: 42.34 ms`, `n=5`) | Spool drop + UDP wakeup -> `MonitorLoop` -> `NotificationEngine` -> TLS/WSS client receive |
| 3 | **Duplicate notification count** | **`0`** | Verified across duplicate `Stop` hook injection and `CompanionServiceRunner` restart |
| 4 | **False completion count** | **`0`** | Verified across `Stop(fullyIdle=False)`, errors, cancellations, incomplete checklist, and 10-row startup baseline |
| 5 | **Steady-state CPU usage (`10.0s` window)** | **`0.9%`** process CPU (`28` logical CPUs; ~0.03% system-wide) | Measured on active `CompanionServiceRunner` with WAL `conversation_summaries.db` + connected WSS client |
| 6 | **Active service memory usage (RSS)** | **`74.02 MB`** active (`66.33 MB` pre-service baseline, **`+7.69 MB`** delta) | Measured via `psutil.Process.memory_info().rss` |
| 7 | **Recovery behavior** | **4 / 4 passed (`ok=true`)** | Service restart: `618.04 ms`; SQLite exclusive lock retry: `121.04 ms`; Partial + truncated JSONL: `29.03 ms`; Missed `Stop` reconciliation: `80.38 ms` |
