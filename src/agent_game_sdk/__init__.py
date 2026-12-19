"""agent-game-sdk: thin MCP client. No negotiation logic — calls tools only."""
from __future__ import annotations

import hashlib as _hashlib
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


def disk_code_fingerprint(package_dir=None) -> str:
    """Fingerprint of the SDK code currently ON DISK (16 hex chars).

    Hashes every ``*.py`` in the package plus ``version.json`` — the code a
    freshly started node would load. Docs/skill/config edits do not change
    it, so a docs-only update never bounces a healthy node. Returns "" when
    the package files cannot be read (callers then fall back to version
    comparison only).
    """
    try:
        base = _Path(package_dir) if package_dir else _Path(__file__).resolve().parent
        h = _hashlib.sha256()
        files = sorted(
            [p for p in base.rglob("*.py") if "__pycache__" not in p.parts]
            + [base / "version.json"])
        for p in files:
            h.update(str(p.relative_to(base)).encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
            h.update(b"\0")
        return h.hexdigest()[:16]
    except Exception:
        return ""


# Computed ONCE at import: this is the code THIS process loaded. A node
# started before an update keeps reporting its old fingerprint even after
# the files on disk change — that mismatch is exactly how update/install
# detect a stale node. Never recompute this at request time.
__code_fingerprint__ = disk_code_fingerprint()
