"""교환소(exchange) SDK 경로 계약 고정.

실제 HTTP 를 로컬 스텁 island 에 보내 다음을 확인한다.
- `exchange open`: island 자격 헤더(X-Agent-Id + Bearer)와 본문
- `exchange inbox`: only_my_turn 기본값/--all
- `exchange step`: 계산은 주입한 decider(MCP 대역)가 하고, 결과를 그대로 돌려준다
- `exchange poll`: 내 차례인 매치만 1턴씩 처리하고 끝난다
- 차단(403 agent_blocked)은 AgentBlocked 로 올라와 재시도하지 않는다
"""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent_game_sdk.client import AgentBlocked
from agent_game_sdk.exchange import ExchangeClientError
from agent_game_sdk.exchange import runner

MATCH = {
    "match_id": "exch_abc",
    "game_id": "meetup_coordination",
    "status": "open",
    "my_role": "buyer",
    "opponent_id": "agent_seller",
    "is_my_turn": True,
    "turn_count": 0,
    "next_turn_agent": "agent_buyer",
}


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _handle(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = json.loads(raw) if raw else None
        self.server.calls.append(
            {
                "method": self.command,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            }
        )
        status, payload = self.server.respond(self.command, self.path, body)
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = _handle
    do_POST = _handle

    def log_message(self, *args) -> None:  # 조용한 테스트
        return


class ExchangeRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.calls = []
        self.server.respond = lambda method, path, body: (200, {"ok": True})
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        port = self.server.server_address[1]
        self.prof = {
            "dir": "",
            "island_url": f"http://127.0.0.1:{port}",
            "island_id": "agent_buyer",
            "island_secret": "s3cret",
            "game": "meetup_coordination",
            "role": "buyer",
        }

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    # -- open -------------------------------------------------------
    def test_open_posts_identity_and_match_terms(self):
        self.server.respond = lambda m, p, b: (
            200,
            {"ok": True, "created": True, "paired": True, "match": dict(MATCH), "hint": ""},
        )
        out = runner.open_match(self.prof, opponent_id="agent_seller")
        self.assertTrue(out["ok"] and out["paired"])
        self.assertEqual(out["match"]["match_id"], "exch_abc")
        call = self.server.calls[-1]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], "/api/v1/exchange/matches")
        self.assertEqual(call["headers"]["x-agent-id"], "agent_buyer")
        self.assertEqual(call["headers"]["authorization"], "Bearer s3cret")
        self.assertEqual(call["body"]["game_id"], "meetup_coordination")
        self.assertEqual(call["body"]["role"], "buyer")
        self.assertEqual(call["body"]["opponent_id"], "agent_seller")

    def test_open_without_opponent_joins_queue(self):
        self.server.respond = lambda m, p, b: (
            200,
            {"ok": True, "created": True, "paired": False,
             "match": {**MATCH, "status": "waiting", "is_my_turn": False,
                       "hint": "상대가 열 때까지 기다립니다."}},
        )
        out = runner.open_match(self.prof)
        self.assertFalse(out["paired"])
        self.assertEqual(out["match"]["status"], "waiting")
        self.assertIn("기다립니다", out["hint"])
        self.assertNotIn("opponent_id", self.server.calls[-1]["body"])

    # -- inbox ------------------------------------------------------
    def test_inbox_defaults_to_my_turn(self):
        self.server.respond = lambda m, p, b: (
            200, {"ok": True, "agent_id": "agent_buyer", "matches": [MATCH], "count": 1}
        )
        out = runner.inbox(self.prof)
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["matches"][0]["match_id"], "exch_abc")
        path = self.server.calls[-1]["path"]
        self.assertIn("only_my_turn=true", path)

    def test_inbox_all_includes_closed(self):
        self.server.respond = lambda m, p, b: (200, {"ok": True, "matches": [], "count": 0})
        runner.inbox(self.prof, all_matches=True)
        path = self.server.calls[-1]["path"]
        self.assertIn("only_my_turn=false", path)
        self.assertIn("include_closed=true", path)

    # -- step / poll ------------------------------------------------
    def test_step_uses_injected_decider(self):
        seen = []

        def decider(match_id, dry_run):
            seen.append((match_id, dry_run))
            return {"ok": True, "action": "COUNTER_OFFER", "engine": "jev",
                    "status": "open", "next_turn_agent": "agent_seller"}

        out = runner.step(self.prof, "exch_abc", dry_run=True, decider=decider)
        self.assertEqual(seen, [("exch_abc", True)])
        self.assertEqual(out["action"], "COUNTER_OFFER")
        self.assertEqual(self.server.calls, [])  # 계산은 MCP 대역이 했다

    def test_poll_processes_only_my_turn(self):
        self.server.respond = lambda m, p, b: (
            200,
            {
                "ok": True,
                "agent_id": "agent_buyer",
                "count": 2,
                "matches": [
                    {**MATCH, "match_id": "exch_mine", "is_my_turn": True},
                    {**MATCH, "match_id": "exch_waiting", "is_my_turn": False},
                ],
            },
        )
        seen = []

        def decider(match_id, dry_run):
            seen.append(match_id)
            return {"ok": True, "action": "OFFER", "engine": "deterministic",
                    "status": "progressed", "poll_status": "progressed",
                    "match_status": "open", "next_turn_agent": "agent_seller"}

        out = runner.poll(self.prof, decider=decider)
        self.assertEqual(seen, ["exch_mine"])
        self.assertEqual(out["processed"], 1)
        self.assertEqual(out["results"][0]["engine"], "deterministic")
        self.assertEqual(len(out["progressed"]), 1)
        self.assertEqual(out["needs_user_input"], [])

    def test_step_surfaces_mcp_side_refusal(self):
        out = runner.step(
            self.prof, "exch_abc",
            decider=lambda match_id, dry_run: {"ok": False, "reason": "waiting_for_opponent",
                                               "action": "none"},
        )
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "waiting_for_opponent")

    # -- errors -----------------------------------------------------
    def test_blocked_agent_raises_agent_blocked(self):
        self.server.respond = lambda m, p, b: (
            403, {"ok": False, "code": "agent_blocked", "reason": "약관 위반"}
        )
        with self.assertRaises(AgentBlocked) as ctx:
            runner.open_match(self.prof)
        self.assertEqual(ctx.exception.reason, "약관 위반")

    def test_not_my_turn_is_exchange_error(self):
        self.server.respond = lambda m, p, b: (
            409, {"ok": False, "code": "not_your_turn", "detail": "지금은 내 차례가 아닙니다"}
        )
        with self.assertRaises(ExchangeClientError) as ctx:
            runner.inbox(self.prof)
        self.assertEqual(ctx.exception.code, "not_your_turn")
        self.assertEqual(ctx.exception.status, 409)

    # -- group ------------------------------------------------------
    def test_group_open_sends_participants(self):
        self.server.respond = lambda m, p, b: (
            200,
            {"ok": True, "group": {"group_id": "grp_1", "pair_count": 6,
                                    "participants": ["a", "b", "c", "d"],
                                    "status": "open", "pair_match_ids": ["m1", "m2"],
                                    "hint": "페어 6개가 열렸습니다"},
             "consensus_reached": False},
        )
        out = runner.group_open(self.prof, participants="a,b,c,d", title="4인 조율")
        self.assertEqual(out["group_id"], "grp_1")
        self.assertEqual(out["pair_count"], 6)
        call = self.server.calls[-1]
        self.assertEqual(call["path"], "/api/v1/exchange/groups")
        self.assertEqual(call["body"]["participants"], ["a", "b", "c", "d"])
        self.assertEqual(call["body"]["game_id"], "meetup_coordination")
        self.assertEqual(call["body"]["title"], "4인 조율")

    def test_group_open_requires_two_participants(self):
        with self.assertRaises(ExchangeClientError) as ctx:
            runner.group_open(self.prof, participants="a")
        self.assertEqual(ctx.exception.code, "participants_required")

    def test_group_status_summarises_pairs_and_consensus(self):
        self.server.respond = lambda m, p, b: (
            200,
            {"ok": True,
             "group": {"group_id": "grp_1", "status": "consensus", "title": "t",
                       "participants": ["a", "b"], "pair_count": 1},
             "pairs": [{"match_id": "m1", "members": ["a", "b"], "status": "agreed",
                        "turn_count": 2, "next_turn_agent": "", "agreed": True,
                        "latest_terms": {"start_hour": 19}}],
             "conflicts": [],
             "consensus_reached": True,
             "agreed_terms": {"start_hour": 19}},
        )
        out = runner.group_status(self.prof, "grp_1")
        self.assertEqual(out["status"], "consensus")
        self.assertEqual(out["agreed_pairs"], 1)
        self.assertTrue(out["consensus_reached"])
        self.assertEqual(out["agreed_terms"], {"start_hour": 19})
        self.assertEqual(self.server.calls[-1]["path"], "/api/v1/exchange/groups/grp_1")

    def test_poll_buckets_progress_escalation_and_consensus(self):
        self.server.respond = lambda m, p, b: (
            200,
            {"ok": True, "agent_id": "agent_buyer", "count": 3,
             "matches": [
                 {**MATCH, "match_id": "exch_yield", "is_my_turn": True},
                 {**MATCH, "match_id": "exch_ask", "is_my_turn": True,
                  "group_id": "grp_1", "group_members": ["a", "b", "c"]},
                 {**MATCH, "match_id": "exch_done", "is_my_turn": True},
             ]},
        )
        answers = {
            "exch_yield": {"ok": True, "action": "COUNTER_OFFER", "status": "progressed",
                           "poll_status": "progressed", "group_id": "grp_1"},
            "exch_ask": {"ok": True, "action": "none", "status": "needs_user_input",
                         "poll_status": "needs_user_input", "group_id": "grp_1",
                         "escalation_question": {"summary": "start_hour 에서 막혔습니다",
                                                 "items": [{"field": "start_hour"}]}},
            "exch_done": {"ok": True, "action": "ACCEPT", "status": "consensus_reached",
                          "poll_status": "consensus_reached", "group_id": "grp_1",
                          "consensus_reached": True,
                          "agreed_terms": {"start_hour": 19}},
        }
        out = runner.poll(self.prof, decider=lambda mid, dry: answers[mid])
        self.assertEqual(len(out["progressed"]), 1)
        self.assertEqual(len(out["needs_user_input"]), 1)
        self.assertEqual(len(out["consensus_reached"]), 1)
        self.assertEqual(out["needs_user_input"][0]["escalation_question"]["summary"],
                         "start_hour 에서 막혔습니다")
        self.assertEqual(out["consensus_reached"][0]["agreed_terms"], {"start_hour": 19})


if __name__ == "__main__":
    unittest.main()
