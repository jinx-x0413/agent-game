"""Shared httpx clients with one TLS decision baked in at construction.

The policy (see ``tls``) is applied once, when a client is built:

  * base URL scheme checked (https, or loopback http)
  * ``verify`` = platform trust store (tunnel paths); the island CA
    bundle is added only for ``trust="direct"`` (direct LAN A2A)
  * ``trust_env=False`` so HTTPS_PROXY / SSL_CERT_FILE cannot reroute or relax it
  * fixed timeouts and a bounded connection pool
  * ``AGENT_GAME_PIN_SHA256`` verified by a handshake preflight; a mismatch
    refuses to build the client at all

Requests reuse the client (sync singleton per origin; async singleton per
event loop) instead of wrapping a fresh client around every call.
"""
from __future__ import annotations

import asyncio
import threading
import weakref
from typing import Any

import httpx

from . import tls

USER_AGENT = "agent-game-sdk/0.1 (+tls)"
_SYNC: dict[tuple, httpx.Client] = {}
_SYNC_LOCK = threading.Lock()
_ASYNC: "weakref.WeakKeyDictionary[Any, dict[tuple, httpx.AsyncClient]]" = (
    weakref.WeakKeyDictionary())
_ASYNC_LOCK = threading.Lock()


def _limits() -> httpx.Limits:
    return httpx.Limits(max_connections=tls.MAX_CONNECTIONS,
                        max_keepalive_connections=tls.MAX_KEEPALIVE)


