"""SDK-owned A2A transport: this client IS the A2A server/citizen.

No engine imports, no other-project paths. Pure wire protocol over httpx +
a2a-sdk: discover cards, deliver event payloads the MCP engine computed
(game_decide pending_send wire), and return the opponent's reply for
game_record. Private conditions never leave this machine except as
per-call MCP tool parameters.

Path pinning: `send_payload(agent_url, ...)` delivers to THAT base —
relay or direct, as `routes.RelayFirstRoute` decided. a2a-sdk's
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


def _secure(base: str) -> str:
    """A2A base URL under the TLS policy (https, or loopback http)."""
    text = (base or "").strip().rstrip("/")
    if text.lower().endswith("/a2a"):
        text = text[: -len("/a2a")].rstrip("/")
    if not text:
        raise ValueError("agent_url required")
    return _tls.require_secure_base(text, "peer A2A").rstrip("/")


def _trust_for(base: str) -> str:
    """Relay entry (tunnel https) = system CAs only. Direct LAN peer =
    island CA bundle added for node-certificate verification. A public
    non-relay address is refused outright: direct is LAN-only."""
    if "/relay/" in base:
        return _tls.TRUST_SYSTEM
    if not _tls.is_lan_url(base):
        raise ValueError(
            f"direct A2A is LAN-only; refusing public address {base} "
            f"(use the relay path)")
    return _tls.TRUST_DIRECT


def _async_http(base: str, timeout: float) -> httpx.AsyncClient:
    """TLS/transport settings decided once, when this client is built.

    a2a closes the httpx client it is handed, so this is one client per A2A
    exchange; the TLS decision (verify, CA bundle, pin, no proxy env) is
    still fixed here and never re-decided per request.
    """
    return httpx.AsyncClient(**_hc.build_kwargs(
        base, timeout=timeout, connect_timeout=min(10.0, timeout),
        trust=_trust_for(base)))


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


async def discover_card(agent_url: str, timeout: float = 10.0) -> dict[str, Any]:
    """Fetch a remote agent's A2A card (dict)."""
    from google.protobuf.json_format import MessageToDict
    from a2a.client import A2ACardResolver
    base = _secure(agent_url)
    async with httpx.AsyncClient(**_hc.build_kwargs(
            base, timeout=timeout, connect_timeout=min(10.0, timeout),
            trust=_trust_for(base))) as http:
        card = await A2ACardResolver(http, base).get_agent_card()
    return MessageToDict(card, preserving_proto_field_name=False)


# Default A2A timeout 135s sits OUTSIDE island's 120s relay turn cap
# (node MCP budget 110s < dispatch 115s < island 120s < sender 135s),
# so island's relay_timeout/detail reaches the sender instead of the
# sender's own read timeout firing first and hiding the hop.
async def send_payload(agent_url: str, payload: dict[str, Any],
                       context_id: str, timeout: float = 135.0,
                       message_id: str | None = None) -> dict[str, Any]:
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
    http = _async_http(base, timeout)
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
                      message_id: str | None = None) -> dict[str, Any]:
    """Blocking wrapper for CLI use (the `send_fn` RelayFirstRoute calls)."""
    import asyncio
    return asyncio.run(send_payload(agent_url, payload, context_id, timeout,
                                    message_id=message_id))


def sync_discover_card(agent_url: str, timeout: float = 10.0) -> dict[str, Any]:
    """Blocking wrapper for CLI use."""
    import asyncio
    return asyncio.run(discover_card(agent_url, timeout))
