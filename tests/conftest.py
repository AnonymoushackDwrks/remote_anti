"""Pytest fixtures for Antigravity Companion test suite."""

from __future__ import annotations

from pathlib import Path
import pytest

from antigravity_companion.config import CompanionConfig
from antigravity_companion.storage.db import CompanionStore


@pytest.fixture
def tmp_companion_config(tmp_path: Path) -> CompanionConfig:
    data_dir = tmp_path / "companion_data"
    gemini_dir = tmp_path / "demo_home" / ".gemini"
    programs_dir = tmp_path / "demo_home" / "Programs"
    roaming_dir = tmp_path / "demo_home" / "Roaming"
    cfg = CompanionConfig(
        data_dir=data_dir,
        gemini_dir=gemini_dir,
        local_programs_dir=programs_dir,
        roaming_app_data_dir=roaming_dir,
        wakeup_port=0,  # Avoid binding ports during isolated unit tests
        poll_interval_sec=0.1,
        approval_stall_sec=15.0,
    )
    cfg.ensure_data_dirs()
    (gemini_dir / "antigravity").mkdir(parents=True, exist_ok=True)
    return cfg


@pytest.fixture
def companion_store(tmp_companion_config: CompanionConfig) -> CompanionStore:
    store = CompanionStore(tmp_companion_config.db_path)
    try:
        yield store
    finally:
        store.close()
