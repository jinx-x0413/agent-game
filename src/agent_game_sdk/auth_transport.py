"""Authenticated transport: the parent owns authentication, children own
the wire protocol.

One rule per target kind, enforced here and nowhere else:

  * ``server``      SDK -> island / game-mcp (HTTP or relay WebSocket):
                    install identity only --
                    ``Authorization: Bearer <install_secret>`` +
                    ``X-Install-Id: <install_id>``. The agent id is an
                    identifier (body / query / path), never a credential;
                    there is no agent-secret path and no unauthenticated
                    send: missing install identity raises before any
                    byte leaves.
  * ``peer_direct`` node <-> node on the same network: island-CA mTLS.
                    The peer's node certificate is verified against the
                    island CA bundle AND this node's island-CA-signed
                    certificate is presented for the peer to verify.
                    No install secret ever travels to a peer, and no
                    OAuth is involved.
  * ``peer_relay``  peer traffic through island's relay entry: that is a
                    server call, so install identity (island is the
                    trusted intermediary; no CA check, no OAuth).

Children (``HttpTransport``, ``WebSocketTransport``) only implement how
bytes move (``_exchange`` / ``_open``). They cannot override
``request`` / ``connect`` / ``authorize`` -- the auth order
(authorize -> open -> encode -> send) is fixed in the parent, so a new
protocol or a new feature cannot accidentally ship an unauthenticated
path. Header assembly lives in ``InstallIdentityAuth.prove`` alone.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import tls as _tls

TARGET_SERVER = "server"
TARGET_PEER_DIRECT = "peer_direct"
TARGET_PEER_RELAY = "peer_relay"

# Caller-supplied copies of these are always stripped: the proof the
# parent built is the only auth material on the wire.
_AUTH_HEADERS = {"authorization", "x-agent-id", "x-install-id",
                 "x-install-secret", "x-instance-id"}


class AuthUnavailable(RuntimeError):
    """No credential for the target kind: refuse to send at all."""


@dataclass(frozen=True)
class AuthProof:
    """What one authorized send carries. Built only by a strategy."""

    headers: dict[str, str] = field(default_factory=dict)
    trust: str = _tls.TRUST_SYSTEM
    client_cert: tuple[str, str] | None = None


class CredentialManager:
    """Install identity + node certificate, from one agent dir.

    An explicit install pair (register flow, tests) wins; otherwise the
    shared ``install_identity.json`` is ensured (created once, legacy
    ``instance_id.txt`` adopted -- see install_identity.py). Secrets are
    handed only to the strategy that builds the proof.
    """

    def __init__(self, agent_dir: str | Path | None = None, *,
                 install_id: str = "", install_secret: str = "") -> None:
        self.agent_dir = agent_dir
        self._explicit = (install_id.strip(), install_secret.strip())
        self._cached: dict | None = None

    def install_identity(self) -> dict:
        if self._explicit[0] and self._explicit[1]:
            return {"install_id": self._explicit[0],
                    "install_secret": self._explicit[1]}
        if self._cached is None:
            from .install_identity import ensure_install_identity

            self._cached = ensure_install_identity(self.agent_dir)
        return self._cached

    def node_cert_pair(self) -> tuple[str, str] | None:
        """(cert, key) of this node's island-CA-signed certificate."""
        cert = (os.getenv("AGENT_GAME_NODE_TLS_CERT", "") or "").strip()
        key = (os.getenv("AGENT_GAME_NODE_TLS_KEY", "") or "").strip()
        if not (cert and key):
            from .agent import agent_dir as _agent_dir

            d = _agent_dir(self.agent_dir) / "tls"
            cert = cert or str(d / "node.crt")
            key = key or str(d / "node.key")
        if cert and key and Path(cert).is_file() and Path(key).is_file():
            return cert, key
        return None


class AuthStrategy:
    """Builds the proof for one target kind. Knows nothing of routes."""

    def prove(self, credentials: CredentialManager) -> AuthProof:
        raise NotImplementedError


class InstallIdentityAuth(AuthStrategy):
    """SDK -> island/MCP: the single header format (see module doc)."""

    def prove(self, credentials: CredentialManager) -> AuthProof:
        ident = credentials.install_identity()
        install_id = str(ident.get("install_id") or "").strip()
        secret = str(ident.get("install_secret") or "").strip()
        if not (install_id and secret):
            raise AuthUnavailable(
                "install identity unavailable — refusing to call "
                "island/MCP unauthenticated (run `agent-game register`)")
        return AuthProof(headers={
            "Authorization": f"Bearer {secret}",
            "X-Install-Id": install_id,
        })


class IslandCaAuth(AuthStrategy):
    """Same-network peer: island-CA mTLS, mutual, no headers at all."""

    def prove(self, credentials: CredentialManager) -> AuthProof:
        pair = credentials.node_cert_pair()
        if pair is None:
            raise AuthUnavailable(
                "no island-CA-signed node certificate — direct peer "
                "connection cannot be mutually verified; use relay")
        return AuthProof(headers={}, trust=_tls.TRUST_DIRECT,
                         client_cert=pair)


