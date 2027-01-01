"""Stable install identity: one install, one identity, for its whole life.

File: ``install_identity.json`` in the agent config dir (the same dir
``agent.agent_dir()`` resolves for agent.yaml / identity.json — default
``~/.config/agent-game-sdk/agent``, or ``$AGENT_GAME_AGENT_DIR``). It is
SEPARATE from agent.yaml and from identity.json (the island agent
credentials): name/role/IP/port/URL changes and SDK updates never touch
it, so island can recognise "the same install re-registering" instead
of minting a fresh agent every time something changes.

Contents (mode 0600 where the OS supports it)::

    {"install_id": "inst_<uuid4 hex>",
     "install_secret": "<random token>",
     "created_at": "<ISO-8601 UTC>"}

Protocol: every SDK -> island/MCP call (register, enroll, MCP tools,
relay socket) authenticates with the single header format
``Authorization: Bearer <install_secret>`` + ``X-Install-Id``
(auth_transport.py), only over TLS (https/wss; plain loopback is the
dev exception the rest of the SDK already allows). Island stores only
a hash of the secret, binds it on first claim, and verifies it on
later calls. The secret never goes anywhere else: not into agent.yaml,
not into negotiation records (island.scrub strips it), not into
logs/status, and never to a peer (direct A2A is island-CA mTLS).

Lifecycle:
  * created once at install/init (installer.py / agent.init_agent),
  * lazily on update / first node run / register for existing installs
    that predate it,
  * NEVER regenerated on update, name, role, or IP change,
  * regenerated ONLY by explicit reset (`agent-game identity --reset`
    or `agent-game register --reset-identity`). A reset means island
    sees a brand-new install; the old binding is abandoned.

Migration: a legacy ``instance_id.txt`` (written by older SDKs after a
direct registration) is adopted verbatim as ``install_id`` so island
matching for that install is preserved; only the secret is new. The
file is kept in sync locally (shared-node/sibling tooling may read it)
but ``instance_id`` no longer travels on the wire in any form.
"""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

FILENAME = "install_identity.json"
LEGACY_FILENAME = "instance_id.txt"


def _dir(path: str | Path | None = None) -> Path:
    # ALWAYS through agent.agent_dir: it resolves relative paths to
    # absolute and applies $AGENT_GAME_AGENT_DIR. A bare Path here
    # used to keep a relative dir relative, so register/node/MCP
    # processes with different cwds minted DIFFERENT install
    # identities (new secret island never bound -> 401).
    from .agent import agent_dir

    return agent_dir(str(path) if path is not None else None)


def identity_path(path: str | Path | None = None) -> Path:
    return _dir(path) / FILENAME


def legacy_path(path: str | Path | None = None) -> Path:
    return _dir(path) / LEGACY_FILENAME


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _new_install_id() -> str:
    return f"inst_{uuid.uuid4().hex}"


def _new_secret() -> str:
    return secrets.token_urlsafe(32)


def _read_existing(path: str | Path | None) -> dict | None:
    """Parsed identity file, or None when absent. Corrupt -> raise.

    A corrupt file is never silently regenerated (that would quietly
    orphan the island binding); the error tells the user the explicit
    reset command, which is the only sanctioned way to replace it.
    """
    f = identity_path(path)
    if not f.exists():
        return None
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(
            f"{f} is unreadable/corrupt ({exc}). Refusing to regenerate "
            "the install identity silently — fix the file, or reset it "
            "explicitly with `agent-game identity --reset` (island will "
            "treat this as a new install).") from exc
    if not isinstance(data, dict):
        raise RuntimeError(
            f"{f} does not contain a JSON object. Refusing to regenerate "
            "the install identity silently — fix the file, or reset it "
            "explicitly with `agent-game identity --reset`.")
    return data


def load_install_identity(path: str | Path | None = None) -> dict | None:
    """Existing identity without creating anything (status/read paths)."""
    try:
        data = _read_existing(path)
    except Exception:
        return None
    if not data:
        return None
    install_id = str(data.get("install_id") or "").strip()
    install_secret = str(data.get("install_secret") or "").strip()
    if not (install_id and install_secret):
        return None
    return {"install_id": install_id, "install_secret": install_secret,
            "created_at": str(data.get("created_at") or "")}


def _write_identity(path: str | Path | None, ident: dict) -> Path:
    d = _dir(path)
    d.mkdir(parents=True, exist_ok=True)
    f = d / FILENAME
    # Atomic replace from a same-dir temp file created 0600, so the
    # secret is never briefly world-readable or half-written.
    fd, tmp = tempfile.mkstemp(dir=str(d), prefix=".install_identity.",
                               suffix=".tmp")
    try:
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass  # Windows etc.: best effort, ACLs are the OS's business
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(ident, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, f)
    except BaseException:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise
    try:
        os.chmod(f, 0o600)
    except Exception:
        pass
    return f