def _bundle_stamp() -> tuple:
    """(path, mtime_ns, size) of the pinned CA bundle.

    In the client cache key so a CA refresh (atomic bundle replace)
    makes the NEXT sync_client() build a fresh SSLContext instead of
    reusing the singleton that still trusts the rotated-away CA.
    """
    import os

    path = tls.ca_bundle()
    if not path:
        return ("", 0, 0)
    try:
        st = os.stat(path)
        return (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return (path, 0, 0)


def _cert_stamp(client_cert) -> tuple:
    if not client_cert:
        return ()
    import os

    out = []
    for path in client_cert:
        try:
            st = os.stat(path)
            out.append((path, st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((path, 0, 0))
    return tuple(out)


def _key(url: str, timeout: float, connect_timeout: float,
         trust: str = tls.TRUST_SYSTEM, client_cert=None) -> tuple:
    # Bundle stamp only matters for direct trust; system-trust clients
    # must not be rebuilt (or widened) when the island CA rotates.
    stamp = _bundle_stamp() if trust == tls.TRUST_DIRECT else ("", 0, 0)
    return (tls.origin(url), round(float(timeout), 3),
            round(float(connect_timeout), 3), stamp,
            tls.pin_value(), trust, _cert_stamp(client_cert))


def build_kwargs(url: str, *, timeout: float = 30.0,
                 connect_timeout: float = 5.0,
                 trust: str = tls.TRUST_SYSTEM,
                 client_cert=None,
                 headers: dict[str, str] | None = None) -> dict[str, Any]:
    """TLS/transport kwargs for a client built elsewhere (a2a transport).

    Default trust is system-only (tunnel https). Direct LAN A2A passes
    trust="direct" to add the island CA bundle for peer verification.
    """
    verify = tls.verify_for(url, trust=trust, client_cert=client_cert)
    pin = tls.pin_value()
    if pin and verify is not False:
        # Fail fast with a readable error before any request goes out.
        tls.handshake(url, timeout=connect_timeout, pin=pin)
    return {
        "verify": verify,
        "trust_env": False,
        "follow_redirects": False,
        "timeout": httpx.Timeout(float(timeout), connect=float(connect_timeout)),
        "limits": _limits(),
        "headers": {"User-Agent": USER_AGENT, **(headers or {})},
    }


def sync_client(url: str, *, timeout: float = 30.0,
                connect_timeout: float = 5.0,
                trust: str = tls.TRUST_SYSTEM,
                client_cert=None) -> httpx.Client:
    """Process-wide client for one origin + timeout, built once."""
    key = _key(url, timeout, connect_timeout, trust, client_cert)
    client = _SYNC.get(key)
    if client is not None and not client.is_closed:
        return client
    with _SYNC_LOCK:
        client = _SYNC.get(key)
        if client is not None and not client.is_closed:
            return client
        client = httpx.Client(**build_kwargs(url, timeout=timeout,
                                             connect_timeout=connect_timeout,
                                             trust=trust,
                                             client_cert=client_cert))
        _SYNC[key] = client
        return client


async def async_client(url: str, *, timeout: float = 120.0,
                       connect_timeout: float = 10.0,
                       trust: str = tls.TRUST_SYSTEM,
                       client_cert=None,
                       headers: dict[str, str] | None = None) -> httpx.AsyncClient:
    """One AsyncClient per (event loop, origin, timeout).

    ``headers`` (auth proof for relay A2A) are baked at build; callers
    with per-send headers must not share the cached client across
    identities -- the proof headers join the cache key via origin only
    because one process serves one install identity.
    """
    loop = asyncio.get_running_loop()
    key = _key(url, timeout, connect_timeout, trust, client_cert)
    with _ASYNC_LOCK:
        per_loop = _ASYNC.setdefault(loop, {})
        client = per_loop.get(key)
        if client is not None and not client.is_closed:
            return client
    client = httpx.AsyncClient(**build_kwargs(url, timeout=timeout,
                                              connect_timeout=connect_timeout,
                                              trust=trust,
                                              client_cert=client_cert,
                                              headers=headers))
    with _ASYNC_LOCK:
        per_loop = _ASYNC.setdefault(loop, {})
        existing = per_loop.get(key)
        if existing is not None and not existing.is_closed:
            # Another coroutine won the race; keep one pool.
            asyncio.ensure_future(client.aclose())
            return existing
        per_loop[key] = client
        return client


def close_sync() -> None:
    with _SYNC_LOCK:
        for client in _SYNC.values():
            try:
                client.close()
            except Exception:
                pass
        _SYNC.clear()


async def aclose_async() -> None:
    loop = asyncio.get_running_loop()
    with _ASYNC_LOCK:
        per_loop = _ASYNC.pop(loop, {})
    for client in per_loop.values():
        try:
            await client.aclose()
        except Exception:
            pass


def stats() -> dict[str, int]:
    return {"sync_clients": len(_SYNC),
            "async_event_loops": len(_ASYNC)}


def _ca_base_for(url: str, ca_base_url: str = "") -> str:
    """Where /ca.pem lives for a client URL: explicit base wins; an
    MCP .../mcp URL trims to its root; anything else is taken as the
    island base itself (island.py passes the island base, prefix and
    all, e.g. https://host/island)."""
    base = (ca_base_url or url or "").strip().rstrip("/")
    if base.endswith("/mcp"):
        base = base[: -len("/mcp")]
    return base


def _refresh_ca(url: str, ca_base_url: str = "") -> bool:
    """Fetch+pin the current island CA. True when the bundle changed
    (or was newly written) so a retry is worthwhile."""
    import logging

    log = logging.getLogger("agent_game_sdk.http_client")
    base = _ca_base_for(url, ca_base_url)
    if not base.lower().startswith("https://"):
        return False  # plaintext loopback: no CA to refresh
    try:
        from . import ca_bootstrap

        result = ca_bootstrap.refresh_island_ca(
            base, log=lambda line: log.warning("%s", line))
    except Exception as exc:  # noqa: BLE001 - retry decision only
        log.warning("CA refresh failed for %s: %s", base, exc)
        return False
    if result.get("changed"):
        log.warning("CA bundle refreshed for %s (%s) — retrying once; "
                    "node cert reissues on next register/node start",
                    base, result.get("fingerprint", ""))
        return True
    if result.get("ok") and result.get("mode") not in ("env",):
        # Bundle (re)written even if fingerprint matched the first
        # block (e.g. file was missing): a fresh context may verify.
        return True
    if result.get("mode") == "env":
        log.warning("cert verify failed and %s pins the CA bundle — "
                    "update that file with the island's current "
                    "/ca.pem; not overwriting an operator-set bundle",
                    tls.CA_BUNDLE_ENV)
    return False


def with_ca_refresh(url: str, fn, *, timeout: float = 30.0,
                    connect_timeout: float = 5.0,
                    ca_base_url: str = "",
                    trust: str = tls.TRUST_SYSTEM,
                    client_cert=None):
    """Run fn(client). CA-refresh retry applies ONLY to direct trust:
    tunnel https/wss verifies with system CAs, so an island CA rotation
    can never break it and refreshing the bundle there is meaningless.
    For trust="direct", a cert-verify failure refreshes the pinned CA
    (system-CA-verified /ca.pem fetch, atomic replace) and retries ONCE.
    No verify=False fallback, ever."""
    client = sync_client(url, timeout=timeout,
                         connect_timeout=connect_timeout, trust=trust,
                         client_cert=client_cert)
    try:
        return fn(client)
    except Exception as exc:
        if trust != tls.TRUST_DIRECT \
                or not tls.is_cert_verify_error(exc):
            raise
        if not _refresh_ca(url, ca_base_url):
            raise
    close_sync()
    client = sync_client(url, timeout=timeout,
                         connect_timeout=connect_timeout, trust=trust,
                         client_cert=client_cert)
    return fn(client)


async def async_with_ca_refresh(url: str, fn, *, timeout: float = 120.0,
                                connect_timeout: float = 10.0,
                                ca_base_url: str = "",
                                trust: str = tls.TRUST_SYSTEM,
                                client_cert=None):
    """Async twin of with_ca_refresh (refresh only for direct trust)."""
    client = await async_client(url, timeout=timeout,
                                connect_timeout=connect_timeout, trust=trust,
                                client_cert=client_cert)
    try:
        return await fn(client)
    except Exception as exc:
        if trust != tls.TRUST_DIRECT \
                or not tls.is_cert_verify_error(exc):
            raise
        if not _refresh_ca(url, ca_base_url):
            raise
    await aclose_async()
    client = await async_client(url, timeout=timeout,
                                connect_timeout=connect_timeout, trust=trust,
                                client_cert=client_cert)
    return await fn(client)
