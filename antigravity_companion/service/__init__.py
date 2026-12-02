"""Background service runner and CLI package for Antigravity Companion."""

from antigravity_companion.service.cli import main
from antigravity_companion.service.runner import CompanionServiceRunner

__all__ = ["CompanionServiceRunner", "main"]
