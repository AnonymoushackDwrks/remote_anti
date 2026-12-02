"""Stdlib-only configuration loader for Antigravity Companion.

Deliberately avoids importing pydantic, psutil, sqlite3, watchdog, or fastapi
so the hook entrypoint executes within <50-120 ms cold start.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any


def default_local_app_data() -> Path:
    env_val = os.environ.get("LOCALAPPDATA")
    if env_val:
        return Path(env_val)
    return Path.home() / "AppData" / "Local"


def default_roaming_app_data() -> Path:
    env_val = os.environ.get("APPDATA")
    if env_val:
        return Path(env_val)
    return Path.home() / "AppData" / "Roaming"


def default_data_dir() -> Path:
    env_val = os.environ.get("AGY_COMPANION_DATA_DIR")
    if env_val:
        return Path(env_val)
    return default_local_app_data() / "AntigravityCompanion"


def default_gemini_dir() -> Path:
    env_val = os.environ.get("AGY_COMPANION_GEMINI_DIR")
    if env_val:
        return Path(env_val)
    return Path.home() / ".gemini"


@dataclass(slots=True)
class CompanionConfig:
    data_dir: Path = field(default_factory=default_data_dir)
    gemini_dir: Path = field(default_factory=default_gemini_dir)
    local_programs_dir: Path = field(default_factory=lambda: default_local_app_data() / "Programs")
    roaming_app_data_dir: Path = field(default_factory=default_roaming_app_data)
    host: str = "127.0.0.1"
    port: int = 8765
    wakeup_port: int = 47831
    poll_interval_sec: float = 1.5
    approval_stall_sec: float = 15.0
    retention_days: int = 14
    max_events: int = 20000
    max_notifications: int = 5000
    max_spool_files: int = 5000
    max_preview_len: int = 300
    auth_token: str = ""
    hmac_secret: str = ""
    ssl_certfile: str = ""
    ssl_keyfile: str = ""
    allow_plain_http_on_local_profiles: bool = True
    enable_windows_toast: bool = False
    pretooluse_enabled: bool = False
    app_data_dirs: tuple[str, ...] = ("antigravity", "antigravity-cli")
    config_file_path: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "companion.db"

    @property
    def spool_dir(self) -> Path:
        return self.data_dir / "spool"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "companion.log"

    @property
    def certs_dir(self) -> Path:
        return self.data_dir / "certs"

    def ensure_data_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.spool_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.certs_dir.mkdir(parents=True, exist_ok=True)

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "data_dir": str(self.data_dir),
            "gemini_dir": str(self.gemini_dir),
            "host": self.host,
            "port": self.port,
            "wakeup_port": self.wakeup_port,
            "poll_interval_sec": self.poll_interval_sec,
            "approval_stall_sec": self.approval_stall_sec,
            "retention_days": self.retention_days,
            "max_events": self.max_events,
            "max_notifications": self.max_notifications,
            "max_spool_files": self.max_spool_files,
            "max_preview_len": self.max_preview_len,
            "auth_token_configured": bool(self.auth_token),
            "hmac_secret_configured": bool(self.hmac_secret),
            "tls_configured": bool(self.ssl_certfile and self.ssl_keyfile),
            "allow_plain_http_on_local_profiles": self.allow_plain_http_on_local_profiles,
            "enable_windows_toast": self.enable_windows_toast,
            "pretooluse_enabled": self.pretooluse_enabled,
            "app_data_dirs": list(self.app_data_dirs),
        }


def _resolve_config_path(explicit_path: str | Path | None, base_data_dir: Path) -> Path | None:
    if explicit_path is not None:
        return Path(explicit_path)
    env_cfg = os.environ.get("AGY_COMPANION_CONFIG")
    if env_cfg:
        return Path(env_cfg)
    candidate = base_data_dir / "config.json"
    if candidate.exists():
        return candidate
    return None


def load_config(config_path: str | Path | None = None) -> CompanionConfig:
    data_dir = default_data_dir()
    gemini_dir = default_gemini_dir()
    resolved_cfg = _resolve_config_path(config_path, data_dir)

    raw: dict[str, Any] = {}
    if resolved_cfg and resolved_cfg.exists():
        try:
            loaded = json.loads(resolved_cfg.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, json.JSONDecodeError):
            raw = {}

    if raw.get("data_dir"):
        data_dir = Path(str(raw["data_dir"]))
    if os.environ.get("AGY_COMPANION_DATA_DIR"):
        data_dir = Path(os.environ["AGY_COMPANION_DATA_DIR"])

    if raw.get("gemini_dir"):
        gemini_dir = Path(str(raw["gemini_dir"]))
    if os.environ.get("AGY_COMPANION_GEMINI_DIR"):
        gemini_dir = Path(os.environ["AGY_COMPANION_GEMINI_DIR"])

    host = os.environ.get("AGY_COMPANION_HOST") or str(raw.get("host") or "127.0.0.1")
    port_raw = os.environ.get("AGY_COMPANION_PORT") or raw.get("port") or 8765
    wakeup_raw = os.environ.get("AGY_COMPANION_WAKEUP_PORT") or raw.get("wakeup_port") or 47831
    auth_token = os.environ.get("AGY_COMPANION_TOKEN") or str(raw.get("auth_token") or "")
    hmac_secret = os.environ.get("AGY_COMPANION_HMAC_SECRET") or str(raw.get("hmac_secret") or "")

    if auth_token == "REPLACE_WITH_GENERATED_TOKEN":
        auth_token = ""
    if hmac_secret == "REPLACE_WITH_GENERATED_SECRET":
        hmac_secret = ""

    app_dirs_raw = raw.get("app_data_dirs")
    if isinstance(app_dirs_raw, list) and all(isinstance(x, str) for x in app_dirs_raw):
        app_data_dirs = tuple(app_dirs_raw)
    else:
        app_data_dirs = ("antigravity", "antigravity-cli")

    return CompanionConfig(
        data_dir=data_dir,
        gemini_dir=gemini_dir,
        local_programs_dir=default_local_app_data() / "Programs",
        roaming_app_data_dir=default_roaming_app_data(),
        host=host,
        port=int(port_raw),
        wakeup_port=int(wakeup_raw),
        poll_interval_sec=float(raw.get("poll_interval_sec", 1.5)),
        approval_stall_sec=float(raw.get("approval_stall_sec", 15.0)),
        retention_days=int(raw.get("retention_days", 14)),
        max_events=int(raw.get("max_events", 20000)),
        max_notifications=int(raw.get("max_notifications", 5000)),
        max_spool_files=int(raw.get("max_spool_files", 5000)),
        max_preview_len=int(raw.get("max_preview_len", 300)),
        auth_token=auth_token,
        hmac_secret=hmac_secret,
        ssl_certfile=str(raw.get("ssl_certfile") or ""),
        ssl_keyfile=str(raw.get("ssl_keyfile") or ""),
        allow_plain_http_on_local_profiles=bool(raw.get("allow_plain_http_on_local_profiles", True)),
        enable_windows_toast=bool(raw.get("enable_windows_toast", False)),
        pretooluse_enabled=bool(raw.get("pretooluse_enabled", False)),
        app_data_dirs=app_data_dirs,
        config_file_path=resolved_cfg,
    )
