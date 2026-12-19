"""E2E (unit) direct island queue/match, both queue orders.

A fake island implements the real endpoint semantics the SDK now
calls itself (login / queue join / ticket poll / match verify /
open-session / lifecycle). No MCP anywhere: client._call fails the
test. Buyer-first and seller-first must both end matched with the
buyer as opener, the buyer opening the session directly on island
and the seller seeing session_opened via lifecycle -- the preserved
matched -> open-session flow and phase model.
"""
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest

from agent_game_sdk.client import AgentGameClient

GAME = "meetup_coordination"


class FakeIsland:
    def __init__(self):
        self.agents = {  # agent_id -> (secret, role, base_url)
            "agent-buyer": ("sek-b", "buyer", "http://192.168.0.10:4313"),
            "agent-seller": ("sek-s", "seller", "http://192.168.0.11:4313"),
        }
        self.tickets = {}
        self.matches = {}
        self.seq = 0
        self.calls = []

    def handle(self, caller, method, path, body=None):
        self.calls.append((caller, method, path))
        parts = urlsplit(path)
        seg = [s for s in parts.path.split("/") if s]
        body = body or {}
        if seg == ["api", "v1", "agents", "login"]:
            rec = self.agents.get(body.get("agent_id"))
            if rec is None:
                return {"ok": False, "http_status": 404,
                        "error": "unknown agent"}
            if rec[0] != body.get("secret"):
                return {"ok": False, "http_status": 401,
                        "error": "invalid secret"}
            return {"ok": True, "agent_id": body["agent_id"]}
        if seg == ["api", "v1", "queue", "join"]:
            for t in self.tickets.values():
                if (t["agent_id"] == caller and t["status"] == "pending"
                        and t["game_id"] == body["game_id"]
                        and t["role"] == body["role"]):
                    return {"ok": True, "ticket": dict(t), "match": None}
            self.seq += 1
            ticket = {"ticket_id": f"t{self.seq}", "agent_id": caller,
                      "game_id": body["game_id"], "role": body["role"],
                      "status": "pending", "match_id": None}
            self.tickets[ticket["ticket_id"]] = ticket
            self._pair(ticket)
            return {"ok": True, "ticket": dict(ticket),
                    "match": self.matches.get(ticket["match_id"])}
        if seg[:3] == ["api", "v1", "queue"] and len(seg) == 4:
            t = self.tickets.get(seg[3])
            if t is None:
                return {"ok": False, "http_status": 404,
                        "error": f"unknown ticket: {seg[3]}"}
            return {"ok": True, "ticket": dict(t),
                    "match": self.matches.get(t["match_id"])}
        if seg[:3] == ["api", "v1", "matches"] and len(seg) >= 4:
            m = self.matches.get(seg[3])
            if m is None:
                return {"ok": False, "http_status": 404,
                        "error": "unknown match"}
            if len(seg) == 5 and seg[4] == "verify":
                qs = parse_qs(parts.query)
                assert qs.get("evidence") == ["pre_start"]
                other = (m["opponent_id"] if caller == m["requester_id"]
                         else m["requester_id"])
                orole = (m["opponent_role"] if caller == m["requester_id"]
                         else m["requester_role"])
                return {"ok": True, "match": dict(m), "counterpart": {
                    "agent_id": other, "role": orole,
                    "base_url": self.agents[other][2],
                    "direct_base_url": self.agents[other][2],
                    "relay_base_url":
                        f"https://island.example/relay/{other}"}}
            if len(seg) == 5 and seg[4] == "open-session":
                if caller != m["expected_opener_agent_id"]:
                    return {"ok": False, "http_status": 403,
                            "state": "session_open_failed",
                            "error": "not_opener"}
                m["session_id"] = "sess-1"
                m["lifecycle_state"] = "opening"
                return {"ok": True, "state": "session_opened",
                        "session_id": "sess-1", "match_id": m["match_id"]}
            if len(seg) == 4:  # lifecycle poll
                state = ("session_opened" if m.get("session_id")
                         else "proposed")
                return {"ok": True, "match": dict(m), "state": state,
                        "phase": state,
                        "session_id": m.get("session_id"),
                        "lifecycle": {"state": state, "phase": state,
                                      "session_id": m.get("session_id")}}
        return {"ok": False, "http_status": 404, "error": f"no route {path}"}

    def _pair(self, ticket):
        for other in self.tickets.values():
            if (other is ticket or other["status"] != "pending"
                    or other["agent_id"] == ticket["agent_id"]
                    or other["game_id"] != ticket["game_id"]
                    or other["role"] == ticket["role"]):
                continue
            self.seq += 1
            mid = f"match-{self.seq}"
            buyer = ticket if ticket["role"] == "buyer" else other
            self.matches[mid] = {
                "match_id": mid, "status": "proposed",
                "requester_id": other["agent_id"],
                "requester_role": other["role"],
                "opponent_id": ticket["agent_id"],
                "opponent_role": ticket["role"],
                "expected_opener_agent_id": buyer["agent_id"],
                "expected_opener_role": "buyer",
                "session_id": "", "lifecycle_state": "proposed"}
            for t in (ticket, other):
                t["status"] = "matched"
                t["match_id"] = mid
            return


