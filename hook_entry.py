#!/usr/bin/env python3
"""Ultra-fast stdlib-only Antigravity hook CLI entrypoint."""

from __future__ import annotations

from pathlib import Path
import sys

_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from antigravity_companion.adapter.hook_handler import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
