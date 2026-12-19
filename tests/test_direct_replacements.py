"""Deleted MCP tools replaced by direct island / local SDK calls.

Only game_schema, game_context_terms and game_negotiation may go
through MCP _call; deal/abort/state/events/decide/record are island
ledger + stateless proposal generation.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from agent_game_sdk.client import AgentGameClient


def _client(monkeypatch, tmp_path):
    client = object.__new__(AgentGameClient)
    client.profile = {"island_id": "agent-buyer", "island_secret": "sek",
                      "island_url": "https://island.example",
                      "game": "g", "role": "buyer"}
    client.agent_dir = None
    calls = []

    def _call(tool, args, **kw):
        calls.append(tool)
        assert tool in ("game_schema", "game_context_terms",
                        "game_negotiation"), tool
        if tool == "game_context_terms":
            return {"ok": True, "walk_away": {"max_price": {"min": 1, "max": 2}},
                    "preference_weights": {"price": 1.0}}
        if tool == "game_negotiation":
            assert args["conditions"]["economic_terms"]["walk_away"]
            return {"ok": True, "kind": "offer", "terms": {"price": 90},
                    "turn_seq": args["turn_seq"]}
        return {"ok": True}

    client._call = _call
    ledger_turns = []

    def island(method, path, body=None, timeout=30.0,
               error_state="session_open_failed"):
        if path.endswith("/deal") and method == "GET":
            return {"ok": True, "deal": {"final": None},
                    "match_status": "proposed"}
        if path.endswith("/abort"):
            return {"ok": True, "status": "aborted"}
        if path.endswith("/ledger"):
            return {"ok": True, "receipt": {"status": "OPEN",
                    "timeline": list(ledger_turns)},
                    "match": {"match_id": "m1", "game_id": "g"}}
        if path == "/api/v1/matches/m1":
            return {"ok": True, "match": {"match_id": "m1",
                    "session_id": "s1"}, "lifecycle": {"state": "opening"}}
        return {"ok": False, "http_status": 404, "error": "no route"}

    client._island_request = island
    client._island_base = lambda: "https://island.example"
    import agent_game_sdk.runs as runs
    monkeypatch.setattr(runs, "runs_dir", lambda: tmp_path)
    runs.save_match("s1", {"match_id": "m1"})
    return client, calls, ledger_turns


def test_context_terms_cached_and_rides_conditions(monkeypatch, tmp_path):
    client, calls, _ = _client(monkeypatch, tmp_path)
    out = client.context_terms({"max_price": 100}, game_id="g", role="buyer")
    assert out["ok"] is True
    client.context_terms({"max_price": 100}, game_id="g", role="buyer")
    assert calls.count("game_context_terms") == 1  # cached, once
    assert client._conditions()["economic_terms"]["walk_away"]


def test_decide_record_state_events_deal_abort_direct(monkeypatch, tmp_path):
    client, calls, turns = _client(monkeypatch, tmp_path)
    client.context_terms({"max_price": 100}, game_id="g", role="buyer")
    d = client.decide("s1")
    assert d["status"] == "pending_send" and d["action"] == "OFFER"
    assert d["wire"]["terms"] == {"price": 90}
    # Staged wire re-offered, not recomputed, after failed delivery.
    assert client.record("s1", delivered=False, error="boom")["rolled_back"]
    assert client.decide("s1")["wire"] == d["wire"]
    assert calls.count("game_negotiation") == 1
    rec = client.record("s1", delivered=True, remote_response="{}")
    assert rec["ok"] is True
    turns.append({"seq": 1, "actor_role": "buyer", "action": "OFFER",
                  "terms": {"terms": {"price": 90}},
                  "from_agent": "agent-buyer"})
    assert client.state("s1")["state"]["status"] == "OPEN"
    ev = client.events("s1")
    assert ev["events"][0]["event_type"] == "OFFER"
    assert client.deal_status("m1")["deal"]["match_status"] == "proposed"
    assert client.match_session("m1")["session_id"] == "s1"
    assert client.abort(session_id="s1", match_id="m1")["match_closed"]
    assert set(calls) <= {"game_context_terms", "game_negotiation"}


def test_context_terms_fallback_proceeds(monkeypatch, tmp_path):
    client, calls, _ = _client(monkeypatch, tmp_path)
    client._call = lambda tool, args, **kw: {
        "ok": True, "fallback": True, "mode": "fallback_guidance",
        "guidance": {"steps": ["self-convert"]},
        "economic_terms_baseline": {
            "walk_away": {"max_price": {"min": 90, "max": 110}},
            "preference_weights": {"price": 1.0}}}
    out = client.context_terms({"max_price": 100}, game_id="g", role="buyer")
    assert out["ok"] is True and out["fallback"] is True
    # SDK proceeds: baseline rides conditions, guidance kept for agent.
    assert client._conditions()["economic_terms"]["walk_away"]
    assert client._context_terms_guidance["steps"]
