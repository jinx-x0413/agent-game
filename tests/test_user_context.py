"""user_context: collected once by host agent, minimised, JEV-only."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_game_sdk import agent as agent_mod
from agent_game_sdk import island as island_mod
from agent_game_sdk.client import AgentGameClient
from agent_game_sdk.node import _relay_body


class TestUserContext(unittest.TestCase):
    def test_agent_dir_user_context_loaded(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "user_context.json").write_text(
                json.dumps({"budget_range": "40만원대",
                            "location_tolerance": "이동 40분까지"}),
                encoding="utf-8")
            prof = agent_mod.load_agent(d)
            self.assertEqual(prof["user_context"]["budget_range"], "40만원대")

    def test_client_fills_user_context_from_profile(self):
        c = AgentGameClient.__new__(AgentGameClient)
        c.profile = {"user_context": {"preferences": ["짧은 왕복"]}}
        merged = c._with_profile({"game_id": "g"})
        self.assertEqual(json.loads(merged["user_context"]),
                         {"preferences": ["짧은 왕복"]})
        # explicit arg wins
        merged = c._with_profile({"user_context": '{"a": 1}'})
        self.assertEqual(merged["user_context"], '{"a": 1}')
        self.assertEqual(c._conditions()["user_context"],
                         {"preferences": ["짧은 왕복"]})

    def test_node_envelope_carries_user_context(self):
        env = _relay_body({"user_context": {"schedule": "주말"}},
                             {"kind": "offer"})
        self.assertEqual(env["user_context"], {"schedule": "주말"})

    def test_island_strips_user_context(self):
        out = island_mod.scrub(
            {"terms": {"price": 1}, "user_context": {"x": 1},
             "nested": {"user_context": {"y": 2}, "ok": True}})
        self.assertNotIn("user_context", out)
        self.assertNotIn("user_context", out["nested"])

    def test_skill_documents_once_collection(self):
        skill = (Path(__file__).resolve().parents[1] / "src" /
                 "agent_game_sdk" / "skill" / "SKILL.md").read_text(
                     encoding="utf-8")
        self.assertIn("Context collection — ONCE", skill)
        self.assertIn("user_context", skill)
        self.assertIn("shown to the opponent/island", skill)
        self.assertIn("economic optimisation", skill)
        self.assertIn("walk-away", skill)


if __name__ == "__main__":
    unittest.main()


class TestUserContextNormalisation(unittest.TestCase):
    def test_dict_user_context_travels_as_json_string(self):
        c = AgentGameClient.__new__(AgentGameClient)
        c.profile = {}
        merged = c._with_profile({"user_context": {"schedule": "주말"}})
        self.assertEqual(json.loads(merged["user_context"]),
                         {"schedule": "주말"})

    def test_malformed_user_context_dropped_not_fatal(self):
        # A bad user_context must never error every duel_match poll:
        # that stranded matched matches whose opener never started.
        c = AgentGameClient.__new__(AgentGameClient)
        c.profile = {"user_context": {"a": 1}}
        merged = c._with_profile({"user_context": "{not json"})
        self.assertEqual(merged["user_context"], "{}")
        merged = c._with_profile({"user_context": "[1, 2]"})
        self.assertEqual(merged["user_context"], "{}")
