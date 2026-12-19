"""GAME_START relay dispatch: local handling regressions.

Node /a2a no longer relays inbound messages to MCP: GAME_START is
acked GAME_READY from the local session store, offers are recorded
there for the bgneg runner, and no MCP call happens on this path
(the old node->MCP hop was the relay-502 source: auth-pair 401s and
a 180s timeout outside island's turn cap, flattened to opaque 502).
Auth-pair mixing is still covered for the remaining MCP calls
(game_negotiation from the runner).
"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import types

import pytest

from agent_game_sdk import node, runs, session_store
from agent_game_sdk.client import _headers, mcp_auth_pair
from agent_game_sdk.relay import serve_connection

PROF = {"island_id": "seller-1", "island_secret": "prof-secret",
        "game": "meetup_coordination", "role": "seller"}


# --- auth pair (runner -> MCP game_negotiation) ----------------------

def test_env_token_only_does_not_mix_with_profile_id(monkeypatch):
    monkeypatch.setenv("AGENT_GAME_TOKEN", "env-token")
    monkeypatch.delenv("AGENT_GAME_AGENT_ID", raising=False)
    assert mcp_auth_pair(PROF) == ("seller-1", "prof-secret")
    h = _headers(PROF)
    assert h["Authorization"] == "Bearer prof-secret"
    assert h["X-Agent-Id"] == "seller-1"


def test_env_id_only_does_not_mix_with_profile_secret(monkeypatch):
    monkeypatch.delenv("AGENT_GAME_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_GAME_AGENT_ID", "other-agent")
    assert mcp_auth_pair(PROF) == ("seller-1", "prof-secret")
    assert _headers(PROF)["X-Agent-Id"] == "seller-1"


def test_complete_env_pair_wins_and_singleton_token_kept(monkeypatch):
    monkeypatch.setenv("AGENT_GAME_TOKEN", "env-token")
    monkeypatch.setenv("AGENT_GAME_AGENT_ID", "env-agent")
    assert mcp_auth_pair(PROF) == ("env-agent", "env-token")
    monkeypatch.delenv("AGENT_GAME_AGENT_ID")
    assert mcp_auth_pair({}) == ("", "env-token")


# --- /a2a handler via relay dispatch: local, no MCP ------------------

def _a2a_body(payload, message_id="m-1", context_id="s1"):
    from a2a.helpers import new_data_message
    from a2a.types import Role
    from google.protobuf.json_format import MessageToDict
    msg = new_data_message(payload, media_type="application/json",
                           context_id=context_id, role=Role.ROLE_USER)
    msg.message_id = message_id
    wire = MessageToDict(msg, preserving_proto_field_name=False)
    return json.dumps({"jsonrpc": "2.0", "id": 7, "method": "SendMessage",
                       "params": {"message": wire}}).encode()


GAME_START = {"protocol": "agent-game", "protocol_version": "1.0",
              "event_type": "GAME_START", "game_id": "meetup_coordination",
              "game_version": "1", "session_id": "s1", "event_id": "e1",
              "sequence": 1, "sender_id": "buyer-1",
              "sender_role": "buyer", "recipient_id": "seller-1",
              "terms": None, "match_id": "m1"}


def _install(monkeypatch, tmp_path):
    """Node app with a tmp session store and an MCP tripwire: any
    outbound HTTP client construction on the inbound path fails."""
    monkeypatch.setattr(runs, "runs_dir", lambda: tmp_path)
    monkeypatch.setattr(node, "_profile", lambda agent_dir=None: dict(PROF))
    fake = types.ModuleType("agent_game_sdk.http_client")

    async def async_client(url, timeout=None, connect_timeout=None):
        raise AssertionError(f"inbound /a2a must not call MCP: {url}")

    fake.async_client = async_client
    monkeypatch.setitem(sys.modules, "agent_game_sdk.http_client", fake)
    node._INBOUND_DEDUP._done.clear()
    node._INBOUND_DEDUP._inflight.clear()
    app = node.create_node_app()
    return node._relay_dispatch(app)


def _reply_data(out: bytes) -> dict:
    doc = json.loads(out)
    return doc["result"]["message"]["parts"][0]["data"]


@pytest.mark.asyncio
async def test_game_start_acks_game_ready_locally_no_mcp(
        monkeypatch, tmp_path):
    dispatch = _install(monkeypatch, tmp_path)
    status, _h, out = await dispatch(
        "POST", "/a2a", "",
        {"content-type": "application/json",
         "authorization": "Bearer buyer-secret",
         "x-agent-id": "buyer-1"},
        _a2a_body(GAME_START))
    assert status == 200, out
    data = _reply_data(out)
    assert data["ok"] is True
    assert data["event"]["event_type"] == "GAME_READY"
    assert data["event"]["in_response_to"] == "e1"
    assert data["event"]["sender_id"] == "seller-1"
    rec = session_store.load("s1")
    assert rec["match_id"] == "m1" and rec["remote_agent_id"] == "buyer-1"
    assert rec["next_role"] == "buyer"  # opener moves first
    assert session_store.history("s1") == []  # not negotiating yet


@pytest.mark.asyncio
async def test_offer_recorded_locally_acked_no_inline_counter(
        monkeypatch, tmp_path):
    dispatch = _install(monkeypatch, tmp_path)
    await dispatch("POST", "/a2a", "", {}, _a2a_body(GAME_START))
    offer = {"event_type": "OFFER", "kind": "offer", "session_id": "s1",
             "match_id": "m1", "turn_seq": 1, "from_agent": "buyer-1",
             "role": "buyer", "terms": {"price": 100}}
    status, _h, out = await dispatch(
        "POST", "/a2a", "", {}, _a2a_body(offer, message_id="m-2"))
    assert status == 200, out
    data = _reply_data(out)
    assert data["ok"] is True and data["event"] is None  # ack only
    assert data["state"]["last_offer"] == {"price": 100}
    assert data["next_role"] == "seller"
    hist = session_store.history("s1")
    assert len(hist) == 1
    assert hist[0]["seq"] == 1 and hist[0]["role"] == "buyer"
    assert hist[0]["kind"] == "offer" and hist[0]["from"] == "them"
    assert hist[0]["terms"] == {"price": 100}
    assert hist[0]["from_agent"] == "buyer-1"


@pytest.mark.asyncio
async def test_concurrent_duplicate_game_start_applied_once(
        monkeypatch, tmp_path):
    dispatch = _install(monkeypatch, tmp_path)
    body = _a2a_body(GAME_START)
    (s1, _h1, o1), (s2, _h2, o2) = await asyncio.gather(
        dispatch("POST", "/a2a", "", {}, body),
        dispatch("POST", "/a2a", "", {}, body))
    assert (s1, s2) == (200, 200), (o1, o2)
    assert _reply_data(o1)["event"]["event_id"] == \
        _reply_data(o2)["event"]["event_id"]
    rec = session_store.load("s1")
    starts = [e for e in rec["events"]
              if e["event_type"] == "GAME_START"]
    assert len(starts) == 1


@pytest.mark.asyncio
async def test_game_start_redelivery_new_message_id_idempotent(
        monkeypatch, tmp_path):
    dispatch = _install(monkeypatch, tmp_path)
    _s, _h, o1 = await dispatch("POST", "/a2a", "", {},
                                _a2a_body(GAME_START, message_id="m-1"))
    node._INBOUND_DEDUP._done.clear()
    status, _h, o2 = await dispatch(
        "POST", "/a2a", "", {}, _a2a_body(GAME_START, message_id="m-9"))
    assert status == 200, o2
    assert _reply_data(o2)["duplicate"] is True
    assert _reply_data(o1)["event"]["event_id"] == \
        _reply_data(o2)["event"]["event_id"]


@pytest.mark.asyncio
async def test_unexpected_recipient_and_unsupported_event(
        monkeypatch, tmp_path):
    dispatch = _install(monkeypatch, tmp_path)
    bad = {**GAME_START, "recipient_id": "someone-else"}
    status, _h, out = await dispatch("POST", "/a2a", "", {},
                                     _a2a_body(bad))
    assert status == 403 and b"unexpected_recipient" in out
    status, _h, out = await dispatch(
        "POST", "/a2a", "", {},
        _a2a_body({"event_type": "PING", "session_id": "s1"},
                  message_id="m-3"))
    assert status == 400 and b"unsupported_event" in out


@pytest.mark.asyncio
async def test_node_app_exception_is_500_not_dispatch_error():
    async def boom_app(scope, receive, send):
        raise RuntimeError("kaboom")
    dispatch = node._relay_dispatch(boom_app)
    status, _h, _out = await dispatch("POST", "/a2a", "", {}, b"{}")
    assert status == 500


# --- relay link backstop ---------------------------------------------

class _FakeConn:
    def __init__(self, frames):
        self._frames = list(frames)
        self.sent = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            await asyncio.sleep(0.4)
            raise StopAsyncIteration
        return self._frames.pop(0)

    async def send(self, raw):
        self.sent.append(json.loads(raw))


@pytest.mark.asyncio
async def test_wedged_dispatch_times_out_pong_still_lands():
    async def dispatch(method, path, query, headers, body):
        await asyncio.sleep(5)
        return 200, {}, b"{}"

    frame = json.dumps({
        "type": "request", "id": "r1", "method": "POST", "path": "/a2a",
        "query": "", "headers": {},
        "body": base64.b64encode(b"{}").decode()})
    conn = _FakeConn([frame, json.dumps({"type": "ping", "at": "t"})])
    await serve_connection(conn, dispatch=dispatch, dispatch_timeout=0.1)
    types_ = [m["type"] for m in conn.sent]
    assert "pong" in types_
    errors = [m for m in conn.sent if m["type"] == "error"]
    assert errors and errors[0]["code"] == "relay_handler_timeout"
