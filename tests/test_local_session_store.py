"""Local session store -> runner counter (no MCP relay inbound).

Seller flow under test: island GAME_START + buyer first OFFER land on
the node /a2a and are recorded locally; the bgneg runner's existing
poll (client.decide) must then generate the seller counter via MCP
game_negotiation -- even with no island ledger record at all -- and
must not recompute it after delivery while the ledger lags.
"""
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_game_sdk import runner, runs, session_store
from agent_game_sdk.client import AgentGameClient

GAME_START = {"event_type": "GAME_START", "game_id": "g",
              "session_id": "s1", "event_id": "e1", "sequence": 1,
              "sender_id": "buyer-1", "sender_role": "buyer",
              "recipient_id": "seller-1", "terms": None,
              "match_id": "m1"}
OFFER = {"event_type": "OFFER", "kind": "offer", "session_id": "s1",
         "match_id": "m1", "turn_seq": 1, "from_agent": "buyer-1",
         "role": "buyer", "terms": {"price": 100}}


def _seller_client(monkeypatch, tmp_path, ledger_status=404):
    monkeypatch.setattr(runs, "runs_dir", lambda: tmp_path)
    client = object.__new__(AgentGameClient)
    client.profile = {"island_id": "seller-1", "island_secret": "sek",
                      "island_url": "https://island.example",
                      "game": "g", "role": "seller"}
    client.agent_dir = None
    calls = []

    def _call(tool, args, **kw):
        calls.append((tool, args))
        assert tool == "game_negotiation", tool  # MCP = proposal only
        return {"ok": True, "kind": "counter",
                "terms": {"price": 120}, "turn_seq": args["turn_seq"]}

    client._call = _call
    client._island_request = lambda method, path, **kw: {
        "ok": False, "http_status": ledger_status,
        "error": "no ledger yet"}
    client._island_base = lambda: "https://island.example"
    return client, calls


def _record_start_and_offer():
    session_store.record_inbound(
        GAME_START, local_agent_id="seller-1", local_role="seller")
    return session_store.record_inbound(
        OFFER, local_agent_id="seller-1", local_role="seller")


def test_seller_waits_before_first_offer_then_counters(monkeypatch,
                                                       tmp_path):
    client, calls = _seller_client(monkeypatch, tmp_path)
    session_store.record_inbound(
        GAME_START, local_agent_id="seller-1", local_role="seller")
    d = client.decide("s1", match_id="m1")
    assert d["status"] == "waiting_for_opponent" and calls == []

    _record_start_and_offer()
    d = client.decide("s1", match_id="m1")
    assert d["status"] == "pending_send"
    assert d["action"] == "COUNTER_OFFER"
    assert d["wire"]["terms"] == {"price": 120}
    assert d["wire"]["turn_seq"] == 2
    tool, args = calls[0]
    assert args["action"] == "turn" and args["role"] == "seller"
    # Contract shape: from=me/them relative to seller, not role/from_agent
    # (producer shape was rejected invalid_history live).
    assert args["history"] == [{"seq": 1, "from": "them", "kind": "offer",
                                "terms": {"price": 100},
                                "ts": args["history"][0]["ts"]}]
    assert args["last_offer"] == {"price": 100}


def test_delivered_counter_not_recomputed_while_ledger_lags(
        monkeypatch, tmp_path):
    client, calls = _seller_client(monkeypatch, tmp_path)
    _record_start_and_offer()
    d = client.decide("s1", match_id="m1")
    rec = client.record("s1", delivered=True,
                        remote_response='{"ok": true, "event": null}')
    assert rec["ok"] is True
    # Ledger still 404: local outbound record makes decide wait
    # instead of generating a second counter for the same offer.
    d2 = client.decide("s1", match_id="m1")
    assert d2["status"] == "waiting_for_opponent"
    assert len(calls) == 1
    assert [h["kind"] for h in session_store.history("s1")] == \
        ["offer", "counter_offer"]


def test_runner_poll_sends_seller_counter(monkeypatch, tmp_path):
    """bgneg runner loop: first local offer -> counter wire sent."""
    client, calls = _seller_client(monkeypatch, tmp_path)
    _record_start_and_offer()
    sent = []

    class FakeRoute:
        current_path = "relay"
        relay_base_url = "https://island.example/relay/buyer-1"
        direct_base_url = ""
        direct_candidates = []

        def send(self, wire, session_id, send_fn):
            sent.append(wire)
            return {"ok": True, "event": None}

    monkeypatch.setattr(runner, "make_route",
                        lambda *a, **kw: FakeRoute())
    # Partial SDK copy: transport's http_client sibling is absent;
    # the fake route never calls the real sender.
    fake_transport = types.ModuleType("agent_game_sdk.transport")
    fake_transport.sync_send_payload = lambda *a, **kw: {"ok": True}
    monkeypatch.setitem(sys.modules, "agent_game_sdk.transport",
                        fake_transport)
    out = runner.run_session(client, "s1", wait_seconds=5,
                             poll_seconds=0.01, max_rounds=1,
                             emit=lambda m: None, match_id="m1")
    assert out["status"] == "cap_reached"
    assert len(sent) == 1 and sent[0]["event_type"] == "COUNTER_OFFER"
    assert len(calls) == 1 and calls[0][0] == "game_negotiation"


