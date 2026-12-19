"""Privacy pins: private conditions never land in a file, log or report.

The sentinel makes it falsifiable: put a unique string in `conditions`, run a
whole negotiation, then look everywhere the SDK could have written.
"""
from __future__ import annotations

import io
import json
import logging
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SENTINEL = "SENTINEL-CONDITION-42"
SENTINEL_PRIVATE = "SENTINEL-BATNA-77"


class _FakeClient:
    profile = {"island_id": "agent_me", "island_secret": "sec_me"}

    def __init__(self):
        self.calls = []

    def negotiation_turn(self, action, **kw):
        self.calls.append({"action": action, **kw})
        seq = kw["turn_seq"]
        return {"ok": True, "match_id": kw["match_id"],
                "turn_seq": seq, "kind": "counter" if seq < 3 else "accept",
                "terms": {"price": 1000 + seq}, "idempotent": False,
                "state_hash": f"{seq:064x}"}


class _Reporter:
    def __init__(self):
        self.records = []

    def __call__(self, turn, *, to_agent="", action=""):
        self.records.append(json.loads(json.dumps(turn)))
        return {"ok": True, "hash": f"{turn['seq']:064x}"}


def _deliver(base_url, payload, match_id):
    return {"ok": True, "kind": "counter", "terms": {"price": 900},
            "turn_seq": payload["turn_seq"] + 1, "state_hash": "f" * 64}


class TestConditionsStayPrivate(unittest.TestCase):
    def test_sentinel_never_reaches_disk_log_or_report(self):
        from agent_game_sdk.negotiation import Negotiation

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        client = _FakeClient()
        reporter = _Reporter()
        lines: list[str] = []
        log_stream = io.StringIO()
        handler = logging.StreamHandler(log_stream)
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)

        neg = Negotiation(
            client, match_id="match_privacy", game="used_goods_bargaining",
            role="buyer", path_mode="direct",
            peer={"direct_base_url": "https://192.0.2.11:413"},
            agent_id="agent_me", secret="sec_me", max_turns=2,
            conditions={"constraints": {"max_price": 900, "note": SENTINEL},
                        "private_context": f"BATNA={SENTINEL_PRIVATE}",
                        "initial_state": {"price": 1200}},
            state_dir=tmp, delivery=_deliver, reporter=reporter,
            emit=lines.append)
        out = neg.run()
        self.assertTrue(client.calls, "the negotiation ran")

        # 1. The conditions DID reach the MCP request (they are needed to think).
        self.assertEqual(client.calls[0]["conditions"]["constraints"]["note"], SENTINEL)
        self.assertIn(SENTINEL_PRIVATE, client.calls[0]["conditions"]["private_context"])

        # 2. Nowhere else.
        state_text = Path(out["state_file"]).read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL, state_text)
        self.assertNotIn(SENTINEL_PRIVATE, state_text)
        self.assertNotIn("constraints", state_text)
        for line in lines:
            self.assertNotIn(SENTINEL, line)
            self.assertNotIn(SENTINEL_PRIVATE, line)
        self.assertNotIn(SENTINEL, log_stream.getvalue())
        self.assertNotIn(SENTINEL_PRIVATE, log_stream.getvalue())
        report_text = json.dumps(reporter.records, ensure_ascii=False)
        self.assertNotIn(SENTINEL, report_text)
        self.assertNotIn(SENTINEL_PRIVATE, report_text)
        # 3. No other file under the state dir carries it either.
        for path in tmp.rglob("*"):
            if path.is_file():
                self.assertNotIn(SENTINEL, path.read_text(encoding="utf-8", errors="ignore"),
                                 f"{path} leaked a private condition")

    def test_save_state_strips_private_keys_defensively(self):
        from agent_game_sdk import negotiation
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        state = negotiation.new_state(match_id="m", game="g", role="buyer")
        state["conditions"] = {"constraints": {"note": SENTINEL}}
        state["private_context"] = SENTINEL_PRIVATE
        negotiation.save_state(state, tmp)
        text = (tmp / "m.json").read_text(encoding="utf-8")
        self.assertNotIn(SENTINEL, text)
        self.assertNotIn(SENTINEL_PRIVATE, text)

    def test_island_record_only_carries_public_terms(self):
        from agent_game_sdk import island
        rec = island.turn_record(
            seq=3, from_agent="agent_me", role="buyer", kind="counter",
            terms={"price": 950, "private_context": SENTINEL,
                   "constraints": {"note": SENTINEL},
                   "goals": [SENTINEL_PRIVATE], "note": "공개 조건"},
            action="turn")
        text = json.dumps(rec, ensure_ascii=False)
        self.assertNotIn(SENTINEL, text)
        self.assertNotIn(SENTINEL_PRIVATE, text)
        # A public key is kept; only the private ones are removed.
        self.assertEqual(rec["body"]["terms"], {"note": "공개 조건", "price": 950})


if __name__ == "__main__":
    unittest.main()