_DEFAULT_STRATEGIES: dict[str, AuthStrategy] = {
    TARGET_SERVER: InstallIdentityAuth(),
    TARGET_PEER_RELAY: InstallIdentityAuth(),
    TARGET_PEER_DIRECT: IslandCaAuth(),
}


class AuthenticatedTransport:
    """Parent: fixed authorize-then-send order for every protocol."""

    def __init__(self, credentials: CredentialManager | None = None,
                 *, agent_dir: str | Path | None = None,
                 strategies: dict[str, AuthStrategy] | None = None) -> None:
        self.credentials = credentials or CredentialManager(agent_dir)
        self._strategies = dict(_DEFAULT_STRATEGIES)
        if strategies:
            self._strategies.update(strategies)

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for name in ("request", "connect", "authorize"):
            if name in cls.__dict__:
                raise TypeError(
                    f"{cls.__name__} must not override {name}(): "
                    "authentication order is owned by "
                    "AuthenticatedTransport; implement _exchange/_open")

    def authorize(self, target_kind: str) -> AuthProof:
        strategy = self._strategies.get(target_kind)
        if strategy is None:
            raise AuthUnavailable(f"unknown target kind: {target_kind!r}")
        return strategy.prove(self.credentials)

    # -- final entry points (children implement _exchange/_open) ------
    def request(self, target_kind: str, method: str, url: str, **kw: Any):
        proof = self.authorize(target_kind)
        return self._exchange(proof, method, url, **kw)

    def connect(self, target_kind: str, url: str, **kw: Any):
        proof = self.authorize(target_kind)
        return self._open(proof, url, **kw)

    def _exchange(self, proof: AuthProof, method: str, url: str, **kw: Any):
        raise NotImplementedError

    def _open(self, proof: AuthProof, url: str, **kw: Any):
        raise NotImplementedError

    @staticmethod
    def _merge_headers(proof: AuthProof,
                       extra: dict[str, str] | None) -> dict[str, str]:
        headers = {k: v for k, v in (extra or {}).items()
                   if str(k).lower() not in _AUTH_HEADERS}
        headers.update(proof.headers)
        return headers


class HttpTransport(AuthenticatedTransport):
    """HTTP child: httpx via http_client (TLS policy baked at build).

    ``ca_base_url`` is where /ca.pem lives for the direct-trust CA
    refresh retry; server calls never refresh (system-CA tunnel).
    """

    def _exchange(self, proof: AuthProof, method: str, url: str, *,
                  headers: dict[str, str] | None = None,
                  timeout: float = 30.0,
                  ca_base_url: str = "", **kw: Any):
        from . import http_client as _hc

        merged = self._merge_headers(proof, headers)
        return _hc.with_ca_refresh(
            url,
            lambda c: c.request(method, url, headers=merged,
                                timeout=timeout, **kw),
            timeout=timeout,
            connect_timeout=min(10.0, timeout),
            ca_base_url=ca_base_url,
            trust=proof.trust,
            client_cert=proof.client_cert)


class WebSocketTransport(AuthenticatedTransport):
    """WebSocket child: one authenticated connect (relay socket).

    ``agent_id`` / ``enroll_id`` ride the query as identifiers only --
    authentication is the install-identity proof in the headers. The
    enroll id names the pending registration island issued; it is not
    a credential and no enroll token exists any more.
    """

    def _open(self, proof: AuthProof, url: str, *,
              agent_id: str = "", enroll_id: str = "",
              ) -> Callable[[], Awaitable[Any]]:
        from urllib.parse import urlsplit

        try:
            import websockets
        except Exception as exc:  # pragma: no cover - dependency guard
            raise AuthUnavailable(
                "websockets가 설치되어 있지 않습니다: "
                "pip install 'websockets>=12'") from exc
        headers = dict(proof.headers)
        target = url
        ident = (f"enroll={enroll_id}" if enroll_id
                 else f"agent_id={agent_id}" if agent_id else "")
        if ident:
            sep = "&" if "?" in target else "?"
            target = f"{target}{sep}{ident}"
        ssl_ctx = None
        if (urlsplit(url).scheme or "").lower() == "wss":
            # Tunnel wss: system CAs only (public cert at the entry).
            ssl_ctx = _tls.build_context(url, trust=_tls.TRUST_SYSTEM)
            pin = _tls.pin_value()
            if pin:
                _tls.handshake(url.replace("wss://", "https://", 1),
                               pin=pin)

        async def _connect():
            try:
                return await websockets.connect(
                    target, additional_headers=headers, ssl=ssl_ctx,
                    ping_interval=None, max_size=2 * 1024 * 1024)
            except TypeError:  # websockets < 13
                return await websockets.connect(
                    target, extra_headers=headers, ssl=ssl_ctx,
                    ping_interval=None, max_size=2 * 1024 * 1024)

        return _connect
