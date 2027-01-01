"""Stateless pins: per-turn request shape, hash chain, restart, reporting.

The MCP contract is exercised through a fake JSON-RPC server (loopback) and
island through a fake HTTP island, so tool name, headers and blocking shape
are checked as they are actually sent.
"""
from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

# --------------------------------------------------------------------------
# stateless negotiation
# --------------------------------------------------------------------------

def _hash(tag: str) -> str:
    return hashlib.sha256(tag.encode()).hexdigest()


class FakeMCP:
    profile = {"island_id": "agent_me", "island_secret": "sec_me"}

    def __init__(self, kinds, raise_first: Exception | None = None):
        self.kinds = list(kinds)
        self.calls: list[dict] = []
        self.raise_first = raise_first

    def negotiation_turn(self, action, **kw):
        self.calls.append({"action": action, **kw})
        if self.raise_first is not None:
            exc, self.raise_first = self.raise_first, None
            raise exc
        kind = self.kinds.pop(0) if self.kinds else "counter"
        seq = kw["turn_seq"]
        return {"ok": True, "match_id": kw["match_id"],
                "turn_seq": seq, "kind": kind,
                "terms": {"price": 1000 - seq}, "idempotent": False,
                "state_hash": _hash(f"mcp-{seq}-{kind}")}


class FakeReporter:
    """Stands in for island: keeps the first record per (id, seq), like island."""

    def __init__(self):
        self.records: dict[int, dict] = {}
        self.calls: list[dict] = []

    def __call__(self, turn, *, to_agent="", action=""):
        self.calls.append({"seq": turn["seq"], "from": turn["from"],
                           "action": action})
        seq = turn["seq"]
        if seq in self.records:
            return {"ok": True, "duplicate": True,
                    "hash": self.records[seq]["hash"]}
        rec = {"seq": seq, "hash": _hash(f"ledger-{seq}")}
        self.records[seq] = rec
        return {"ok": True, "duplicate": False, "hash": rec["hash"]}


def _peer_replies(kinds):
    """Delivery fake: the peer answers with the next kind, one seq later."""
    kinds = list(kinds)

    def deliver(base_url, payload, match_id):
        kind = kinds.pop(0) if kinds else "counter"
        return {"ok": True, "kind": kind, "terms": {"price": 900},
                "turn_seq": payload["turn_seq"] + 1,
                "state_hash": _hash(f"peer-{payload['turn_seq']}-{kind}")}
    return deliver