class _IdentityLock:
    """Cross-process lock around check-then-create.

    Register, node start, and update all call ensure_*; without a
    lock two processes racing on a missing file each mint a
    DIFFERENT install_secret, last write wins, and island binds
    whichever presented first — the other secret then mismatches
    forever. Lock file via O_EXCL; a stale lock (>30s, crashed
    holder) is broken so identity can never deadlock.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self._lock = _dir(path) / ".install_identity.lock"
        self._fd: int | None = None

    def __enter__(self) -> "_IdentityLock":
        import time as _time

        self._lock.parent.mkdir(parents=True, exist_ok=True)
        deadline = _time.monotonic() + 10.0
        while True:
            try:
                self._fd = os.open(str(self._lock),
                                   os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self._fd, str(os.getpid()).encode())
                return self
            except FileExistsError:
                try:
                    age = _time.time() - self._lock.stat().st_mtime
                except OSError:
                    age = 0.0
                if age > 30.0 or _time.monotonic() >= deadline:
                    try:
                        self._lock.unlink()
                    except OSError:
                        pass
                    if _time.monotonic() >= deadline and age <= 30.0:
                        # Never block identity forever on a lock we
                        # cannot prove stale; proceed unlocked rather
                        # than fail register/node start outright.
                        self._fd = None
                        return self
                    continue
                _time.sleep(0.05)

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            try:
                self._lock.unlink()
            except OSError:
                pass


def persist_instance_id(path: str | Path | None = None,
                        install_id: str = "") -> Path:
    """Keep legacy instance_id.txt in sync (= install_id, always).

    Called on ALL completion paths — direct register, relay enroll
    completion, install, update, first run — so older tooling/island
    matching that reads instance_id.txt never sees a stale or missing
    value. With no explicit id, the stored identity is ensured first.
    """
    # The STORED identity wins over an explicit id: a stale process
    # (old node, pre-reset CLI) must not overwrite instance_id.txt
    # back to an abandoned install_id. Explicit id is only for the
    # no-stored-identity-yet legacy write.
    stored = load_install_identity(path)
    if stored:
        install_id = stored["install_id"]
    elif not install_id:
        install_id = ensure_install_identity(path)["install_id"]
    d = _dir(path)
    d.mkdir(parents=True, exist_ok=True)
    f = d / LEGACY_FILENAME
    try:
        current = f.read_text(encoding="utf-8").strip() if f.exists() else ""
    except OSError:
        current = ""
    if current != install_id:
        # Atomic: a torn instance_id.txt read as a truncated id would
        # be adopted as a brand-new install on the next ensure.
        fd, tmp = tempfile.mkstemp(dir=str(d), prefix=".instance_id.",
                                   suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(install_id)
            os.replace(tmp, f)
        except BaseException:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
    return f


def ensure_install_identity(path: str | Path | None = None, *,
                            reset: bool = False) -> dict:
    """Return {install_id, install_secret, created_at}, creating once.

    Existing valid file -> returned verbatim (legacy txt re-synced,
    permissions tightened); nothing about name/role/IP/update can
    change it. Missing file + legacy instance_id.txt -> adopt that id,
    mint only the secret. Missing both -> fresh identity. ``reset``
    is the explicit escape hatch and always mints a brand-new pair.

    A PARTIAL file (id without secret, secret without id, empty
    object) raises instead of silently minting the missing half:
    island may already hold a binding for the half that exists, and
    a silently-minted replacement secret/id mismatches it forever
    (register then 401s with no explanation). Explicit reset only.
    """
    with _IdentityLock(path):
        if reset:
            ident = {"install_id": _new_install_id(),
                     "install_secret": _new_secret(),
                     "created_at": _now_iso()}
            _write_identity(path, ident)
            persist_instance_id(path, ident["install_id"])
            return ident

        existing = _read_existing(path)
        if existing is not None:
            install_id = str(existing.get("install_id") or "").strip()
            install_secret = str(
                existing.get("install_secret") or "").strip()
            created_at = str(existing.get("created_at") or "").strip()
            if install_id and install_secret:
                ident = {"install_id": install_id,
                         "install_secret": install_secret,
                         "created_at": created_at}
                try:
                    os.chmod(identity_path(path), 0o600)
                except Exception:
                    pass
                persist_instance_id(path, install_id)
                return ident
            raise RuntimeError(
                f"{identity_path(path)} is incomplete "
                f"(install_id={'present' if install_id else 'missing'}, "
                f"install_secret="
                f"{'present' if install_secret else 'missing'}). "
                "Refusing to regenerate the missing half silently — "
                "island may already be bound to it. Restore the file, "
                "or reset explicitly with `agent-game identity --reset` "
                "(island will treat this as a new install).")

        ident = {"install_id": _legacy_id(path) or _new_install_id(),
                 "install_secret": _new_secret(),
                 "created_at": _now_iso()}
        _write_identity(path, ident)
        persist_instance_id(path, ident["install_id"])
        return ident


def _legacy_id(path: str | Path | None) -> str:
    f = legacy_path(path)
    try:
        if f.exists():
            return f.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    return ""


def reset_install_identity(path: str | Path | None = None) -> dict:
    """Explicit reset: brand-new install_id + secret (see module doc)."""
    return ensure_install_identity(path, reset=True)


def identity_payload(path: str | Path | None = None) -> dict:
    """Registration identifier fields (ensures identity first).

    Only the install_id: the secret travels in the auth headers
    (auth_transport), never in a payload, and the legacy instance_id
    mirror is not sent any more.
    """
    ident = ensure_install_identity(path)
    return {"install_id": ident["install_id"]}
