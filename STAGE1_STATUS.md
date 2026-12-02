# Antigravity Companion — Stage 1 Status

This document records the honest implementation and verification status of every Stage 1 capability and `s1.txt` Section 16 deliverable.

## 1. Capability Status Matrix

### Implemented & Automated-Tested
- **Layer A (`antigravity_companion/adapter/`)**:
  - Stdlib-only `hook_entry.py` + `hook_handler.py` (`PreToolUse` zero-byte stdout pass-through; `{}` for `SessionStart`, `PreInvocation`, `PostInvocation`, `PostToolUse`, `Stop`; atomic `.tmp` -> `.json` spooling; secret redaction; FIFO cap; non-blocking UDP wakeup).
  - Read-only `?mode=ro` SQLite readers (`sqlite_reader.py`) with `retry_on_locked` exponential backoff.
  - Incremental byte-offset JSONL transcript reader (`transcript_reader.py`) with partial-line buffering, truncation/rotation reset, and `update_steps` checklist parsing.
  - Dynamic `app_data_dir` discovery (`antigravity`, `antigravity-cli`, migration-aware `antigravity-ide`), URI canonicalization, `presence/<cid>.lock` & `psutil` backend liveness (`liveness.py`), and binary/schema compatibility checks (`compat.py`).
- **Layer B (`antigravity_companion/engine/`, `storage/`, `models.py`)**:
  - All 14 normalized `ConversationState` values + `StateConfidence` (`confirmed` / `inferred` / `uncertain`).
  - Turn-anchored deterministic `event_id` generation (immune to `executionNum=0` turn resets and duplicate hook deliveries).
  - `MonitorLoop` with selective polling, filtered `watchdog` + UDP wakeups, startup baseline suppression (`is_historical_baseline`), missed-`Stop` & stale-`RUNNING` reconciliation, and terminal diagnostic mode (`python -m antigravity_companion.engine.monitor_loop --once`).
  - App-owned SQLite WAL store (`companion.db`, 6 tables, bounded retention).
- **Layer C (`antigravity_companion/notifications/`)**:
  - Categories A–G, minimal-metadata payloads (`<=160` chars), `dedup_key` deduplication, Quiet Hours (including midnight wrap), recoverable-error & subagent filters, bounded exponential backoff (`[2, 5, 15, 30, 60, 120]`s -> `dead_letter`), `LocalTestProvider`, and optional `WindowsToastProvider`.
- **Layer D (`antigravity_companion/comms/`) & Service/CLI (`antigravity_companion/service/`)**:
  - Single authenticated FastAPI HTTPS/WSS server (`/api/v1/health`, `/api/v1/status`, `/api/v1/heartbeat`, `/api/v1/notifications`, `/api/v1/notifications/{id}/ack`, `/api/v1/preferences`, `WS /ws/v1/events`).
  - Bearer token + HMAC-SHA256 canonical signing + `±300s` replay protection + self-signed TLS cert generation with SHA-256 pinning (`pair` command).
  - 4-state `HeartbeatTracker`, `CommsDispatchProvider`, `CompanionServiceRunner` (with optional `pystray` tray), and CLI (`run`, `status`, `snapshot`, `test-notify`, `pair`, `doctor`, `hooks status`).
- **Packaging, Scripts, Benchmarks & Hygiene (`scripts/`, `tests/test_scripts_and_hygiene.py`)**:
  - Safe backup-preserving `install_hooks.py` & `uninstall_hooks.py` (`tested_global_hooks.json` schema, `--dry-run`, `--yes`/`--apply` gate, `--include-pretooluse` opt-in, empty `{}` cleanup).
  - Interactive-logon Windows Task Scheduler `install_startup.ps1` & `uninstall_startup.ps1` (`-WhatIf` / `-Confirm` / `-Apply` gated, `WinSta0\Default`, never touches power settings).
  - Reproducible `scripts/measure_baseline.py` benchmark (all 7 metrics measured) and `54 / 54` passing automated Python tests.