def _client(island, agent_id, role):
    client = object.__new__(AgentGameClient)
    secret = island.agents[agent_id][0]
    client.profile = {"island_id": agent_id, "island_secret": secret,
                      "island_url": "https://island.example",
                      "game": GAME, "role": role}
    def _call(tool, args, **kw):
        if tool == "game_context_terms":
            return {"ok": True, "walk_away": {}, "preference_weights": {}}
        pytest.fail(f"MCP must not queue/match (called {tool})")
    client._call = _call
    client._island_base = lambda: "https://island.example"
    client._island_request = (
        lambda method, path, body=None, timeout=30.0,
        error_state="session_open_failed":
        island.handle(agent_id, method, path, body))
    return client


def _run_order(first_role):
    island = FakeIsland()
    buyer = _client(island, "agent-buyer", "buyer")
    seller = _client(island, "agent-seller", "seller")
    first, second = ((buyer, seller) if first_role == "buyer"
                     else (seller, buyer))
    waiting = first.match(wait_seconds=0, poll_seconds=0.05,
                          private_context="never sent to island",
                          user_context="{malformed")
    assert waiting["ok"] is True and waiting["status"] == "waiting"
    assert waiting["phase"] == "waiting" and waiting["ticket_id"]
    assert "user_context_warning" in waiting  # dropped, not fatal

    matched_second = second.match(wait_seconds=0, poll_seconds=0.05)
    assert matched_second["status"] == "matched"
    assert matched_second["phase"] == "matched"  # not negotiating
    assert "session_id" not in matched_second

    # First side resumes its SAME ticket and now sees the match.
    matched_first = first.match(wait_seconds=0, poll_seconds=0.05,
                                ticket_id=waiting["ticket_id"])
    assert matched_first["status"] == "matched"
    assert matched_first["match_id"] == matched_second["match_id"]

    b = matched_first if first_role == "buyer" else matched_second
    s = matched_second if first_role == "buyer" else matched_first
    assert b["is_opener"] is True and b["opener_role"] == "buyer"
    assert s["is_opener"] is False
    assert b["match"]["opponent_agent_id"] == "agent-seller"
    assert s["match"]["opponent_agent_id"] == "agent-buyer"
    assert b["match"]["opponent_role"] == "seller"
    assert b["match"]["opponent_relay_base_url"] == \
        "https://island.example/relay/agent-seller"
    assert b["match"]["opponent_base_url"] == \
        b["match"]["opponent_relay_base_url"]  # relay-first
    assert b["match"]["opponent_direct_base_url"] == \
        "http://192.168.0.11:4313"

    # Seller lifecycle before open: proposed, no session.
    life = seller.match_lifecycle(b["match_id"])
    assert life["state"] == "proposed" and not life["session_id"]
    # Buyer opens directly on island; seller then sees session_opened.
    opened = buyer.open_session(b["match_id"], role="buyer", game_id=GAME)
    assert opened["ok"] is True and opened["session_id"] == "sess-1"
    life = seller.match_lifecycle(b["match_id"])
    assert life["state"] == "session_opened"
    assert life["session_id"] == "sess-1"
    return island


def test_buyer_queues_first():
    _run_order("buyer")


def test_seller_queues_first():
    _run_order("seller")


def test_dead_ticket_rejoins_in_same_call():
    island = FakeIsland()
    buyer = _client(island, "agent-buyer", "buyer")
    out = buyer.match(wait_seconds=0, poll_seconds=0.05,
                      ticket_id="t-gone")
    assert out["status"] == "waiting"
    assert out["ticket_id"] != "t-gone"
    assert out["previous_ticket_id"] == "t-gone"
    assert out["rejoined"] is True


def test_no_identity_needs_registration_without_island_call(monkeypatch):
    island = FakeIsland()
    client = _client(island, "agent-buyer", "buyer")
    client.profile = {"game": GAME, "role": "buyer"}
    monkeypatch.delenv("AGENT_GAME_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_GAME_AGENT_ID", raising=False)
    out = client.match(wait_seconds=0)
    assert out["ok"] is False and out["status"] == "needs_registration"
    assert island.calls == []
