"""CLI entrypoint (`antigravity-companion` / `python -m antigravity_companion`)."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from typing import Any

from antigravity_companion.adapter.antigravity_adapter import AntigravityAdapter
from antigravity_companion.adapter.compat import check_compatibility
from antigravity_companion.adapter.paths import discover_app_data_roots
from antigravity_companion.comms.auth import (
    build_pairing_payload,
    generate_credentials,
    generate_self_signed_cert,
    is_local_or_tailscale_host,
)
from antigravity_companion.config import CompanionConfig, load_config
from antigravity_companion.models import (
    ACTIVE_STATES,
    ATTENTION_STATES,
    NotificationCategory,
    NotificationMessage,
    utc_now_iso,
)
from antigravity_companion.notifications.engine import NotificationEngine
from antigravity_companion.notifications.providers import LocalTestProvider, WindowsToastProvider
from antigravity_companion.service.runner import CompanionServiceRunner
from antigravity_companion.storage.db import CompanionStore


def _detect_tailscale_exe() -> Path | None:
    which = shutil.which("tailscale")
    if which:
        return Path(which)
    win_default = Path(r"C:\Program Files\Tailscale\tailscale.exe")
    if win_default.exists():
        return win_default
    return None


def _query_tailscale_status() -> dict[str, Any]:
    exe = _detect_tailscale_exe()
    if exe is None:
        return {"installed": False, "running": False, "ipv4": None, "dns_name": None}

    info: dict[str, Any] = {
        "installed": True,
        "exe": str(exe),
        "running": False,
        "ipv4": None,
        "dns_name": None,
    }
    try:
        proc = subprocess.run(
            [str(exe), "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            if isinstance(data, dict):
                backend_state = str(data.get("BackendState") or "")
                info["backend_state"] = backend_state
                info["running"] = backend_state.lower() == "running"
                self_node = data.get("Self")
                if isinstance(self_node, dict):
                    ips = self_node.get("TailscaleIPs") or []
                    for ip in ips:
                        if isinstance(ip, str) and "." in ip:
                            info["ipv4"] = ip
                            break
                    dns_name = str(self_node.get("DNSName") or "").rstrip(".")
                    if dns_name:
                        info["dns_name"] = dns_name
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        info["error"] = str(exc)
    return info


def _detect_lan_ipv4() -> str | None:
    sock: socket.socket | None = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        return str(ip) if ip and not ip.startswith("127.") else None
    except OSError:
        return None
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def inspect_global_hooks_status(gemini_dir: Path) -> dict[str, Any]:
    """Strictly read-only inspection of <gemini_dir>/config/hooks.json."""
    hooks_path = gemini_dir / "config" / "hooks.json"
    result: dict[str, Any] = {
        "hooks_path": str(hooks_path),
        "exists": hooks_path.exists(),
        "valid_json": False,
        "companion_installed": False,
        "companion_group_key": None,
        "configured_events": [],
        "pretooluse_enabled": False,
        "other_hook_groups": [],
    }
    if not hooks_path.exists():
        return result

    try:
        raw = json.loads(hooks_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError) as exc:
        result["error"] = str(exc)
        return result

    if not isinstance(raw, dict):
        result["error"] = "hooks.json root is not a JSON object"
        return result

    result["valid_json"] = True
    for group_key, group_val in raw.items():
        is_companion = group_key == "antigravity-companion" or (
            isinstance(group_val, dict) and "hook_entry.py" in json.dumps(group_val)
        )
        if is_companion and isinstance(group_val, dict):
            result["companion_installed"] = True
            result["companion_group_key"] = group_key
            events = sorted(str(k) for k in group_val.keys())
            result["configured_events"] = events
            result["pretooluse_enabled"] = "PreToolUse" in events
        else:
            result["other_hook_groups"].append(str(group_key))
    return result


def _save_runtime_config(cfg: CompanionConfig, target_path: Path) -> Path:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "data_dir": str(cfg.data_dir),
        "gemini_dir": str(cfg.gemini_dir),
        "host": cfg.host,
        "port": cfg.port,
        "wakeup_port": cfg.wakeup_port,
        "poll_interval_sec": cfg.poll_interval_sec,
        "approval_stall_sec": cfg.approval_stall_sec,
        "retention_days": cfg.retention_days,
        "max_events": cfg.max_events,
        "max_notifications": cfg.max_notifications,
        "max_spool_files": cfg.max_spool_files,
        "max_preview_len": cfg.max_preview_len,
        "auth_token": cfg.auth_token,
        "hmac_secret": cfg.hmac_secret,
        "ssl_certfile": cfg.ssl_certfile,
        "ssl_keyfile": cfg.ssl_keyfile,
        "allow_plain_http_on_local_profiles": cfg.allow_plain_http_on_local_profiles,
        "enable_windows_toast": cfg.enable_windows_toast,
        "pretooluse_enabled": cfg.pretooluse_enabled,
        "app_data_dirs": list(cfg.app_data_dirs),
    }
    tmp_path = target_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, target_path)
    return target_path


# ------------------------------------------------------------------
# Subcommand handlers
# ------------------------------------------------------------------


def _cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.host:
        cfg.host = args.host
    if args.port is not None:
        cfg.port = int(args.port)
    if args.plain_http:
        cfg.ssl_certfile = ""
        cfg.ssl_keyfile = ""

    if not cfg.auth_token or not cfg.hmac_secret:
        print(
            "[WARN] auth_token/hmac_secret not configured. Authenticated API/WS calls will fail "
            "until you run `antigravity-companion pair`.",
            file=sys.stderr,
        )

    runner = CompanionServiceRunner(cfg, enable_tray=bool(args.tray))
    return runner.run_forever(duration_sec=float(args.duration))


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    compat = check_compatibility(cfg)
    convs = []
    notifs = []
    db_exists = cfg.db_path.exists()
    if db_exists:
        with CompanionStore(cfg.db_path) as store:
            convs = store.list_conversations(include_baseline=True, limit=500)
            notifs = store.list_notifications(limit=20)

    active = [c for c in convs if c.state in ACTIVE_STATES]
    attention = [c for c in convs if c.state in ATTENTION_STATES]
    payload = {
        "config": cfg.to_safe_dict(),
        "db_exists": db_exists,
        "compatibility": compat.to_dict(),
        "total_conversations": len(convs),
        "active_conversations": len(active),
        "attention_required_count": len(attention),
        "recent_notifications_count": len(notifs),
        "conversations": [c.to_dict() for c in convs[:20]],
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return 0

    print(f"Data Dir: {cfg.data_dir} (db_exists={db_exists})")
    print(f"Server: {cfg.host}:{cfg.port} (auth_configured={bool(cfg.auth_token and cfg.hmac_secret)}, tls={bool(cfg.ssl_certfile and cfg.ssl_keyfile)})")
    print(f"Compatibility: {compat.overall_status}")
    for s in compat.surfaces:
        print(f"  - {s.surface_name}: status={s.status} installed={s.installed} version={s.version}")
    if compat.schema_warnings:
        print(f"  Warnings: {compat.schema_warnings}")
    if compat.unsupported_reasons:
        print(f"  Unsupported: {compat.unsupported_reasons}")
    print(
        f"Conversations: total={len(convs)}, active={len(active)}, "
        f"attention_required={len(attention)}, recent_notifications={len(notifs)}"
    )
    for c in convs[:10]:
        print(
            f"  {c.conversation_id[:8]} | {c.state.value:<24} | {c.state_confidence.value:<9} | "
            f"{c.workspace_name} | {c.title[:40]}"
        )
    return 0


def _cmd_snapshot(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    adapter = AntigravityAdapter(cfg)
    compat = adapter.check_compatibility()
    batch = adapter.scan_summaries(check_all_locks=True)

    payload = {
        "captured_at": utc_now_iso(),
        "compatibility": compat.to_dict(),
        "roots": [r.name for r in batch.roots],
        "ide_migration_present": batch.ide_migration_present,
        "backend_summary": batch.backend_summary,
        "db_errors": [
            {"root": r, "kind": k, "message": m} for r, k, m in batch.db_errors
        ],
        "candidates": [
            {
                "conversation_id": c.summary.conversation_id,
                "root": c.root.name,
                "title": c.title,
                "workspace_name": c.workspace_name,
                "workspace_uri": c.workspace_uri,
                "agent_platform": c.agent_platform.value,
                "status": c.summary.status,
                "not_fully_idle": c.summary.not_fully_idle,
                "killed": c.summary.killed,
                "step_count": c.summary.step_count,
                "presence_lock": c.presence_lock,
                "last_modified_time": c.summary.last_modified_time,
            }
            for c in batch.candidates[:50]
        ],
    }
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_test_notify(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    cfg.ensure_data_dirs()
    category = NotificationCategory(args.category)

    local_provider = LocalTestProvider(name="cli_local_test")
    providers: list[Any] = [local_provider]
    if args.toast or cfg.enable_windows_toast:
        providers.append(WindowsToastProvider(enabled=True))

    now_iso = utc_now_iso()
    msg = NotificationMessage(
        notification_id=f"test_{int(os.getpid())}_{now_iso}",
        dedup_key=f"test_notify:{now_iso}:{os.getpid()}",
        category=category,
        priority="high" if category in (NotificationCategory.ERROR, NotificationCategory.USER_INPUT_REQUIRED, NotificationCategory.APPROVAL_REQUIRED) else "default",
        workspace_name=args.workspace,
        conversation_title=args.title,
        short_description=args.message,
        timestamp=now_iso,
        execution_duration_sec=1.2,
        conversation_id="cli-test-conversation",
        metadata={"state": "TEST", "confidence": "confirmed", "source": "cli_test_notify"},
    )

    with CompanionStore(cfg.db_path) as store:
        engine = NotificationEngine(store, providers=providers)
        dispatched = engine.dispatch_notification(msg)
        statuses = store.get_delivery_statuses(msg.notification_id) if dispatched else []

    out = {
        "dispatched": dispatched,
        "suppressed_reason": engine.last_suppressed_reason,
        "notification": msg.to_dict(),
        "deliveries": statuses,
    }
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"Dispatched: {dispatched} (id={msg.notification_id}, category={category.value})")
        if not dispatched:
            print(f"Suppressed reason: {engine.last_suppressed_reason}")
        for st in statuses:
            print(f"  - provider={st['provider_name']} status={st['status']} error={st['last_error']}")
    return 0 if dispatched else 1


def _cmd_pair(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    cfg.ensure_data_dirs()

    if args.keep_credentials and cfg.auth_token and cfg.hmac_secret:
        auth_token, hmac_secret = cfg.auth_token, cfg.hmac_secret
    else:
        auth_token, hmac_secret = generate_credentials()

    ts_info = _query_tailscale_status()
    lan_ip = _detect_lan_ipv4()
    target_host = args.host or ts_info.get("ipv4") or lan_ip or "127.0.0.1"
    target_port = int(args.port if args.port is not None else cfg.port)

    use_tls = not bool(args.no_tls)
    if not use_tls and not is_local_or_tailscale_host(target_host):
        print(
            f"[ERROR] Plain HTTP pairing is only allowed for localhost/Tailscale/LAN hosts, got '{target_host}'.",
            file=sys.stderr,
        )
        return 2

    cert_sha256 = ""
    if use_tls:
        san_hosts = [h for h in (target_host, ts_info.get("ipv4"), ts_info.get("dns_name"), lan_ip) if h]
        cert_path, key_path, cert_sha256 = generate_self_signed_cert(cfg.certs_dir, hostnames=san_hosts)
        cfg.ssl_certfile = str(cert_path)
        cfg.ssl_keyfile = str(key_path)
    else:
        cfg.ssl_certfile = ""
        cfg.ssl_keyfile = ""

    scheme = "https" if use_tls else "http"
    server_url = f"{scheme}://{target_host}:{target_port}"
    cfg.auth_token = auth_token
    cfg.hmac_secret = hmac_secret
    cfg.port = target_port
    if cfg.host == "127.0.0.1" and target_host not in ("127.0.0.1", "localhost"):
        cfg.host = "0.0.0.0"

    pairing = build_pairing_payload(
        server_url=server_url,
        auth_token=auth_token,
        hmac_secret=hmac_secret,
        cert_sha256=cert_sha256,
        device_name=args.device_name or socket.gethostname(),
    )

    if not args.no_save:
        cfg_out = Path(args.config) if args.config else (cfg.data_dir / "config.json")
        _save_runtime_config(cfg, cfg_out)
        pairing_path = cfg.data_dir / "pairing.json"
        tmp_pair = pairing_path.with_suffix(".json.tmp")
        tmp_pair.write_text(json.dumps(pairing, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_pair, pairing_path)

    if args.json:
        print(json.dumps(pairing, indent=2))
        return 0

    print("Antigravity Companion Pairing Payload (paste JSON into Android Settings -> Import Pairing):")
    print(json.dumps(pairing, indent=2))
    if not args.no_save:
        print(f"\nSaved runtime config to: {Path(args.config) if args.config else (cfg.data_dir / 'config.json')}")
        print(f"Saved pairing file to:   {cfg.data_dir / 'pairing.json'}")
    print("\nNote: Keep pairing.json private; never commit credentials to Git.")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    roots, ide_migrated = discover_app_data_roots(cfg.gemini_dir, cfg.app_data_dirs)
    compat = check_compatibility(cfg, roots=roots, ide_migration_present=ide_migrated)
    tailscale = _query_tailscale_status()
    hooks = inspect_global_hooks_status(cfg.gemini_dir)

    report = {
        "data_dir": str(cfg.data_dir),
        "data_dir_exists": cfg.data_dir.exists(),
        "db_exists": cfg.db_path.exists(),
        "credentials_configured": bool(cfg.auth_token and cfg.hmac_secret),
        "tls_configured": bool(cfg.ssl_certfile and cfg.ssl_keyfile),
        "gemini_dir": str(cfg.gemini_dir),
        "gemini_dir_exists": cfg.gemini_dir.exists(),
        "discovered_roots": [r.name for r in roots],
        "ide_migration_present": ide_migrated,
        "compatibility": compat.to_dict(),
        "tailscale": tailscale,
        "hooks": hooks,
    }
    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print("=== Antigravity Companion Doctor (read-only) ===")
    print(f"Data dir:      {cfg.data_dir} (exists={report['data_dir_exists']}, db={report['db_exists']})")
    print(f"Auth / TLS:    credentials={report['credentials_configured']}, tls={report['tls_configured']}")
    print(f"Gemini dir:    {cfg.gemini_dir} (exists={report['gemini_dir_exists']}, roots={report['discovered_roots']}, ide_migrated={ide_migrated})")
    print(f"Compatibility: {compat.overall_status}")
    for s in compat.surfaces:
        print(f"  - {s.surface_name}: status={s.status} installed={s.installed} version={s.version}")
    if compat.schema_warnings:
        print(f"  Warnings: {compat.schema_warnings}")
    if compat.unsupported_reasons:
        print(f"  Unsupported: {compat.unsupported_reasons}")
    print(
        f"Tailscale:     installed={tailscale['installed']} running={tailscale['running']} "
        f"ipv4={tailscale.get('ipv4')}"
    )
    print(
        f"Global Hooks:  exists={hooks['exists']} installed={hooks['companion_installed']} "
        f"events={hooks['configured_events']} pretooluse={hooks['pretooluse_enabled']}"
    )
    return 0


def _cmd_hooks_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    hooks = inspect_global_hooks_status(cfg.gemini_dir)
    if args.json:
        print(json.dumps(hooks, indent=2))
        return 0

    print(f"Hooks file:          {hooks['hooks_path']}")
    print(f"Exists:              {hooks['exists']}")
    print(f"Valid JSON:          {hooks['valid_json']}")
    print(f"Companion installed: {hooks['companion_installed']} (group={hooks['companion_group_key']})")
    print(f"Configured events:   {hooks['configured_events']}")
    print(f"PreToolUse enabled:  {hooks['pretooluse_enabled']}")
    print(f"Other hook groups:   {hooks['other_hook_groups']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="antigravity-companion",
        description="Antigravity Companion monitoring service and CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run the monitoring service and HTTPS/WSS server")
    p_run.add_argument("--config", default=None, help="Path to config.json")
    p_run.add_argument("--host", default=None, help="Bind host override")
    p_run.add_argument("--port", type=int, default=None, help="Bind port override")
    p_run.add_argument("--tray", action="store_true", help="Enable optional Windows system tray icon")
    p_run.add_argument("--duration", type=float, default=0.0, help="Run for N seconds then exit gracefully")
    p_run.add_argument("--plain-http", action="store_true", help="Run without TLS even if certs exist")
    p_run.set_defaults(func=_cmd_run)

    p_status = sub.add_parser("status", help="Show local DB and compatibility summary")
    p_status.add_argument("--config", default=None, help="Path to config.json")
    p_status.add_argument("--json", action="store_true", help="Emit JSON")
    p_status.set_defaults(func=_cmd_status)

    p_snap = sub.add_parser("snapshot", help="Print live adapter snapshot JSON (read-only)")
    p_snap.add_argument("--config", default=None, help="Path to config.json")
    p_snap.set_defaults(func=_cmd_snapshot)

    p_test = sub.add_parser("test-notify", help="Send a test notification through the notification pipeline")
    p_test.add_argument("--config", default=None, help="Path to config.json")
    p_test.add_argument("--title", default="Test Conversation", help="Notification conversation title")
    p_test.add_argument("--workspace", default="test_workspace", help="Workspace name")
    p_test.add_argument("--message", default="Test notification from Antigravity Companion", help="Short message")
    p_test.add_argument(
        "--category",
        default=NotificationCategory.RESPONSE_COMPLETED.value,
        choices=[c.value for c in NotificationCategory],
        help="Notification category",
    )
    p_test.add_argument("--toast", action="store_true", help="Also send Windows toast if supported")
    p_test.add_argument("--json", action="store_true", help="Emit JSON")
    p_test.set_defaults(func=_cmd_test_notify)

    p_pair = sub.add_parser("pair", help="Generate credentials, self-signed TLS cert, and mobile pairing payload")
    p_pair.add_argument("--config", default=None, help="Path to config.json")
    p_pair.add_argument("--host", default=None, help="Override server host/IP in pairing URL")
    p_pair.add_argument("--port", type=int, default=None, help="Override server port")
    p_pair.add_argument("--device-name", default=None, help="Device label shown on phone")
    p_pair.add_argument("--no-tls", action="store_true", help="Use plain HTTP (allowed only on localhost/Tailscale/LAN)")
    p_pair.add_argument("--keep-credentials", action="store_true", help="Reuse existing token/secret if configured")
    p_pair.add_argument("--no-save", action="store_true", help="Do not write config.json or pairing.json to data_dir")
    p_pair.add_argument("--json", action="store_true", help="Print only pairing JSON")
    p_pair.set_defaults(func=_cmd_pair)

    p_doc = sub.add_parser("doctor", help="Read-only environment, compatibility, Tailscale, and hooks check")
    p_doc.add_argument("--config", default=None, help="Path to config.json")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON")
    p_doc.set_defaults(func=_cmd_doctor)

    p_hooks = sub.add_parser("hooks", help="Inspect Antigravity global hooks status (read-only)")
    hooks_sub = p_hooks.add_subparsers(dest="hooks_command", required=True)
    p_hooks_status = hooks_sub.add_parser("status", help="Read-only check of global hooks.json")
    p_hooks_status.add_argument("--config", default=None, help="Path to config.json")
    p_hooks_status.add_argument("--json", action="store_true", help="Emit JSON")
    p_hooks_status.set_defaults(func=_cmd_hooks_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