### Partially Tested (Automated Wire-Level / Fixture Tested; Manual Hardware Pending)
- **Interactive Command Approval (Scenario 5)** & **Artifact Review (Scenario 6)**: Automated fixture tests verify `permissions` blob detection (`confirmed`) and stalled tool/artifact heuristics (`possible_attention_required` / `uncertain`); live desktop IDE interaction requires manual verification per `TESTING.md` Section 3.1.
- **Minimized Antigravity (Scenario 12)** & **Display Off Without Sleep (Scenario 13)**: Hook/DB monitoring is verified focus-independent in tests; physical AC display-off behavior requires manual verification per `TESTING.md` Section 3.2–3.3.
- **Layer E Android Companion (`android/`) & Scenario 24**: Full Kotlin/Gradle source, Material 3 UI (Home, Settings, History), `CompanionForegroundService`, `HeartbeatWorker`, `TlsPinning`, `AuthSigner`, `ChannelManager`, `ConnectionMonitor`, and 4 JUnit 4 test suites are authored, and laptop-to-client TLS/WSS push + reconnect catch-up is verified end-to-end in `test_service_integration.py` / `test_comms.py`. Physical Android phone delivery (Scenario 24) is pending APK build & manual device pairing.

### Unsupported (Explicit Stage 1 & Platform Boundaries)
- **Planning-mode artifact review pause under `TURBO` mode**: Phase 0 verified no dedicated DB enum or hook event exists for artifact review under `TURBO`; exposed transparently as `uncertain` (`possible_attention_required`) on stall rather than falsely claiming `confirmed`.
- **Private Hub `ConversationService` RPCs & CSRF token extraction**: Intentionally excluded per Phase 0 / `s1.txt` security constraints.
- **Stage 2+ features**: Centralized analytics dashboards, full transcript viewer, remote command execution, and remote approval are deliberately out of scope for Stage 1.

### Pending (Blocked on Local Build Toolchain / Hardware)
- **Android APK compilation & `./gradlew testDebugUnitTest`**: Pending installation of **JDK 17+** and **Android SDK (`compileSdk 35`)** on the build machine (only JRE `1.8.0_471` and cached Gradle wrappers are currently present; `JAVA_HOME` and `ANDROID_HOME` are unset).
- **Physical Android device screen-locked verification (Scenario 24)** and **live Windows desktop interactive checks (Scenarios 5, 6, 12, 13)** awaiting user hardware/GUI run.

---

## 2. `s1.txt` Section 16 Deliverables Checklist

| Deliverable (`s1.txt` Section 16) | Artifact Path(s) | Status |
|---|---|---|
| Working Windows monitoring service | `antigravity_companion/service/runner.py`, `cli.py`, `__main__.py` | Implemented & tested |
| Reusable Antigravity adapter | `antigravity_companion/adapter/*`, `hook_entry.py` | Implemented & tested |
| Normalized event and state models | `antigravity_companion/models.py`, `engine/*`, `storage/db.py` | Implemented & tested |
| Persistent notification engine | `antigravity_companion/notifications/*` | Implemented & tested |
| Secure communication implementation | `antigravity_companion/comms/*` | Implemented & tested |
| Android companion source code | `android/**` (Kotlin + XML + 4 JUnit suites) | Implemented; Gradle/JUnit pending JDK 17 + Android SDK |
| Installable Android build | `android/app/build/outputs/apk/...` | **Pending** JDK 17 + Android SDK (`compileSdk 35`) |
| Automated test suite | `tests/test_*.py` (`54` passing tests) + `android/app/src/test/...` | Python `54/54` passing; Android JUnit pending SDK |
| Example configuration | `config.example.json` (secret-free placeholders) | Implemented & verified |
| Installation and uninstallation scripts | `scripts/install_hooks.py`, `uninstall_hooks.py`, `install_startup.ps1`, `uninstall_startup.ps1` | Implemented & tested on temp dirs |
| `README.md` | `README.md` | Complete |
| `ARCHITECTURE.md` | `ARCHITECTURE.md` | Complete |
| `TESTING.md` | `TESTING.md` (with real `measure_baseline.py` results) | Complete |
| `CHANGELOG.md` | `CHANGELOG.md` | Complete |
| `STAGE1_STATUS.md` | `STAGE1_STATUS.md` | Complete |
