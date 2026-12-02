"""Layer B monitoring engine package."""

from __future__ import annotations

from typing import Any

__all__ = ["MonitorLoop", "StateMachine"]


def __getattr__(name: str) -> Any:
    if name == "MonitorLoop":
        from antigravity_companion.engine.monitor_loop import MonitorLoop

        return MonitorLoop
    if name == "StateMachine":
        from antigravity_companion.engine.state_machine import StateMachine

        return StateMachine
    raise AttributeError(name)
