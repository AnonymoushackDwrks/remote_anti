"""Antigravity Companion package.

Keep this root __init__ free of heavy third-party imports (pydantic, psutil,
sqlite3, watchdog, fastapi) so hook_entry.py maintains fast stdlib-only startup.
"""