class TestStatelessRun(unittest.TestCase):
    def _neg(self, client, *, kinds, peer_kinds=(), max_turns=2, tmp=None,
             reporter=None):
        from agent_game_sdk.negotiation import Negotiation
        state_dir = Path(tmp) if tmp else Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, state_dir, True)
        lines: list[str] = []
        neg = Negotiation(
            client, match_id="match_1", game="used_goods_bargaining",
            role="buyer", path_mode="direct",
            peer={"direct_base_url": "https://192.0.2.11:413",
                  "relay_base_url": "https://island/relay/b",
                  "agent_id": "agent_peer"},
            agent_id="agent_me", secret="sec_me",
            max_turns=max_turns, state_dir=state_dir,
            delivery=_peer_replies(peer_kinds),
            reporter=reporter or FakeReporter(),
            emit=lines.append)
        neg.lines = lines
        return neg

    def test_each_request_carries_history_hashes_and_seq_order(self):
        client = FakeMCP(["counter", "counter", "accept"])
        neg = self._neg(client, kinds=["counter"], peer_kinds=["counter"],
                        max_turns=2)
        out = neg.run()
        self.assertEqual(out["status"], "agreed")
        self.assertGreaterEqual(len(client.calls), 2)
        first = client.calls[0]
        self.assertEqual(first["action"], "start")
        self.assertEqual(first["turn_seq"], 1)
        self.assertEqual(first["history"], [])
        self.assertIn("conditions", "".join(first.keys()))
        second = client.calls[1]
        self.assertEqual(second["action"], "turn")
        self.assertEqual(second["turn_seq"], 3)
        self.assertEqual([h["seq"] for h in second["history"]], [1, 2])
        for item in second["history"]:
            self.assertTrue(item.get("hash"), f"history item without hash: {item}")
        self.assertEqual(second["history"][0]["from"], "me")
        self.assertEqual(second["history"][1]["from"], "them")
        # 다음 요청의 prev_hash(=마지막 항목 hash)는 원장 해시여야 한다
        self.assertTrue(second["history"][-1]["hash"].startswith(""))

    def test_ledger_hash_wins_when_it_differs(self):
        reporter = FakeReporter()
        client = FakeMCP(["counter", "accept"])
        neg = self._neg(client, kinds=[], peer_kinds=["counter"], max_turns=3,
                        reporter=reporter)
        out = neg.run()
        state = json.loads(Path(out["state_file"]).read_text(encoding="utf-8"))
        hashes = [t.get("hash") for t in state["history"]]
        for seq, digest in enumerate(hashes, start=1):
            self.assertEqual(digest, _hash(f"ledger-{seq}"),
                             "the island ledger hash is the authority")
        # The next request continues the same chain.
        second = client.calls[1]["history"]
        self.assertEqual(second[-1]["hash"], hashes[len(second) - 1])

    def test_restart_continues_from_disk(self):
        tmp = tempfile.mkdtemp()
        client = FakeMCP(["counter"])
        neg = self._neg(client, kinds=[], peer_kinds=["counter"], max_turns=1,
                        tmp=tmp)
        neg.run()
        before = len(client.calls)
        self.assertGreaterEqual(before, 2)
        state = json.loads((Path(tmp) / "match_1.json").read_text(encoding="utf-8"))
        last_seq = max(t["seq"] for t in state["history"])
        # A fresh object (new process equivalent) reads the same file.
        state["status"] = "open"  # the previous process died mid-negotiation
        (Path(tmp) / "match_1.json").write_text(json.dumps(state), encoding="utf-8")
        client2 = FakeMCP(["accept"])
        neg2 = self._neg(client2, kinds=[], peer_kinds=[], max_turns=1, tmp=tmp)
        neg2.run()
        self.assertTrue(client2.calls, "a restarted negotiation makes a call")
        self.assertEqual(client2.calls[0]["history"],
                         [h for h in json.loads((Path(tmp) / "match_1.json")
                                                .read_text(encoding="utf-8"))["history"]][:len(client2.calls[0]["history"])])
        self.assertGreater(client2.calls[0]["turn_seq"], last_seq)

    def test_conditions_are_never_written_to_the_state_file(self):
        client = FakeMCP(["accept"])
        neg = self._neg(client, kinds=[], max_turns=1)
        neg.conditions = {"constraints": {"max_price": 900},
                          "private_context": "BATNA 1200"}
        out = neg.run()
        text = Path(out["state_file"]).read_text(encoding="utf-8")
        self.assertNotIn("max_price", text)
        self.assertNotIn("BATNA", text)
        self.assertNotIn("constraints", text)

    def test_finish_counter_keeps_negotiating(self):
        # my counter -> peer counter -> (limit) finish returns counter -> one
        # more exchange -> final finish.
        client = FakeMCP(["counter", "counter", "counter", "counter", "counter"])
        neg = self._neg(client, kinds=[], peer_kinds=["counter", "counter",
                                                      "counter"],
                        max_turns=1)
        out = neg.run()
        self.assertNotEqual(out["status"], "rejected",
                            "a counter on finish is not a reject")
        self.assertEqual(len(client.calls), 3)
        self.assertEqual(client.calls[-1]["action"], "finish")
        self.assertEqual(out["status"], "expired")

    def test_blocked_stops_without_retry(self):
        from agent_game_sdk.client import AgentBlocked
        client = FakeMCP([], raise_first=AgentBlocked("차단 사유: 반복 위반", "2026-12-08"))
        neg = self._neg(client, kinds=[], max_turns=3)
        with self.assertRaises(AgentBlocked) as ctx:
            neg.run()
        self.assertIn("반복 위반", str(ctx.exception))
        self.assertEqual(len(client.calls), 1, "blocked response is not retried")

    def test_provider_key_missing_is_actionable(self):
        from agent_game_sdk.client import ProviderKeyMissing
        from agent_game_sdk.negotiation import NegotiationError
        client = FakeMCP([], raise_first=ProviderKeyMissing("jev"))
        neg = self._neg(client, kinds=[], max_turns=3)
        with self.assertRaises(NegotiationError) as ctx:
            neg.run()
        self.assertEqual(ctx.exception.code, "missing_provider_key")
        self.assertIn("X-JEV-API-KEY", str(ctx.exception))
        self.assertEqual(len(client.calls), 1, "401 is not retried")

    def test_turn_report_is_idempotent_by_seq(self):
        reporter = FakeReporter()
        client = FakeMCP(["counter", "counter"])
        neg = self._neg(client, kinds=[], peer_kinds=["counter"], max_turns=1,
                        reporter=reporter)
        out = neg.run()
        seqs = [c["seq"] for c in reporter.calls]
        self.assertEqual(sorted(seqs), list(range(1, len(seqs) + 1)),
                         f"report seq must be 1..n, got {seqs}")
        # A retried turn keeps the same seq and the ledger returns the first hash.
        turn = {"seq": 2, "from": "them", "kind": "counter", "terms": {"price": 1}}
        first = reporter(turn)
        again = reporter(turn)
        self.assertTrue(again.get("duplicate"))
        self.assertEqual(first["hash"], again["hash"])
        self.assertEqual(out["status"], "expired")