def test_offer_without_game_start_still_records(monkeypatch, tmp_path):
    """Node restarted / GAME_START missed: offer must not strand."""
    client, calls = _seller_client(monkeypatch, tmp_path)
    ack = session_store.record_inbound(
        OFFER, local_agent_id="seller-1", local_role="seller")
    assert ack["ok"] is True
    d = client.decide("s1")  # match_id recovered from local store
    assert d["status"] == "pending_send"
    assert d["wire"]["match_id"] == "m1"


def test_duplicate_offer_and_terminal_recorded_once(monkeypatch,
                                                    tmp_path):
    monkeypatch.setattr(runs, "runs_dir", lambda: tmp_path)
    _record_start_and_offer()
    dup = session_store.record_inbound(
        OFFER, local_agent_id="seller-1", local_role="seller")
    assert dup["duplicate"] is True
    assert len(session_store.history("s1")) == 1
    ack = session_store.record_inbound(
        {"event_type": "ACCEPT", "session_id": "s1", "match_id": "m1",
         "turn_seq": 2, "from_agent": "buyer-1", "role": "buyer",
         "terms": {"price": 100}},
        local_agent_id="seller-1", local_role="seller")
    assert ack["state"]["status"] == "AGREED"


def test_merge_history_ledger_wins_local_tail_appended():
    ledger = [{"seq": 1, "role": "buyer", "kind": "offer",
               "terms": {"price": 100}, "from_agent": "buyer-1"}]
    local = ledger + [{"seq": 2, "role": "seller",
                       "kind": "counter_offer",
                       "terms": {"price": 120},
                       "from_agent": "seller-1"}]
    merged = session_store.merge_history(ledger, local)
    assert [h["seq"] for h in merged] == [1, 2]


def test_buyer_second_turn_history_normalized(monkeypatch, tmp_path):
    """Multi-turn: buyer history [own offer, seller counter_offer] must
    reach MCP as [me/offer, them/counter]; seller wire kind counter
    must leave as COUNTER_OFFER event the peer node accepts."""
    monkeypatch.setattr(runs, "runs_dir", lambda: tmp_path)
    session_store.record_outbound("s1", {
        "event_type": "OFFER", "kind": "offer", "session_id": "s1",
        "match_id": "m1", "turn_seq": 1, "from_agent": "buyer-1",
        "role": "buyer", "terms": {"price": 100}},
        local_agent_id="buyer-1", local_role="buyer")
    ack = session_store.record_inbound(
        {"event_type": "COUNTER", "kind": "counter", "session_id": "s1",
         "match_id": "m1", "turn_seq": 2, "from_agent": "seller-1",
         "role": "seller", "terms": {"price": 120}},
        local_agent_id="buyer-1", local_role="buyer")
    assert ack["ok"] is True  # bare COUNTER alias accepted
    client = object.__new__(AgentGameClient)
    client.profile = {"island_id": "buyer-1", "island_secret": "sek",
                      "island_url": "https://island.example",
                      "game": "g", "role": "buyer"}
    client.agent_dir = None
    calls = []
    client._call = lambda tool, args, **kw: (
        calls.append((tool, args)) or
        {"ok": True, "kind": "counter", "terms": {"price": 110},
         "turn_seq": args["turn_seq"]})
    client._island_request = lambda method, path, **kw: {
        "ok": False, "http_status": 404, "error": "no ledger yet"}
    d = client.decide("s1", match_id="m1")
    assert d["status"] == "pending_send"
    assert d["wire"]["event_type"] == "COUNTER_OFFER"
    assert d["wire"]["turn_seq"] == 3
    hist = calls[0][1]["history"]
    assert [(h["seq"], h["from"], h["kind"]) for h in hist] == [
        (1, "me", "offer"), (2, "them", "counter")]


def test_seller_empty_history_never_decides(monkeypatch, tmp_path):
    """Seller decide before first offer (empty history,
    first_offer_received=false) must wait, not call game_negotiation;
    unknown role likewise (only known buyer opens)."""
    client, calls = _seller_client(monkeypatch, tmp_path)
    session_store.record_inbound(
        GAME_START, local_agent_id="seller-1", local_role="seller")
    d = client.decide("s1", match_id="m1")
    assert d["status"] == "waiting_for_opponent"
    assert d["phase"] == "session_opened"
    assert d["first_offer_received"] is False
    assert calls == []
    client.profile.pop("role", None)
    # local store knows seller; still waits
    d = client.decide("s1", match_id="m1")
    assert d["status"] == "waiting_for_opponent" and calls == []
