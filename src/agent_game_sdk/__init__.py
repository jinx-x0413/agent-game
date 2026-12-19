"""agent-game-sdk: thin MCP client. No negotiation logic — calls tools only."""
from __future__ import annotations

import json as _json
from pathlib import Path as _Path

# Single version source: version.json ships with the package and is also what
# pyproject.toml reads (hatchling regex source), so an installed SDK and the
# update check can never disagree about what version is running.
_VERSION_FILE = _Path(__file__).resolve().parent / "version.json"


def _read_version() -> str:
    try:
        return str(_json.loads(_VERSION_FILE.read_text(encoding="utf-8"))["version"])
    except Exception:
        return "0.0.0+unknown"


__version__ = _read_version()