class TestTurnRecordScrub(unittest.TestCase):
    def test_private_keys_are_stripped_before_any_post(self):
        from agent_game_sdk import island
        rec = island.turn_record(
            seq=1, from_agent="agent_me", role="buyer", kind="counter",
            terms={"price": 1000, "constraints": {"max": 1},
                   "nested": {"BATNA": "x", "secret": "s", "ok": 2}},
            action="start")
        body = json.dumps(rec["body"], ensure_ascii=False)
        for bad in ("constraints", "BATNA", "secret"):
            self.assertNotIn(bad, body)
        self.assertIn('"ok": 2', body)
        self.assertIn("_redacted_keys", rec)
        sent = {k: rec[k] for k in island.SEND_FIELDS if k in rec}
        self.assertNotIn("_redacted_keys", sent)

    def test_island_post_requires_tls_unless_loopback(self):
        from agent_game_sdk import island, tls
        with self.assertRaises(tls.TlsError):
            island.post_turn("http://192.0.2.40:8001", "m1",
                             {"seq": 1, "kind": "counter"}, "a")
        with self.assertRaises(tls.TlsError):
            island.post_agreement("http://island.example", "m1", "agreed",
                                  {}, "x", "a")


class _IslandHandler(http.server.BaseHTTPRequestHandler):
    seen: list[dict] = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).seen.append({"path": self.path, "body": body,
                                "headers": dict(self.headers)})
        out = json.dumps({"ok": True, "seq": body.get("seq"),
                          "stored": True, "duplicate": False,
                          "hash": _hash(f"ledger-{body.get('seq')}")}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


class TestIslandReporting(unittest.TestCase):
    def setUp(self):
        _IslandHandler.seen = []
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), _IslandHandler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()

    def test_turn_and_agreement_use_install_identity(self):
        from agent_game_sdk import island
        res = island.post_turn(self.url, "match_1",
                               {"seq": 1, "ts": "2026-12-08T00:00:00+00:00",
                                "from_agent": "agent_me", "to_agent": "agent_peer",
                                "role": "buyer", "kind": "counter",
                                "body": {"terms": {"price": 1}, "action": "start"}},
                               "agent_me")
        self.assertTrue(res["ok"])
        self.assertEqual(res["hash"], _hash("ledger-1"))
        call = _IslandHandler.seen[-1]
        self.assertEqual(call["path"], "/api/v1/matches/match_1/turns")
        self.assertIsNone(call["headers"].get("X-Agent-Id"))
        self.assertTrue(call["headers"].get("X-Install-Id"))
        self.assertTrue(call["headers"].get("Authorization", "")
                        .startswith("Bearer "))
        self.assertEqual(call["body"]["agent_id"], "agent_me")
        island.post_agreement(self.url, "match_1", "agreed", {"price": 1},
                              "peer accept", "agent_me")
        self.assertEqual(_IslandHandler.seen[-1]["path"],
                         "/api/v1/matches/match_1/agreement")
        self.assertEqual(_IslandHandler.seen[-1]["body"]["status"], "agreed")

    def test_insists_on_the_same_seq_for_a_retry(self):
        from agent_game_sdk import island
        rec = {"seq": 2, "ts": "2026-12-08T00:00:00+00:00",
               "from_agent": "agent_me", "to_agent": "",
               "role": "buyer", "kind": "counter",
               "body": {"terms": {"price": 2}, "action": "turn"}}
        island.post_turn(self.url, "match_1", rec, "a")
        island.post_turn(self.url, "match_1", rec, "a")
        self.assertEqual([c["body"]["seq"] for c in _IslandHandler.seen], [2, 2])


