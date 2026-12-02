"""Module execution entrypoint (`python -m antigravity_companion`)."""

from __future__ import annotations

import sys

from antigravity_companion.service.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
