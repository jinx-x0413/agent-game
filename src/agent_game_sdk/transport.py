"""SDK-owned A2A transport: this client IS the A2A server/citizen.

No engine imports, no other-project paths. Pure wire protocol over httpx +
a2a-sdk: discover cards, deliver event payloads the MCP engine computed
(game_decide pending_send wire), and return the opponent's reply for
game_record. Private conditions never leave this machine except as
per-call MCP tool parameters.

Path pinning: `send_payload(agent_url, ...)` delivers to THAT base —
relay or direct, as `routes.PeerChannel` decided.

Authentication follows the path (auth_transport parent): a relay base
is an island server call (install-identity headers); a direct LAN base
is island-CA mTLS with no headers -- the install secret never travels
to a peer, and no OAuth is involved on either peer path. a2a-sdk's
`create_client(url)` would instead POST to the card's first
supportedInterfaces URL (the peer's relay default, or worse, a stale
loopback), silently ignoring the chosen path. So the card is resolved
from the chosen base and its interface list is pinned to
`{base}/a2a` before the client is built. The card still proves the
peer speaks A2A; the route decides where the message actually goes.
"""
from __future__ import annotations

from typing import Any

import httpx

from . import http_client as _hc
from . import tls as _tls
from .auth_transport import (TARGET_PEER_DIRECT, TARGET_PEER_RELAY,
                             AuthenticatedTransport, AuthProof,
                             CredentialManager)


def _secure(base: str) -> str:
    """A2A base URL under the TLS policy (https, or loopback http)."""
    text = (base or "").strip().rstrip("/")
    if text.lower().endswith("/a2a"):
        text = text[: -len("/a2a")].rstrip("/")
    if not text:
        raise ValueError("agent_url required")
    return _tls.require_secure_base(text, "peer A2A").rstrip("/")


def _target_kind(base: str) -> str:
    """Relay entry = island server call; LAN base = direct peer mTLS.

    A public non-relay address is refused outright: direct is LAN-only.
    """
    if "/relay/" in base:
        return TARGET_PEER_RELAY
    if not _tls.is_lan_url(base):
        raise ValueError(
            f"direct A2A is LAN-only; refusing public address {base} "
            f"(use the relay path)")
    return TARGET_PEER_DIRECT


class _A2aHttpTransport(AuthenticatedTransport):
    """HTTP child for A2A: builds the httpx client the proof dictates.

    a2a closes the httpx client it is handed, so this is one client per
    A2A exchange; the auth/TLS decision (proof headers, trust scope,
    client certificate) is fixed by the parent before this runs.
    """

    def _exchange(self, proof: AuthProof, method: str, url: str, *,
                  timeout: float = 135.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(**_hc.build_kwargs(
            url, timeout=timeout, connect_timeout=min(10.0, timeout),
            trust=proof.trust, client_cert=proof.client_cert,
            headers=proof.headers))


def _async_http(base: str, timeout: float,
                agent_dir=None) -> httpx.AsyncClient:
    transport = _A2aHttpTransport(CredentialManager(agent_dir))
    return transport.request(_target_kind(base), "OPEN", base,
                             timeout=timeout)


def _pin_card_to_base(card: Any, base: str) -> Any:
    """Rewrite a resolved card so its only interface is `{base}/a2a`.

    Protocol binding / version / tenant are copied from the card's
    first JSONRPC interface (else its first interface, else defaults).
    """
    from a2a.types import AgentInterface

    template = None
    for iface in card.supported_interfaces:
        if str(iface.protocol_binding or "").upper() == "JSONRPC":
            template = iface
            break
        if template is None:
            template = iface
    pinned = AgentInterface(
        url=base.rstrip("/") + "/a2a",
        protocol_binding=(template.protocol_binding if template
                          else "JSONRPC"),
        protocol_version=(template.protocol_version if template else ""),
        tenant=(template.tenant if template else ""),
    )
    del card.supported_interfaces[:]
    card.supported_interfaces.append(pinned)
    return card


async def discover_card(agent_url: str, timeout: float = 10.0,
                        agent_dir=None) -> dict[str, Any]:
    """Fetch a remote agent's A2A card (dict), path-authenticated."""
    from google.protobuf.json_format import MessageToDict
    from a2a.client import A2ACardResolver
    base = _secure(agent_url)
    async with _async_http(base, timeout, agent_dir=agent_dir) as http:
        card = await A2ACardResolver(http, base).get_agent_card()
    return MessageToDict(card, preserving_proto_field_name=False)


# Default A2A timeout 135s sits OUTSIDE island's 120s relay turn cap
# (node MCP budget 110s < dispatch 115s < island 120s < sender 135s),
# so island's relay_timeout/detail reaches the sender instead of the
# sender's own read timeout firing first and hiding the hop.
async def send_payload(agent_url: str, payload: dict[str, Any],
                       context_id: str, timeout: float = 135.0,
                       message_id: str | None = None,
                       agent_dir=None) -> dict[str, Any]:
    """POST one game event payload to the opponent's /a2a at `agent_url`.

    `message_id` is the A2A envelope id: pass a stable one when the
    same message may be retried over another path (relay <-> direct)
    so the peer can dedup a copy that landed before its reply was
    lost. Returns the opponent's structured reply (dict).
    """
    from a2a.client import A2ACardResolver, ClientConfig, create_client
    from a2a.helpers import get_data_parts, new_data_message
    from a2a.types import Role, SendMessageRequest
    base = _secure(agent_url)
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    http = _async_http(base, timeout, agent_dir=agent_dir)
    client = None
    try:
        card = await A2ACardResolver(http, base).get_agent_card()
        _pin_card_to_base(card, base)
        client = await create_client(card, client_config=ClientConfig(
            streaming=False, httpx_client=http))
        message = new_data_message(payload, media_type="application/json",
                                   context_id=context_id or None,
                                   role=Role.ROLE_USER)
        if message_id:
            message.message_id = str(message_id)
        request = SendMessageRequest(message=message)
        async for chunk in client.send_message(request):
            if chunk.HasField("message"):
                parts = get_data_parts(chunk.message.parts)
                if not parts:
                    raise ValueError("A2A response has no structured game data")
                part = parts[0]
                return part if isinstance(part, dict) else {"result": part}
            if chunk.HasField("task"):
                raise ValueError("expected an immediate A2A Message response")
        raise ValueError("A2A response ended without a structured Message")
    finally:
        if client is not None:
            await client.close()
        else:
            await http.aclose()


def sync_send_payload(agent_url: str, payload: dict[str, Any],
                      context_id: str, timeout: float = 135.0,
                      message_id: str | None = None,
                      agent_dir=None) -> dict[str, Any]:
    """Blocking wrapper for CLI use (the `send_fn` PeerChannel calls)."""
    import asyncio
    return asyncio.run(send_payload(agent_url, payload, context_id, timeout,
                                    message_id=message_id,
                                    agent_dir=agent_dir))


def sync_discover_card(agent_url: str, timeout: float = 10.0,
                       agent_dir=None) -> dict[str, Any]:
    """Blocking wrapper for CLI use."""
    import asyncio
    return asyncio.run(discover_card(agent_url, timeout,
                                     agent_dir=agent_dir))