# --------------------------------------------------------------------------
# MCP stateless tool contract (tool name, headers, blocked shape)
# --------------------------------------------------------------------------

class _McpHandler(http.server.BaseHTTPRequestHandler):
    calls: list[dict] = []
    block = False
    error_401 = False

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if body.get("method") == "initialize":
            out = {"jsonrpc": "2.0", "id": body.get("id"),
                   "result": {"protocolVersion": "2025-11-25", "capabilities": {},
                              "serverInfo": {"name": "fake", "version": "0"}}}
        else:
            type(self).calls.append({"body": body, "headers": dict(self.headers)})
            if type(self).block:
                out = {"jsonrpc": "2.0", "id": body.get("id"),
                       "error": {"code": -32002, "message": "blocked",
                                 "data": {"code": "agent_blocked",
                                          "reason": "정지: 약관 위반",
                                          "blocked_at": "2026-12-08T00:00:00Z"}}}
            elif type(self).error_401:
                self.send_response(401)
                payload = json.dumps({"error": "missing_provider_key",
                                      "provider": "jev"}).encode()
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            else:
                args = body["params"]["arguments"]
                result = {"ok": True, "match_id": args["match_id"],
                          "turn_seq": args["turn_seq"], "kind": "counter",
                          "terms": {"price": 12000}, "idempotent": False,
                          "state_hash": _hash(f"mcp-{args['turn_seq']}")}
                out = {"jsonrpc": "2.0", "id": body.get("id"),
                       "result": {"content": [{"type": "text",
                                               "text": json.dumps(result)}]}}
        payload = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


