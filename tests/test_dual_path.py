"""Dual path pins: probe first, fix one path, relay framing and backoff."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

# --------------------------------------------------------------------------
# dual path
# --------------------------------------------------------------------------

class TestDualPath(unittest.TestCase):
    def test_probe_success_pins_direct_and_caches(self):
        from agent_game_sdk import routes
        calls = []

        def probe(url, timeout):
            calls.append((url, timeout))
            return True, "card ok"

        cache: dict = {}
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(routes, "save_cache", lambda *a, **k: None):
                d = routes.choose("https://192.0.2.11:413", "https://island/relay/a",
                                  "auto", cache=cache, probe=probe, now=1000.0)
                self.assertEqual(d["path"], "direct")
                self.assertEqual(d["base_url"], "https://192.0.2.11:413")
                self.assertEqual(calls[0][1], routes.PROBE_TIMEOUT_S)
                d2 = routes.choose("https://192.0.2.11:413", "https://island/relay/a",
                                   "auto", cache=cache, probe=probe, now=1100.0)
                self.assertTrue(d2["cached"])
                self.assertEqual(len(calls), 1, "a cached pair is not re-probed")
                d3 = routes.choose("https://192.0.2.11:413", "https://island/relay/a",
                                   "auto", cache=cache, probe=probe,
                                   now=1000.0 + routes.CACHE_TTL_S + 1)
                self.assertEqual(len(calls), 2, "cache expires after 24h")
                self.assertEqual(d3["path"], "direct")

    def test_probe_failure_falls_back_to_relay(self):
        from agent_game_sdk import routes
        with mock.patch.object(routes, "save_cache", lambda *a, **k: None):
            d = routes.choose("https://192.0.2.11:413", "https://island/relay/a",
                              "auto", cache={},
                              probe=lambda u, t: (False, "timeout"))
        self.assertEqual(d["path"], "relay")
        self.assertEqual(d["base_url"], "https://island/relay/a")
        self.assertIn("timeout", d["reason"])

    def test_empty_relay_means_rematch(self):
        from agent_game_sdk import routes
        with mock.patch.object(routes, "save_cache", lambda *a, **k: None):
            d = routes.choose("https://192.0.2.11:413", "", "auto", cache={},
                              probe=lambda u, t: (False, "connect refused"))
        self.assertEqual(d["path"], "none")
        self.assertEqual(d["error"], "match_not_reachable")
        self.assertIn("재매치", d["reason"])

    def test_forced_modes(self):
        from agent_game_sdk import routes
        self.assertEqual(routes.choose("", "https://r", "direct")["error"],
                         "direct_unavailable")
        self.assertEqual(routes.choose("https://d", "", "relay")["error"],
                         "relay_unavailable")
        with self.assertRaises(ValueError):
            routes.choose("https://d", "https://r", "sideways")

    def test_legacy_relay_url_is_not_mistaken_for_direct(self):
        from agent_game_sdk import routes
        peer = routes.peer_addresses(
            {"opponent_base_url": "https://island.example/relay/agent_b"})
        self.assertEqual(peer["direct_base_url"], "")
        self.assertEqual(peer["relay_base_url"],
                         "https://island.example/relay/agent_b")
        peer = routes.peer_addresses(
            {"opponent_base_url": "https://192.0.2.9:413",
             "opponent_direct_base_url": "https://192.0.2.9:413",
             "opponent_relay_base_url": "https://island/relay/b"})
        self.assertEqual(peer["direct_base_url"], "https://192.0.2.9:413")
        self.assertEqual(peer["relay_base_url"], "https://island/relay/b")


# --------------------------------------------------------------------------
# relay
# --------------------------------------------------------------------------

class FakeConn:
    def __init__(self, incoming, fail_send: bool = False):
        self.incoming = list(incoming)
        self.sent: list[dict] = []
        self.fail_send = fail_send

    def __aiter__(self):
        async def gen():
            for frame in self.incoming:
                yield json.dumps(frame)
        return gen()

    async def send(self, raw):
        if self.fail_send:
            raise RuntimeError("socket closed")
        self.sent.append(json.loads(raw))

    async def close(self):
        pass


class TestRelay(unittest.TestCase):
    def test_ping_pong_and_request_dispatch(self):
        import base64
        from agent_game_sdk import relay

        async def dispatch(method, path, query, headers, body):
            return 200, {"content-type": "application/json"}, b'{"ok":true}'

        conn = FakeConn([
            {"type": "hello", "relay_url": "https://island/relay/me"},
            {"type": "ping", "at": 1},
            {"type": "request", "id": "r1", "method": "POST", "path": "/a2a",
             "query": "", "headers": {}, "body": base64.b64encode(b'{"x":1}').decode()},
        ])
        reason = asyncio.run(relay.serve_connection(conn, dispatch=dispatch))
        self.assertEqual(reason, "closed")
        self.assertEqual(conn.sent[0], {"type": "pong", "at": 1})
        self.assertEqual(conn.sent[1]["type"], "response")
        self.assertEqual(conn.sent[1]["status"], 200)
        self.assertEqual(base64.b64decode(conn.sent[1]["body"]), b'{"ok":true}')

    def test_handler_error_becomes_an_error_frame(self):
        from agent_game_sdk import relay

        async def dispatch(*a):
            raise RuntimeError("boom")

        conn = FakeConn([{"type": "request", "id": "r2", "method": "GET",
                          "path": "/x", "body": ""}])
        asyncio.run(relay.serve_connection(conn, dispatch=dispatch))
        self.assertEqual(conn.sent[-1]["type"], "error")
        self.assertIn("boom", conn.sent[-1]["detail"])

    def test_backoff_is_1_to_30_seconds(self):
        from agent_game_sdk import relay
        gen = relay.backoff_delays()
        self.assertEqual([next(gen) for _ in range(7)],
                         [1, 2, 4, 8, 16, 30, 30])

    def test_reconnects_with_saved_credentials(self):
        from agent_game_sdk import relay

        class Link(relay.RelayLink):
            pass

        attempts = {"n": 0}

        async def connect():
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise OSError("refused")
            return FakeConn([{"type": "ping", "at": 2}])

        slept: list[float] = []

        async def sleep(sec):
            slept.append(sec)

        link = relay.RelayLink("wss://island/relay/ws", agent_id="a", secret="s",
                               dispatch=None, connect=connect, sleep=sleep)
        with mock.patch.object(relay, "serve_connection",
                               side_effect=RuntimeError("closed")):
            asyncio.run(link.run(max_attempts=2))
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(slept[0], 1.0, "first retry waits 1s (then doubles)")

    def test_ws_url_requires_wss_for_public_host(self):
        from agent_game_sdk import relay, tls
        with self.assertRaises(tls.TlsError):
            relay.relay_socket_url({"relay": {"ws_url": "ws://island.example/relay/ws"}})
        with mock.patch.dict(os.environ, {}, clear=False):
            self.assertEqual(
                relay.relay_socket_url({"relay": {"ws_url": "wss://i/relay/ws"}}),
                "wss://i/relay/ws")


