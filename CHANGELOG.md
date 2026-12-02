# Changelog

All notable changes to Antigravity Companion Stage 1 are documented in this file.

## [0.1.0] — Stage 1 Implementation

### Milestone 1 — Core Adapter, Storage & Monitoring Engine
- Added `pyproject.toml`, `.gitignore`, `config.example.json`, and stdlib-only `antigravity_companion/config.py` + `hook_entry.py`.
- Implemented Layer A `antigravity_companion/adapter/` (`paths.py`, `compat.py`, `sqlite_reader.py`, `transcript_reader.py`, `liveness.py`, `hook_handler.py`, `antigravity_adapter.py`) preserving `?mode=ro` SQLite access, incremental JSONL reading with truncation recovery, and zero-byte `PreToolUse` / `{}` non-interfering hook stdout contracts.
- Implemented Layer B normalized 14-state models (`models.py`), `EventSink` protocol, app-owned SQLite WAL store (`storage/db.py`), `StateMachine` with turn-anchored deterministic `event_id`s (`engine/state_machine.py`), and `MonitorLoop` with watchdog/UDP wakeups, selective polling, and standalone terminal diagnostic mode (`engine/monitor_loop.py`).

### Milestone 2 — Notification Engine
- Implemented Layer C `antigravity_companion/notifications/` (`base.py`, `engine.py`, `providers.py`) supporting Categories A–G, minimal-metadata payloads (<=160 chars), `dedup_key` suppression, Quiet Hours, recoverable-error and subagent filters, bounded exponential backoff retries (`[2, 5, 15, 30, 60, 120]`s), `LocalTestProvider`, and optional `WindowsToastProvider`.

### Milestone 3 — Communication Layer, Service Runner & CLI
- Implemented Layer D `antigravity_companion/comms/` (`auth.py`, `heartbeat.py`, `provider.py`, `server.py`) with FastAPI HTTPS/WSS server, Bearer + HMAC-SHA256 + timestamp replay protection, self-signed TLS cert generation with SHA-256 pinning, 4-state heartbeat tracking, and `CommsDispatchProvider`.
- Implemented `antigravity_companion/service/` (`runner.py`, `cli.py`) wiring MonitorLoop -> NotificationEngine -> Comms + optional `pystray` tray, and CLI commands (`run`, `status`, `snapshot`, `test-notify`, `pair`, `doctor`, `hooks status`).

### Milestone 4 — Android Companion
- Implemented Layer E Kotlin/Gradle Android app (`android/`) with Home, Settings (per-category sound/vibration/flash/priority/quiet hours, versioned `NotificationChannel`s, pairing import, test connection), and History screens, `CompanionForegroundService`, `HeartbeatWorker`, `TlsPinning`, `AuthSigner`, `ConnectionMonitor`, and 4 JUnit 4 unit test suites.

### Milestone 5 — Packaging, Scripts, Benchmarks, Hygiene & Documentation
- Added safe backup-preserving `scripts/install_hooks.py` and `scripts/uninstall_hooks.py` matching verified `tested_global_hooks.json` schema.
- Added interactive-logon Windows Task Scheduler scripts `scripts/install_startup.ps1` and `scripts/uninstall_startup.ps1` (`-WhatIf` / `-Confirm` / `-Apply` gated).
- Added `scripts/measure_baseline.py` benchmark harness, `tests/test_scripts_and_hygiene.py`, and Stage 1 documentation (`README.md`, `ARCHITECTURE.md`, `TESTING.md`, `STAGE1_STATUS.md`, `CHANGELOG.md`).