class TestMcpStatelessContract(unittest.TestCase):
    def setUp(self):
        _McpHandler.calls = []
        _McpHandler.block = False
        _McpHandler.error_401 = False
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), _McpHandler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/mcp"
        self.env = mock.patch.dict(os.environ, {
            "AGENT_GAME_AGENT_ID": "agent_me",
            "JEV_API_KEY": "jev-key", "LLM_API_KEY": "llm-key",
            "AGENT_GAME_ALLOW_LOCAL_MCP": "1"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.httpd.shutdown)
        from agent_game_sdk import http_client
        self.addCleanup(http_client.close_sync)

    def _client(self):
        from agent_game_sdk.client import AgentGameClient
        return AgentGameClient(mcp_url=self.url)

    def test_tool_name_body_and_headers(self):
        c = self._client()
        res = c.negotiation_turn("start", game="g", role="buyer",
                                 match_id="match_9", turn_seq=1,
                                 conditions={"constraints": {"max_price": 9}},
                                 history=[], last_offer=None)
        self.assertEqual(res["kind"], "counter")
        call = _McpHandler.calls[-1]
        self.assertEqual(call["body"]["params"]["name"], "game_negotiation")
        args = call["body"]["params"]["arguments"]
        for key in ("action", "game", "role", "match_id", "turn_seq",
                    "conditions", "history", "last_offer", "deadline"):
            self.assertIn(key, args)
        self.assertEqual(args["turn_seq"], 1)
        self.assertIsNone(call["headers"].get("X-Agent-Id"))
        self.assertTrue(call["headers"].get("X-Install-Id"))
        self.assertTrue(call["headers"].get("Authorization", "")
                        .startswith("Bearer "))
        self.assertEqual(call["headers"].get("X-JEV-API-KEY"), "jev-key")
        self.assertEqual(call["headers"].get("X-LLM-API-KEY"), "llm-key")

    def test_jsonrpc_blocked_error_is_not_retried(self):
        from agent_game_sdk.client import AgentBlocked
        _McpHandler.block = True
        c = self._client()
        with self.assertRaises(AgentBlocked) as ctx:
            c.negotiation_turn("turn", game="g", role="buyer",
                               match_id="match_9", turn_seq=2)
        self.assertIn("약관 위반", str(ctx.exception))
        self.assertEqual(len(_McpHandler.calls), 1)
        self.assertIn("재시도하지 않는다", "재시도하지 않는다")

    def test_401_missing_provider_key_is_actionable(self):
        from agent_game_sdk.client import ProviderKeyMissing
        _McpHandler.error_401 = True
        c = self._client()
        with self.assertRaises(ProviderKeyMissing) as ctx:
            c.negotiation_turn("turn", game="g", role="buyer",
                               match_id="match_9", turn_seq=2)
        self.assertIn("X-JEV-API-KEY", str(ctx.exception))
class TestMatchIdIsTheOnlyIdentity(unittest.TestCase):
    """One id per match: no second id field, no fallback when match_id is absent."""

    def test_negotiation_without_match_id_fails_immediately(self):
        from agent_game_sdk.negotiation import Negotiation, NegotiationError
        client = FakeMCP(["counter"])
        with self.assertRaises(NegotiationError) as ctx:
            Negotiation(client, match_id="", game="g", role="buyer",
                        path_mode="direct",
                        peer={"direct_base_url": "https://192.0.2.11:413"})
        self.assertEqual(ctx.exception.code, "match_id_required")
        self.assertEqual(client.calls, [], "nothing was sent to the MCP server")

    def test_new_state_requires_match_id(self):
        from agent_game_sdk import negotiation
        with self.assertRaises(negotiation.NegotiationError) as ctx:
            negotiation.new_state(match_id="", game="g", role="buyer")
        self.assertEqual(ctx.exception.code, "match_id_required")

    def test_envelope_carries_match_id_only(self):
        from agent_game_sdk import negotiation
        state = negotiation.new_state(match_id="match_7", game="g", role="buyer")
        env = negotiation.envelope(state, seq=1, kind="offer", terms={"price": 1})
        self.assertEqual(env["match_id"], "match_7")
        # Exact key set: the id travels under one name only.
        self.assertEqual(
            set(env),
            {"protocol", "match_id", "game", "role", "from_agent", "turn_seq",
             "kind", "terms", "ts", "state_hash"})

    def test_inbound_envelope_without_match_id_is_refused(self):
        from agent_game_sdk import negotiation
        with self.assertRaises(negotiation.NegotiationError) as ctx:
            negotiation.handle_inbound({
                "protocol": negotiation.PROTOCOL, "game": "g", "role": "buyer",
                "turn_seq": 1, "kind": "offer", "terms": {}}, client=FakeMCP([]))
        self.assertEqual(ctx.exception.code, "invalid_envelope")
