"""Relay socket: ping/pong + concurrent dispatch regressions.

A long GAME_START dispatch must not block island ping/pong
(last_pong_at missing -> idle close) or queue a card GET behind it.
"""
from __future__ import annotations

import asyncio
import base64
import json

import pytest

from agent_game_sdk.relay import serve_connection


class FakeConn:
    def __init__(self, frames):
        self._frames = list(frames)
        self.sent = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            # Let in-flight dispatch tasks finish before closing.
            await asyncio.sleep(0.6)
            raise StopAsyncIteration
        await asyncio.sleep(0.01)
        return self._frames.pop(0)

    async def send(self, raw):
        self.sent.append(json.loads(raw))


def request_frame(req_id, path):
    return json.dumps({
        "type": "request", "id": req_id, "method": "POST",
        "path": path, "query": "", "headers": {},
        "body": base64.b64encode(b"{}").decode()})


@pytest.mark.asyncio
async def test_pong_and_card_not_blocked_by_slow_game_start():
    order = []

    async def dispatch(method, path, query, headers, body):
        if path == "/a2a":
            await asyncio.sleep(0.3)
            order.append("a2a")
            return 200, {"content-type": "application/json"}, b'{"ok":true}'
        order.append("card")
        return 200, {"content-type": "application/json"}, b'{"card":true}'

    conn = FakeConn([
        request_frame("r1", "/a2a"),
        json.dumps({"type": "ping", "at": "t1"}),
        request_frame("r2", "/.well-known/agent-card.json"),
    ])
    reason = await serve_connection(conn, dispatch=dispatch)
    assert reason == "closed"
    types = [m["type"] for m in conn.sent]
    assert "pong" in types
    # Pong + card completed before the slow GAME_START response.
    assert types.index("pong") < len(types) - 1
    assert order == ["card", "a2a"]
    responses = {m["id"]: m for m in conn.sent if m["type"] == "response"}
    assert responses["r1"]["status"] == 200
    assert responses["r2"]["status"] == 200
