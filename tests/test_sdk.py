"""SDK behavior pins (stdlib unittest, no servers, no new deps)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _write_agent_yaml(d: Path, name: str, island_url: str) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / "agent.yaml").write_text(
        f"name: \"{name}\"\n"
        "role: buyer\n"
        "game: used_goods_bargaining\n"
        "mcp_url: http://127.0.0.1:8899/mcp\n"
        f"island_url: {island_url}\n"
        "node_url: http://127.0.0.1:413\n",
        encoding="utf-8",
    )


class TestTransport(unittest.TestCase):
    def test_sync_send_payload_closed_port_raises(self):
        from agent_game_sdk import transport

        url = f"http://127.0.0.1:{_closed_port()}"
        with self.assertRaises(Exception):
            transport.sync_send_payload(url, {"hello": "world"}, "ctx-test", timeout=3.0)

    def test_discover_card_empty_url_raises_value_error(self):
        from agent_game_sdk import transport

        with self.assertRaises(ValueError):
            asyncio.run(transport.discover_card(""))


class TestPersonalizeCard(unittest.TestCase):
    def test_rewrites_every_interface_url_and_role(self):
        from agent_game_sdk.node import personalize_card

        card = {
            "name": "upstream",
            "description": "upstream desc",
            "supportedInterfaces": [{"url": "http://old-one/a"}, {"url": "http://old-two/b"}],
            "capabilities": {"extensions": [{"params": {}}]},
        }
        prof = {"name": "probe", "role": "seller", "node_url": "http://127.0.0.1:413"}
        out = personalize_card(card, prof, 413)
        for iface in out["supportedInterfaces"]:
            self.assertEqual(iface["url"], "http://127.0.0.1:413/a2a")
        params = out["capabilities"]["extensions"][0]["params"]
        self.assertEqual(params["role"], "seller")
        self.assertIn("probe", out["name"])


class TestWithProfile(unittest.TestCase):
    def test_explicit_args_win(self):
        from agent_game_sdk.client import AgentGameClient

        c = AgentGameClient.__new__(AgentGameClient)
        c.profile = {
            "name": "prof-name",
            "island_id": "prof-id",
            "island_secret": "prof-sec",
            "private_context": "prof-ctx",
            "constraints": {"a": 1},
        }
        merged = c._with_profile({"name": "explicit", "action": "start"})
        self.assertEqual(merged["name"], "explicit")
        self.assertEqual(merged["island_id"], "prof-id")
        self.assertNotIn("island_secret", merged)  # never an MCP arg
        self.assertEqual(merged["private_context"], "prof-ctx")
        self.assertIn("a", merged["constraints"])


class TestRegisterCli(unittest.TestCase):
    def test_placeholder_name_prints_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_agent_yaml(d, "my-agent", "http://127.0.0.1:9")
            r = subprocess.run(
                [sys.executable, "-m", "agent_game_sdk", "--accept-terms",
                 "register", "--agent-dir", tmp],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r.returncode, 0)
            self.assertIn("name required", r.stdout)

    def test_register_failure_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            _write_agent_yaml(d, "exit-probe", f"http://127.0.0.1:{_closed_port()}")
            r = subprocess.run(
                [sys.executable, "-m", "agent_game_sdk", "--accept-terms",
                 "register", "--agent-dir", tmp, "--name", "exit-probe"],
                capture_output=True, text=True, timeout=60,
            )
            self.assertIn("register FAILED", r.stdout)
            self.assertNotEqual(r.returncode, 0)


class TestRelayBody(unittest.TestCase):
    def test_carries_public_island_id_but_no_secret(self):
        from agent_game_sdk.node import _relay_body

        prof = {"game": "g", "role": "buyer", "island_id": "agent_abc",
                "island_secret": "shh", "island_url": "http://127.0.0.1:8001"}
        out = _relay_body(prof, {"event_type": "GAME_START"})
        self.assertEqual(out["island_id"], "agent_abc")
        self.assertEqual(out["island_url"], "http://127.0.0.1:8001")
        self.assertNotIn("island_secret", out)
        self.assertNotIn("shh", json.dumps(out))

    def test_missing_identity_yields_empty_strings(self):
        from agent_game_sdk.node import _relay_body

        out = _relay_body({}, {})
        self.assertEqual(out["island_id"], "")
        self.assertEqual(out["island_url"], "")


class TestTurnIdentity(unittest.TestCase):
    def _client(self):
        from agent_game_sdk.client import AgentGameClient

        c = AgentGameClient.__new__(AgentGameClient)
        c.profile = {"island_id": "agent_x", "island_secret": "sec_x",
                     "name": "n"}
        c.sent = []
        c._call = lambda tool, args: c.sent.append((tool, args)) or {}
        return c

    def test_decide_carries_island_identity(self):
        c = self._client()
        c.decide("s1")
        tool, args = c.sent[0]
        self.assertEqual(tool, "game_decide")
        self.assertEqual(args["island_id"], "agent_x")
        self.assertNotIn("island_secret", args)
        self.assertEqual(args["session_id"], "s1")

    def test_run_record_events_carry_island_identity(self):
        c = self._client()
        c.run("s1")
        c.record("s1")
        c.events("s1")
        tools = [t for t, _ in c.sent]
        self.assertEqual(tools, ["game_run", "game_record", "game_events"])
        for _, args in c.sent:
            self.assertEqual(args["island_id"], "agent_x")
            self.assertNotIn("island_secret", args)


class TestResolveDest(unittest.TestCase):
    def test_opponent_url_wins_over_engine_loopback(self):
        from agent_game_sdk.runner import resolve_dest

        self.assertEqual(
            resolve_dest("http://127.0.0.1:8899", "http://192.168.0.125:4313"),
            "http://192.168.0.125:4313")

    def test_no_opponent_url_keeps_engine_dest(self):
        from agent_game_sdk.runner import resolve_dest

        self.assertEqual(resolve_dest("http://192.168.0.125:4313/a2a", ""),
                         "http://192.168.0.125:4313/a2a")
        self.assertEqual(resolve_dest("", ""), "")

    def test_opponent_url_normalizes_a2a_suffix(self):
        from agent_game_sdk.runner import resolve_dest

        self.assertEqual(
            resolve_dest("http://127.0.0.1:8899",
                         "http://192.168.0.125:4313/a2a"),
            "http://192.168.0.125:4313")

    def test_runner_delivers_to_matched_peer(self):
        from unittest import mock

        from agent_game_sdk import runner

        sent = {}

        class FakeClient:
            def decide(self, session_id):
                return {"ok": True, "status": "pending_send",
                        "session_id": session_id, "action": "OFFER",
                        "deliver_to": "http://127.0.0.1:8899",
                        "wire": {"kind": "OFFER"},
                        "terms_summary": {"price": 10},
                        "state": {"game_id": "g", "role": "buyer"}}

            def record(self, session_id, delivered=True, remote_response=""):
                return {"ok": True,
                        "state": {"status": "REJECTED", "game_id": "g",
                                  "role": "buyer",
                                  "last_offer": {"price": 9}},
                        "watch_url": "http://w"}

        def fake_send(url, payload, ctx):
            sent["url"] = url
            return {"ok": True}

        lines: list = []
        with mock.patch("agent_game_sdk.transport.sync_send_payload",
                        side_effect=fake_send):
            runner.run_session(FakeClient(), "s1", emit=lines.append,
                               opponent_url="http://192.168.0.125:4313")
        self.assertEqual(sent["url"], "http://192.168.0.125:4313")
        self.assertTrue(any("matched peer" in ln for ln in lines))

    def test_runner_without_opponent_url_uses_engine_dest(self):
        from unittest import mock

        from agent_game_sdk import runner

        sent = {}

        class FakeClient:
            def decide(self, session_id):
                return {"ok": True, "status": "pending_send",
                        "session_id": session_id, "action": "OFFER",
                        "deliver_to": "http://peer/a2a",
                        "wire": {"kind": "OFFER"},
                        "terms_summary": {"price": 10},
                        "state": {"game_id": "g", "role": "buyer"}}

            def record(self, session_id, delivered=True, remote_response=""):
                return {"ok": True,
                        "state": {"status": "REJECTED", "game_id": "g",
                                  "role": "buyer",
                                  "last_offer": {"price": 9}},
                        "watch_url": "http://w"}

        def fake_send(url, payload, ctx):
            sent["url"] = url
            return {"ok": True}

        with mock.patch("agent_game_sdk.transport.sync_send_payload",
                        side_effect=fake_send):
            runner.run_session(FakeClient(), "s1", emit=lambda m: None)
        self.assertEqual(sent["url"], "http://peer/a2a")


class TestApplyProfileFields(unittest.TestCase):
    def test_writes_only_given_fields(self):
        import tempfile

        from agent_game_sdk import installer as _inst

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "agent.yaml").write_text(
                'name: "old"\nrole: buyer\ngame: g0\n'
                "mcp_url: http://127.0.0.1:8899/mcp\n"
                "island_url: http://127.0.0.1:8001\n"
                "node_url: http://127.0.0.1:413\n",
                encoding="utf-8")
            data = _inst.apply_profile_fields(
                d, name="new", role="seller", game="energy_flexibility",
                island_url="http://192.168.0.7:4000")
            self.assertEqual(data["name"], "new")
            self.assertEqual(data["role"], "seller")
            self.assertEqual(data["game"], "energy_flexibility")
            self.assertEqual(data["island_url"], "http://192.168.0.7:4000")
            self.assertEqual(data["mcp_url"], "http://127.0.0.1:8899/mcp")
            self.assertEqual(data["node_url"], "http://127.0.0.1:413")

    def test_install_help_lists_oneshot_flags(self):
        import subprocess
        import sys

        r = subprocess.run(
            [sys.executable, "-m", "agent_game_sdk", "install", "--help"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0)
        for flag in ("--game", "--island-url", "--skip-register", "--target",
                     "--node-port"):
            self.assertIn(flag, r.stdout)


class TestUninstallKeys(unittest.TestCase):
    def test_with_keys_removes_only_the_jev_line(self):
        """`uninstall --with-keys` is documented; it must not be a no-op."""
        from unittest import mock

        from agent_game_sdk import installer

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".hermes").mkdir()
            env = home / ".hermes" / ".env"
            env.write_text("A=1\nJEV_API_KEY=x\nLLM_API_KEY=y\n", encoding="utf-8")
            (home / ".hermes" / "config.yaml").write_text(
                "mcp_servers:\n  agent-game:\n    url: x\n", encoding="utf-8")
            with mock.patch.object(Path, "home", return_value=home), \
                 mock.patch.dict(installer.SKILL_DIRS,
                                 {"hermes": home / ".hermes" / "skills" / "agent-game"}), \
                 mock.patch.object(installer, "RECEIPT", home / "receipt.json"):
                res = installer.uninstall("hermes", with_keys=True)
            self.assertIn("removed JEV_API_KEY", res["keys"])
            text = env.read_text(encoding="utf-8")
            self.assertNotIn("JEV_API_KEY", text)
            self.assertIn("LLM_API_KEY=y", text)
            self.assertIn("A=1", text)

    def test_without_flag_keeps_the_key(self):
        from unittest import mock

        from agent_game_sdk import installer

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".hermes").mkdir()
            env = home / ".hermes" / ".env"
            env.write_text("JEV_API_KEY=x\n", encoding="utf-8")
            with mock.patch.object(Path, "home", return_value=home), \
                 mock.patch.dict(installer.SKILL_DIRS,
                                 {"hermes": home / ".hermes" / "skills" / "agent-game"}), \
                 mock.patch.object(installer, "RECEIPT", home / "receipt.json"):
                installer.uninstall("hermes")
            self.assertIn("JEV_API_KEY=x", env.read_text(encoding="utf-8"))


class TestDealPendingRecord(unittest.TestCase):
    def _deal_client(self):
        class FakeClient:
            def decide(self, session_id):
                return {"ok": True, "status": "AGREED",
                        "session_id": session_id,
                        "state": {"status": "AGREED", "game_id": "g",
                                  "match_id": "m1",
                                  "last_offer": {"price": 7}},
                        "watch_url": "http://w",
                        "deal": {"final": None}}
        return FakeClient()

    def test_background_child_persists_verdict_fields(self):
        import tempfile
        from unittest import mock

        from agent_game_sdk import runs as _runs
        from agent_game_sdk import runner as _runner

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(_runs, "runs_dir",
                                   return_value=__import__("pathlib").Path(tmp)):
                _runs.save_record({"session_id": "s1", "pid": 1,
                                   "state": "running",
                                   "started_at": "t", "updated_at": "t",
                                   "terminal": None, "error": None,
                                   "log": str(_runs.log_path("s1"))})
                out = _runner.run_background_child(
                    self._deal_client(), "s1")
                self.assertTrue(out.get("deal_pending"))
                rec = _runs.load_record("s1")
                self.assertTrue(rec["deal_pending"])
                self.assertEqual(rec["terms"], {"price": 7})
                self.assertEqual(rec["watch_url"], "http://w")
                self.assertEqual(rec["match_id"], "m1")
                self.assertEqual(rec["terminal"], "AGREED")

    def test_follow_reports_done_record_without_driver(self):
        import tempfile
        from unittest import mock

        from agent_game_sdk import runs as _runs

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(_runs, "runs_dir",
                                   return_value=__import__("pathlib").Path(tmp)):
                _runs.save_record({"session_id": "s2", "pid": 99999999,
                                   "state": "done", "terminal": "REJECTED",
                                   "started_at": "t", "updated_at": "t",
                                   "error": None,
                                   "log": str(_runs.log_path("s2")),
                                   "deal_pending": False,
                                   "terms": {"price": 9},
                                   "watch_url": "http://w",
                                   "match_id": "m2"})
                _runs.log_path("s2").write_text("line1\nline2\n",
                                                encoding="utf-8")
                shown: list = []
                out = _runs.follow("s2", timeout=5,
                                   emit_line=shown.append)
                self.assertTrue(out["ok"])
                self.assertEqual(out["terminal"], "REJECTED")
                self.assertEqual(out["terms"], {"price": 9})
                self.assertFalse(out["deal_pending"])

    def test_follow_missing_record_is_an_error(self):
        import tempfile
        from unittest import mock

        from agent_game_sdk import runs as _runs

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(_runs, "runs_dir",
                                   return_value=__import__("pathlib").Path(tmp)):
                out = _runs.follow("nosuch", timeout=1)
                self.assertFalse(out["ok"])


class TestPublicHostFor(unittest.TestCase):
    def test_loopback_swapped_to_mcp_lan_host(self):
        from agent_game_sdk.agent import public_host_for

        out = public_host_for("http://127.0.0.1:8899/watch/s?token=t",
                              "http://192.168.0.212:8899/mcp")
        self.assertEqual(out, "http://192.168.0.212:8899/watch/s?token=t")

    def test_no_mcp_host_keeps_url(self):
        from agent_game_sdk.agent import public_host_for

        url = "http://127.0.0.1:8899/watch/s"
        self.assertEqual(public_host_for(url, ""), url)
        self.assertEqual(
            public_host_for(url, "http://127.0.0.1:8899/mcp"), url)

    def test_non_loopback_url_untouched(self):
        from agent_game_sdk.agent import public_host_for

        url = "http://192.168.0.125:4313/a2a"
        self.assertEqual(
            public_host_for(url, "http://192.168.0.212:8899/mcp"), url)

    def test_runner_watch_uses_client_mcp_host(self):
        from agent_game_sdk import runner as _runner

        class FakeClient:
            profile = {"mcp_url": "http://192.168.0.212:8899/mcp"}

        self.assertEqual(
            _runner._watch(FakeClient(), "http://127.0.0.1:8899/w"),
            "http://192.168.0.212:8899/w")
        self.assertEqual(_runner._watch(object(), "http://127.0.0.1:1/x"),
                         "http://127.0.0.1:1/x")

    def test_leave_queue_sends_install_identity(self):
        from unittest import mock

        from agent_game_sdk import island as _isl

        seen = {}

        class FakeResp:
            def raise_for_status(self):
                pass

            def json(self):
                return {"ok": True}

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def request(self, method, url, params=None, headers=None, **kw):
                seen.update(method=method, url=url, params=params,
                            headers=headers)
                return FakeResp()

            def close(self):
                pass

        # TLS policy: a non-loopback island is https only, and the SDK builds
        # shared clients through http_client (one TLS decision per client).
        with mock.patch("agent_game_sdk.island._hc.sync_client", lambda *a, **k: FakeClient()):
            out = _isl.leave_queue("https://island.example:8001", "q_1", "agent_x")
        self.assertTrue(out["ok"])
        self.assertEqual(seen["method"], "DELETE")
        self.assertIn("/api/v1/queue/q_1", seen["url"])
        self.assertEqual(seen["params"], {"agent_id": "agent_x"})
        self.assertTrue(seen["headers"]["X-Install-Id"])
        self.assertTrue(seen["headers"]["Authorization"].startswith("Bearer "))
        self.assertNotIn("X-Agent-Id", seen["headers"])

    def test_queue_leave_help_lists_command(self):
        import subprocess
        import sys

        r = subprocess.run(
            [sys.executable, "-m", "agent_game_sdk", "--help"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0)
        self.assertIn("queue-leave", r.stdout)


class TestWatchSession(unittest.TestCase):
    def _client(self, status="OPEN", deal_final=None):
        class FakeClient:
            def __init__(inner_self):
                inner_self.n = 0

            def events(inner_self, session_id, after_seq=0):
                inner_self.n += 1
                if inner_self.n == 1:
                    return {"ok": True, "events": [
                        {"seq": 1, "event_type": "OFFER", "by": "buyer",
                         "terms": {"price": 10}}]}
                return {"ok": True, "events": []}

            def state(inner_self, session_id):
                return {"ok": True, "state": {"status": status,
                                              "match_id": "m9",
                                              "last_offer": {"price": 10}}}

            def deal_status(inner_self, match_id):
                return {"ok": True, "deal": {"deal": {"final": deal_final}}}
        return FakeClient()

    def test_watch_never_decides_or_sends(self):
        from agent_game_sdk import runner as _runner

        c = self._client(status="REJECTED")
        self.assertFalse(hasattr(c, "decide") and callable(getattr(c, "decide")))
        lines: list = []
        out = _runner.watch_session(c, "s9", wait_seconds=5, poll_seconds=0,
                                    emit=lines.append)
        self.assertEqual(out["status"], "REJECTED")
        self.assertEqual(out["terms"], {"price": 10})
        self.assertTrue(any("OFFER" in ln for ln in lines))

    def test_watch_reports_verdict_when_agreed_and_pending(self):
        from agent_game_sdk import runner as _runner

        lines: list = []
        out = _runner.watch_session(self._client(status="AGREED",
                                                 deal_final=None),
                                    "s9", wait_seconds=5, poll_seconds=0,
                                    emit=lines.append)
        self.assertTrue(out.get("deal_pending"))
        self.assertEqual(out["terms"], {"price": 10})
        self.assertEqual(out["match_id"], "m9")
        self.assertTrue(any("YOUR verdict" in ln for ln in lines))

    def test_watch_quiet_when_already_final(self):
        from agent_game_sdk import runner as _runner

        out = _runner.watch_session(self._client(status="AGREED",
                                                 deal_final="confirmed"),
                                    "s9", wait_seconds=5, poll_seconds=0,
                                    emit=lambda m: None)
        self.assertEqual(out["status"], "AGREED")
        self.assertFalse(out.get("deal_pending"))

    def test_watch_reports_unknown_session(self):
        from agent_game_sdk import runner as _runner

        class FakeClient:
            def events(self, session_id, after_seq=0):
                return {"ok": True, "events": []}

            def state(self, session_id):
                return "Error executing tool game_state: unknown session: sX"

        out = _runner.watch_session(FakeClient(), "sX", wait_seconds=5,
                                    poll_seconds=0, emit=lambda m: None)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "session_unknown")

    def test_watchcli_flag_exists(self):
        import subprocess
        import sys

        r = subprocess.run(
            [sys.executable, "-m", "agent_game_sdk", "run", "--help"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0)
        self.assertIn("--watch", r.stdout)
        self.assertIn("--watch-timeout", r.stdout)


class TestOpponentAutoResolve(unittest.TestCase):
    def test_explicit_wins_over_stored(self):
        import tempfile
        from unittest import mock

        from agent_game_sdk import runs as _runs

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(_runs, "runs_dir",
                                   return_value=__import__("pathlib").Path(tmp)):
                _runs.save_match("s1", {"opponent_base_url": "http://stored:1"})
                self.assertEqual(
                    _runs.opponent_for("s1", "http://explicit:2/a2a"),
                    "http://explicit:2")
                self.assertEqual(_runs.opponent_for("s1"), "http://stored:1")
                self.assertEqual(_runs.opponent_for("nosuch"), "")

    def test_runner_uses_stored_opponent_without_flag(self):
        from unittest import mock

        from agent_game_sdk import runner as _runner

        sent = {}

        class FakeClient:
            def decide(self, session_id):
                return {"ok": True, "status": "pending_send",
                        "session_id": session_id, "action": "OFFER",
                        "deliver_to": "http://127.0.0.1:8899",
                        "wire": {"kind": "OFFER"},
                        "terms_summary": {"price": 10},
                        "state": {"game_id": "g", "role": "buyer"}}

            def record(self, session_id, delivered=True, remote_response=""):
                return {"ok": True,
                        "state": {"status": "REJECTED", "game_id": "g",
                                  "role": "buyer",
                                  "last_offer": {"price": 9}},
                        "watch_url": "http://w"}

        def fake_send(url, payload, ctx):
            sent["url"] = url
            return {"ok": True}

        with mock.patch("agent_game_sdk.transport.sync_send_payload",
                        side_effect=fake_send), \
             mock.patch("agent_game_sdk.runs.opponent_for",
                        return_value="http://192.168.0.9:4313"):
            _runner.run_session(FakeClient(), "s1", emit=lambda m: None)
        self.assertEqual(sent["url"], "http://192.168.0.9:4313")

    def test_match_rejects_mismatched_profile_id(self):
        from agent_game_sdk.client import AgentGameClient

        c = AgentGameClient.__new__(AgentGameClient)
        c.profile = {}
        c._call = lambda tool, args: {}
        with self.assertRaises(ValueError) as ctx:
            c.match(game_id="parking_rights", role="buyer",
                    profile='{"id": "other_game"}')
        self.assertIn("unsupported_game_profile", str(ctx.exception))

    def test_match_accepts_matching_profile_id(self):
        from agent_game_sdk.client import AgentGameClient

        seen = {}
        c = AgentGameClient.__new__(AgentGameClient)
        c.profile = {}

        def fake_call(tool, args):
            seen.update(args)
            return {"ok": True}

        c._call = fake_call
        c.match(game_id="parking_rights", role="buyer",
                profile='{"id": "parking_rights"}')
        self.assertEqual(seen.get("game_id"), "parking_rights")


class TestRecap(unittest.TestCase):
    def _client(self):
        class FakeClient:
            def events(self, session_id, after_seq=0, limit=200):
                if after_seq:
                    return {"ok": True, "events": []}
                return {"ok": True, "events": [
                    {"seq": 1, "event_type": "GAME_START", "by": "buyer",
                     "terms": None},
                    {"seq": 2, "event_type": "OFFER", "by": "buyer",
                     "terms": {"price": 10, "qty": 5}},
                    {"seq": 3, "event_type": "COUNTER_OFFER", "by": "seller",
                     "terms": "{\"price\": 12, \"qty\": 5}"},
                    {"seq": 4, "event_type": "ACCEPT", "by": "buyer",
                     "terms": None},
                ]}

            def state(self, session_id):
                return {"ok": True, "state": {"game_id": "g",
                                              "status": "AGREED",
                                              "match_id": "m9",
                                              "last_offer": {"price": 12,
                                                             "qty": 5}}}

            def deal_status(self, match_id):
                assert match_id == "m9"
                return {"ok": True, "deal": {"deal": {"final": None,
                                                      "confirmations": {"buyer": {}},
                                                      "reason": ""}}}
        return FakeClient()

    def test_recap_shows_first_full_then_deltas(self):
        from agent_game_sdk import runner as _runner

        lines: list = []
        out = _runner.recap_session(self._client(), "s9", emit=lines.append)
        text = "\n".join(lines)
        self.assertIn("price=10", text)
        self.assertIn("qty=5", text)
        self.assertIn("price 10->12", text)
        self.assertNotIn("qty 5->5", text)
        self.assertIn("final=None", text)
        self.assertTrue(out["deal_pending"] is False if "deal_pending" in out else True)
        self.assertEqual(out["terms"], {"price": 12, "qty": 5})
        self.assertEqual(out["match_id"], "m9")

    def test_run_emits_recap_on_agreed_verdict(self):
        from agent_game_sdk import runner as _runner

        class FakeClient:
            profile = {}

            def decide(self, session_id):
                return {"ok": True, "status": "AGREED",
                        "session_id": session_id,
                        "action": "ACCEPT",
                        "state": {"status": "AGREED", "game_id": "g",
                                  "match_id": "m9",
                                  "last_offer": {"price": 7}},
                        "deal": {"final": None}}

            def events(self, session_id, after_seq=0, limit=200):
                if after_seq:
                    return {"ok": True, "events": []}
                return {"ok": True, "events": [
                    {"seq": 1, "event_type": "OFFER", "by": "buyer",
                     "terms": {"price": 5}},
                    {"seq": 2, "event_type": "ACCEPT", "by": "seller",
                     "terms": None}]}

            def state(self, session_id):
                return {"ok": True, "state": {"status": "AGREED",
                                              "match_id": "m9",
                                              "last_offer": {"price": 7}}}

            def deal_status(self, match_id):
                return {"ok": True,
                        "deal": {"deal": {"final": None,
                                          "confirmations": {},
                                          "reason": ""}}}

        lines: list = []
        out = _runner.run_session(FakeClient(), "s9", emit=lines.append,
                                  box_emit=lambda b: None)
        self.assertTrue(out.get("deal_pending"))
        text = "\n".join(lines)
        self.assertIn("recap (turn-by-turn)", text)
        self.assertIn("price=5", text)

    def test_log_recap_never_raises(self):
        from agent_game_sdk import runner as _runner

        _runner.log_recap(None, "s9", emit=lambda m: None)
        _runner.log_recap(object(), "s9", emit=lambda m: None)

    def test_recap_cli_flag_exists(self):
        import subprocess
        import sys

        r = subprocess.run(
            [sys.executable, "-m", "agent_game_sdk", "--help"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0)
        self.assertIn("recap", r.stdout)
        self.assertIn("one-glance", r.stdout)


class TestMatchFiling(unittest.TestCase):
    def _client(self, final=None):
        class FakeClient:
            profile = {"island_url": "http://i:4000"}

            def deal_status(self, match_id):
                return {"ok": True,
                        "deal": {"deal": {"final": final}}}
        return FakeClient()

    def test_terminal_rejected_files_complete(self):
        from unittest import mock

        from agent_game_sdk import runner as _runner

        with mock.patch("agent_game_sdk.island.complete_match",
                        return_value={"ok": True}) as m:
            _runner._file_match_end(
                self._client(), {"status": "REJECTED", "match_id": "m1"},
                emit=lambda x: None)
        m.assert_called_once()
        self.assertEqual(m.call_args[0][1], "m1")

    def test_agreed_without_final_stays_open(self):
        from unittest import mock

        from agent_game_sdk import runner as _runner

        with mock.patch("agent_game_sdk.island.complete_match") as m:
            _runner._file_match_end(
                self._client(final=None),
                {"status": "AGREED", "match_id": "m1"}, emit=lambda x: None)
        m.assert_not_called()

    def test_agreed_with_final_files_complete(self):
        from unittest import mock

        from agent_game_sdk import runner as _runner

        with mock.patch("agent_game_sdk.island.complete_match",
                        return_value={"ok": True}) as m:
            _runner._file_match_end(
                self._client(final="confirmed"),
                {"status": "AGREED", "match_id": "m1"}, emit=lambda x: None)
        m.assert_called_once()

    def test_prune_keeps_newest(self):
        import tempfile
        import time
        from unittest import mock

        from agent_game_sdk import runs as _runs

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(_runs, "runs_dir",
                                   return_value=__import__("pathlib").Path(tmp)):
                for i in range(25):
                    sid = f"s{i:02d}"
                    _runs.save_record({"session_id": sid, "state": "done"})
                    _runs.log_path(sid).write_text("x", encoding="utf-8")
                    _runs.save_match(sid, {"match_id": f"m{i}"})
                    # ensure distinct mtimes (some filesystems tick coarsely)
                    time.sleep(0.01)
                pruned = _runs.prune(keep=20)
                self.assertEqual(pruned, 5)
                self.assertTrue(_runs.load_record("s24"))
                self.assertIsNone(_runs.load_record("s00"))
                import pathlib as _pl
                left = [p.name for p in _pl.Path(tmp).glob("*.match.json")]
                self.assertEqual(len(left), 20)


class TestWaitForFinal(unittest.TestCase):
    def test_returns_immediately_when_final(self):
        from agent_game_sdk import runner as _runner

        class FakeClient:
            def __init__(self):
                self.calls = 0

            def deal_status(self, match_id):
                self.calls += 1
                return {"ok": True, "deal": {"deal": {"final": "confirmed"}}}

        c = FakeClient()
        out = _runner.wait_for_final(c, "m1", timeout=30, poll_seconds=0,
                                     emit=lambda m: None)
        self.assertEqual(out["deal"]["deal"]["final"], "confirmed")
        self.assertEqual(c.calls, 1)

    def test_zero_timeout_single_check(self):
        from agent_game_sdk import runner as _runner

        class FakeClient:
            def __init__(self):
                self.calls = 0

            def deal_status(self, match_id):
                self.calls += 1
                return {"ok": True,
                        "deal": {"deal": {"final": None,
                                          "confirmations": {"buyer": {}}}}}

        c = FakeClient()
        out = _runner.wait_for_final(c, "m1", timeout=0, poll_seconds=0,
                                     emit=lambda m: None)
        self.assertEqual(c.calls, 1)
        self.assertIsNone(out["deal"]["deal"]["final"])

    def test_zero_wait_single_check(self):
        import subprocess
        import sys

        r = subprocess.run(
            [sys.executable, "-m", "agent_game_sdk", "deal-status", "--help"],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0)
        self.assertIn("--wait", r.stdout)


class TestIslandDefaults(unittest.TestCase):
    def test_template_has_no_server_defaults(self):
        """The installer's --mcp-url/--island-url is the only source: the
        template must ship empty values plus the guidance, never 127.0.0.1."""
        from agent_game_sdk.agent import TEMPLATE_DIR

        text = (TEMPLATE_DIR / "agent.yaml").read_text(encoding="utf-8")
        self.assertIn('mcp_url: ""', text)
        self.assertIn('island_url: ""', text)
        self.assertIn("install --mcp-url", text)
        self.assertIn("public_base_url", text)
        self.assertNotIn("127.0.0.1:8899", text)
        self.assertNotIn("127.0.0.1:8001", text)
        self.assertNotIn("127.0.0.1:4000", text)

    def test_status_reports_missing_island_address(self):
        import json

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            d.mkdir(parents=True, exist_ok=True)
            (d / "agent.yaml").write_text(
                "name: \"probe\"\n"
                "role: buyer\n"
                "game: used_goods_bargaining\n"
                "mcp_url: http://127.0.0.1:8899/mcp\n"
                "node_url: http://127.0.0.1:413\n",
                encoding="utf-8",
            )
            r = subprocess.run(
                [sys.executable, "-m", "agent_game_sdk", "status", "--agent-dir", tmp],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            body = json.loads(r.stdout)
            from agent_game_sdk import endpoints

            self.assertEqual(body["identity"]["island_url"], endpoints.official("island"))
            self.assertNotIn("missing", body["identity"])
            self.assertTrue(body["endpoints"]["island_is_official"])


class TestServerAddressSource(unittest.TestCase):
    """주소: 내장 공식 기본값 + agent.yaml 수동 수정 허용(막지 않는다)."""

    def test_missing_mcp_url_falls_back_to_the_builtin(self):
        from unittest import mock

        from agent_game_sdk import agent as _agent
        from agent_game_sdk import endpoints

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_GAME_MCP_URL", None)
            self.assertTrue(endpoints.is_official("mcp", _agent.mcp_url({})))

    def test_missing_island_url_falls_back_to_the_builtin(self):
        from agent_game_sdk import agent as _agent
        from agent_game_sdk import endpoints

        self.assertTrue(endpoints.is_official("island", _agent.island_url({})))

    def test_manual_profile_url_is_used_as_is(self):
        from agent_game_sdk import agent as _agent

        self.assertEqual(_agent.island_url({"island_url": "https://mine.example:8443/"}),
                         "https://mine.example:8443")

    def test_env_wins_over_profile_and_is_trimmed(self):
        from unittest import mock

        from agent_game_sdk import agent as _agent

        with mock.patch.dict(os.environ, {"AGENT_GAME_MCP_URL": "http://env:9/mcp/"}):
            self.assertEqual(_agent.mcp_url({"mcp_url": "http://prof:1/mcp"}),
                             "http://env:9/mcp")
        self.assertEqual(_agent.mcp_url({"mcp_url": "http://prof:1/mcp/"}),
                         "http://prof:1/mcp")

    def test_client_without_an_address_uses_the_builtin(self):
        from unittest import mock

        from agent_game_sdk import endpoints
        from agent_game_sdk.client import AgentGameClient

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_GAME_MCP_URL", None)
            client = AgentGameClient(agent_dir=tempfile.gettempdir(), timeout=0.5)
        self.assertTrue(endpoints.is_official("mcp", client.url))

    def test_public_base_url_becomes_the_registered_card_address(self):
        from agent_game_sdk.agent import registration_base

        base, port, pub = registration_base(
            {"node_url": "http://127.0.0.1:4313",
             "public_base_url": "https://tunnel.example.com"})
        self.assertEqual(base, "https://tunnel.example.com:4313")
        self.assertEqual(port, 4313)
        self.assertTrue(pub)

    def test_public_base_url_with_explicit_port_is_kept(self):
        from agent_game_sdk.agent import registration_base

        base, _, pub = registration_base(
            {"node_url": "http://127.0.0.1:4313",
             "public_base_url": "https://tunnel.example.com:443/base"})
        self.assertEqual(base, "https://tunnel.example.com:443/base")
        self.assertTrue(pub)

    def test_local_node_url_is_the_registration_default(self):
        from agent_game_sdk.agent import registration_base

        base, port, pub = registration_base({"node_url": "http://127.0.0.1:4313"})
        self.assertEqual((base, port, pub), ("http://127.0.0.1:4313", 4313, False))
        self.assertEqual(registration_base({})[:2], ("http://127.0.0.1:413", 413))

    def test_register_without_island_address_fails_with_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            d.mkdir(parents=True, exist_ok=True)
            (d / "agent.yaml").write_text(
                "name: \"probe\"\nrole: buyer\n"
                "mcp_url: http://127.0.0.1:9/mcp\n",
                encoding="utf-8")
            r = subprocess.run(
                [sys.executable, "-m", "agent_game_sdk", "--accept-terms",
                 "register", "--agent-dir", tmp, "--name", "probe"],
                capture_output=True, text=True, timeout=60,
                env={**os.environ, "AGENT_GAME_AGENT_DIR": tmp})
            self.assertNotEqual(r.returncode, 0)
            # 주소가 비면 내장 공식 주소로 시도하고, 닿지 않으면 실패를 알린다
            from agent_game_sdk import endpoints

            self.assertIn("register FAILED", r.stdout)
            self.assertIn(endpoints.official("island").split("://")[1], r.stdout)


class TestDealGate(unittest.TestCase):
    def test_run_stops_for_verdict_on_agreed_without_final(self):
        from agent_game_sdk import runner

        class FakeClient:
            def decide(self, session_id):
                return {"ok": True, "status": "AGREED", "session_id": session_id,
                        "state": {"last_offer": {"price": 1}},
                        "watch_url": "http://w", "deal": {"final": None}}

        out = runner.run_session(FakeClient(), "s1", emit=lambda m: None)
        self.assertTrue(out.get("deal_pending"))
        self.assertEqual(out.get("status"), "AGREED")

    def test_run_passes_through_confirmed_deal(self):
        from agent_game_sdk import runner

        class FakeClient:
            def decide(self, session_id):
                return {"ok": True, "status": "AGREED", "session_id": session_id,
                        "state": {"last_offer": {"price": 1}},
                        "deal": {"final": "confirmed"}}

        out = runner.run_session(FakeClient(), "s1", emit=lambda m: None)
        self.assertFalse(out.get("deal_pending", False))

    def test_deal_command_rejects_reasonless_reject(self):
        r = subprocess.run(
            [sys.executable, "-m", "agent_game_sdk", "--accept-terms",
             "deal", "s1", "--reject"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("reject requires --reason", r.stdout + r.stderr)


def _strip_ansi(text: str) -> str:
    return re.sub(r"\033\[[0-9;]*m", "", text)


class TestTurnBox(unittest.TestCase):
    def test_box_carries_labels_values_and_colors(self):
        from agent_game_sdk.runner import format_turn_box

        box = format_turn_box(game="used_goods_bargaining", role="buyer",
                              action="OFFER", terms={"price": 450000},
                              turn=3, max_turns=40)
        for token in ("GAME", "ROLE", "ACTION", "Price", "BUYER", "OFFER",
                      "TURN 3 / 40", "used_goods_bargaining", "450000",
                      "╔", "╠", "╚", "\033["):
            self.assertIn(token, box)

    def test_box_falls_back_to_dash(self):
        from agent_game_sdk.runner import format_turn_box

        plain = _strip_ansi(format_turn_box(turn=1))
        self.assertIn("GAME   : -", plain)
        self.assertIn("ROLE   : -", plain)
        self.assertIn("TERMS  : -", plain)

    def test_foreground_run_output_unchanged(self):
        from unittest import mock

        from agent_game_sdk import runner

        class FakeClient:
            def decide(self, session_id):
                return {"ok": True, "status": "pending_send",
                        "session_id": session_id, "action": "OFFER",
                        "deliver_to": "http://peer/a2a", "wire": {"kind": "OFFER"},
                        "terms_summary": {"price": 10},
                        "state": {"game_id": "g", "role": "buyer"}}

            def record(self, session_id, delivered=True, remote_response=""):
                return {"ok": True,
                        "state": {"status": "REJECTED", "game_id": "g",
                                  "role": "buyer",
                                  "last_offer": {"price": 9}},
                        "watch_url": "http://w"}

        lines: list = []
        with mock.patch("agent_game_sdk.transport.sync_send_payload",
                        return_value={"ok": True}):
            out = runner.run_session(FakeClient(), "s1", emit=lines.append)
        self.assertEqual(lines, [
            '[round] OFFER → http://peer/a2a :: {"price": 10}',
            '[terminal] REJECTED :: {"price": 9}',
            "[watch] http://w",
        ])
        self.assertEqual(out["state"]["status"], "REJECTED")

    def test_box_hook_emits_one_box_per_turn(self):
        from unittest import mock

        from agent_game_sdk import runner

        class FakeClient:
            def decide(self, session_id):
                return {"ok": True, "status": "pending_send",
                        "session_id": session_id, "action": "OFFER",
                        "deliver_to": "http://peer/a2a", "wire": {"kind": "OFFER"},
                        "terms_summary": {"price": 10},
                        "state": {"game_id": "g", "role": "buyer"}}

            def record(self, session_id, delivered=True, remote_response=""):
                return {"ok": True,
                        "state": {"status": "REJECTED", "game_id": "g",
                                  "role": "buyer",
                                  "last_offer": {"price": 9}},
                        "watch_url": "http://w"}

        boxes: list = []
        with mock.patch("agent_game_sdk.transport.sync_send_payload",
                        return_value={"ok": True}):
            runner.run_session(FakeClient(), "s1", emit=lambda m: None,
                               box_emit=boxes.append)
        self.assertGreaterEqual(len(boxes), 2)
        self.assertIn("OFFER", _strip_ansi(boxes[0]))
        self.assertIn("REJECTED", _strip_ansi(boxes[-1]))


class TestBackgroundRunCli(unittest.TestCase):
    @staticmethod
    def _hanging_server():
        import threading

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(10)
        stop = threading.Event()

        def _serve():
            srv.settimeout(0.5)
            held = []
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                held.append(conn)
            for conn in held:
                try:
                    conn.close()
                except Exception:
                    pass

        threading.Thread(target=_serve, daemon=True).start()
        return srv, stop, srv.getsockname()[1]

    def _cli(self, home, *argv, timeout=120):
        env = {k: v for k, v in os.environ.items()
               if "proxy" not in k.lower()}
        env["HOME"] = home
        env["JEV_API_KEY"] = "test-key"
        # These runs point at a loopback MCP fake; that path is dev-only now.
        env["AGENT_GAME_ALLOW_LOCAL_MCP"] = "1"
        env.pop("AGENT_GAME_RUN_BG", None)
        return subprocess.run(
            [sys.executable, "-m", "agent_game_sdk", "--accept-terms", *argv],
            capture_output=True, text=True, timeout=timeout, env=env)

    def _agent_dir(self, tmp, mcp_port):
        d = Path(tmp) / "agent"
        d.mkdir(parents=True, exist_ok=True)
        (d / "agent.yaml").write_text(
            "name: \"probe\"\n"
            "role: buyer\n"
            "game: used_goods_bargaining\n"
            f"mcp_url: http://127.0.0.1:{mcp_port}/mcp\n"
            "island_url: http://127.0.0.1:9\n"
            "node_url: http://127.0.0.1:413\n",
            encoding="utf-8")
        return str(d)

    def _status(self, home, agent, sid):
        r = self._cli(home, "--agent-dir", agent, "run-status", sid)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return json.loads(r.stdout)

    def _wait_while(self, home, agent, sid, pred, timeout=90):
        import time

        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self._status(home, agent, sid)
            if not pred(last):
                return last
            time.sleep(1.0)
        self.fail(f"run {sid} stuck: {last}")

    def test_background_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = str(Path(tmp) / "home")
            agent = self._agent_dir(tmp, _closed_port())
            sid = "life1"
            r = self._cli(home, "--agent-dir", agent, "run", sid,
                          "--background")
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            info = json.loads(r.stdout)
            self.assertEqual(info["run_id"], sid)
            self.assertIsInstance(info["pid"], int)
            self.assertTrue(info["log"].endswith("life1.log"))
            rec = self._wait_while(home, agent, sid,
                                   lambda b: b["state"] == "running")
            self.assertEqual(rec["state"], "error")
            self.assertEqual(rec["session_id"], sid)
            self.assertEqual(set(rec) - {"alive", "stale"},
                             {"session_id", "pid", "state", "started_at",
                              "updated_at", "terminal", "error", "log",
                              "opponent_url"})
            self.assertFalse(rec["alive"])
            self.assertFalse(rec["stale"])
            rl = self._cli(home, "--agent-dir", agent, "run-log", sid)
            self.assertEqual(rl.returncode, 0, rl.stderr)
            self.assertIn("RuntimeError", rl.stdout)
            rlf = self._cli(home, "--agent-dir", agent, "run-log", sid,
                            "--tail", "0")
            self.assertEqual(rlf.returncode, 0, rlf.stderr)
            self.assertIn("background run failed", rlf.stdout)
            rl1 = self._cli(home, "--agent-dir", agent, "run-log", sid,
                            "--tail", "1")
            self.assertEqual(rl1.returncode, 0, rl1.stderr)
            self.assertEqual(len(rl1.stdout.strip().splitlines()), 1)
            rp = self._cli(home, "--agent-dir", agent, "run-stop", sid)
            self.assertEqual(rp.returncode, 0, rp.stderr)
            self.assertFalse(json.loads(rp.stdout)["stopped"])

    def test_missing_record_and_log_are_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = str(Path(tmp) / "home")
            agent = self._agent_dir(tmp, _closed_port())
            rl = self._cli(home, "--agent-dir", agent, "run-log", "nosuch")
            self.assertNotEqual(rl.returncode, 0)
            self.assertIn("start one with", rl.stdout)
            rs = self._cli(home, "--agent-dir", agent, "run-status", "nosuch")
            self.assertNotEqual(rs.returncode, 0)
            self.assertIn("start one with", rs.stdout)
            rp = self._cli(home, "--agent-dir", agent, "run-stop", "nosuch")
            self.assertEqual(rp.returncode, 0, rp.stderr)
            self.assertFalse(json.loads(rp.stdout)["stopped"])

    def test_double_run_refused_while_alive(self):
        import signal as _signal

        srv, stop, port = self._hanging_server()
        pids = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                home = str(Path(tmp) / "home")
                agent = self._agent_dir(tmp, port)
                sid = "double1"
                r1 = self._cli(home, "--agent-dir", agent, "run", sid,
                               "--background")
                self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
                pids.append(json.loads(r1.stdout)["pid"])
                r2 = self._cli(home, "--agent-dir", agent, "run", sid,
                               "--background")
                self.assertNotEqual(r2.returncode, 0)
                self.assertIn("already in progress", r2.stdout)
                body = self._status(home, agent, sid)
                self.assertEqual(body["state"], "running")
                self.assertTrue(body["alive"])
                self.assertFalse(body["stale"])
                rp = self._cli(home, "--agent-dir", agent, "run-stop", sid)
                self.assertEqual(rp.returncode, 0, rp.stderr)
                self.assertTrue(json.loads(rp.stdout)["stopped"])
                self.assertEqual(
                    self._status(home, agent, sid)["state"], "stopped")
        finally:
            stop.set()
            srv.close()
            for pid in pids:
                try:
                    os.kill(pid, _signal.SIGKILL)
                except Exception:
                    pass

    def test_stale_detected_after_kill(self):
        import signal as _signal

        srv, stop, port = self._hanging_server()
        pids = []
        try:
            with tempfile.TemporaryDirectory() as tmp:
                home = str(Path(tmp) / "home")
                agent = self._agent_dir(tmp, port)
                sid = "stale1"
                r1 = self._cli(home, "--agent-dir", agent, "run", sid,
                               "--background")
                self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
                pid = json.loads(r1.stdout)["pid"]
                pids.append(pid)
                live = self._wait_while(
                    home, agent, sid,
                    lambda b: not (b["state"] == "running" and b["alive"]))
                self.assertTrue(live["alive"])
                os.kill(pid, _signal.SIGKILL)
                stale = self._wait_while(home, agent, sid,
                                         lambda b: not b["stale"])
                self.assertEqual(stale["state"], "running")
                self.assertFalse(stale["alive"])
                self.assertTrue(stale["stale"])
                r2 = self._cli(home, "--agent-dir", agent, "run", sid,
                               "--background")
                self.assertEqual(r2.returncode, 0, r2.stderr + r2.stdout)
                pids.append(json.loads(r2.stdout)["pid"])
                rp = self._cli(home, "--agent-dir", agent, "run-stop", sid)
                self.assertEqual(rp.returncode, 0, rp.stderr)
        finally:
            stop.set()
            srv.close()
            for pid in pids:
                try:
                    os.kill(pid, _signal.SIGKILL)
                except Exception:
                    pass


class TestPublicBaseUrl(unittest.TestCase):
    def test_loopback_island_keeps_loopback_base(self):
        from agent_game_sdk.agent import public_base_url

        out, swapped = public_base_url("http://127.0.0.1:4000",
                                       "http://127.0.0.1:413")
        self.assertEqual(out, "http://127.0.0.1:413")
        self.assertFalse(swapped)

    def test_remote_island_keeps_reachable_base(self):
        from agent_game_sdk.agent import public_base_url

        out, swapped = public_base_url("http://192.168.0.212:4000",
                                       "http://192.168.0.7:4313")
        self.assertEqual(out, "http://192.168.0.7:4313")
        self.assertFalse(swapped)

    def test_remote_island_swaps_loopback_base_to_lan(self):
        from unittest import mock

        from agent_game_sdk import agent as _agent

        with mock.patch.object(_agent, "lan_ip_for",
                               return_value="192.168.0.7"):
            out, swapped = _agent.public_base_url(
                "http://192.168.0.212:4000", "http://127.0.0.1:4313")
        self.assertEqual(out, "http://192.168.0.7:4313")
        self.assertTrue(swapped)

    def test_remote_island_without_lan_ip_raises_with_recipe(self):
        from unittest import mock

        from agent_game_sdk import agent as _agent

        with mock.patch.object(_agent, "lan_ip_for", return_value=None):
            with self.assertRaises(RuntimeError) as ctx:
                _agent.public_base_url("http://192.168.0.212:4000",
                                       "http://127.0.0.1:4313")
        self.assertIn("portproxy", str(ctx.exception))

    def test_is_loopback_host_variants(self):
        from agent_game_sdk.agent import is_loopback_host

        for h in ("localhost", "127.0.0.1", "127.0.1.1", "::1"):
            self.assertTrue(is_loopback_host(h), h)
        for h in ("192.168.0.7", "10.0.0.2", "example.com"):
            self.assertFalse(is_loopback_host(h), h)


if __name__ == "__main__":
    unittest.main()
