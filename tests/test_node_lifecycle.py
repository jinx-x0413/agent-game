"""Node lifecycle: current-IP node_url, idle shutdown, zombie polling.

Regression context (2026-12-13): a persisted LAN IP was re-registered
verbatim after a network change (current IP never re-detected), and
every HTTP request — including island's periodic card/status polling —
reset the idle timer, so a node whose agent host had closed stayed
alive forever heartbeating island. Polling must not count as activity.
"""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_game_sdk import agent as agent_mod
from agent_game_sdk import node as node_mod

ISLAND = "https://island.example/island"


class TestCurrentIp(unittest.TestCase):
    def test_private_lan_host(self):
        self.assertTrue(agent_mod.is_private_lan_host("192.168.0.5"))
        self.assertTrue(agent_mod.is_private_lan_host("10.0.0.2"))
        self.assertTrue(agent_mod.is_private_lan_host("172.16.1.1"))
        self.assertFalse(agent_mod.is_private_lan_host("8.8.8.8"))
        self.assertFalse(agent_mod.is_private_lan_host("example.com"))
        self.assertFalse(agent_mod.is_private_lan_host("127.0.0.1"))

    def test_stale_private_ip_refreshed_to_current(self):
        with mock.patch.object(agent_mod, "lan_ip_for",
                               return_value="192.168.1.42"):
            url, changed = agent_mod.current_node_url(
                ISLAND, "https://192.168.0.9:413", https=True)
        self.assertEqual(url, "https://192.168.1.42:413")
        self.assertTrue(changed)

    def test_loopback_swapped_to_current(self):
        with mock.patch.object(agent_mod, "lan_ip_for",
                               return_value="10.0.0.7"):
            url, changed = agent_mod.current_node_url(
                ISLAND, "http://127.0.0.1:413", https=True)
        self.assertEqual(url, "https://10.0.0.7:413")
        self.assertTrue(changed)

    def test_current_ip_unchanged(self):
        with mock.patch.object(agent_mod, "lan_ip_for",
                               return_value="192.168.1.42"):
            url, changed = agent_mod.current_node_url(
                ISLAND, "https://192.168.1.42:413", https=True)
        self.assertEqual(url, "https://192.168.1.42:413")
        self.assertFalse(changed)

    def test_public_and_domain_never_rewritten(self):
        with mock.patch.object(agent_mod, "lan_ip_for",
                               return_value="192.168.1.42") as lan:
            for base in ("https://203.0.113.9:413",
                         "https://node.example.com:413"):
                url, changed = agent_mod.current_node_url(
                    ISLAND, base, https=True)
                self.assertEqual(url, base)
                self.assertFalse(changed)
            lan.assert_not_called()

    def test_direct_candidates_current_ip_first(self):
        prof = {"node_url": "https://192.168.0.9:413"}
        with mock.patch.object(agent_mod, "lan_ip_for",
                               return_value="192.168.1.42"):
            cands = agent_mod.direct_candidates(
                prof, 0, https=True, island=ISLAND)
        self.assertEqual(cands[0], "https://192.168.1.42:413")
        self.assertIn("https://192.168.0.9:413", cands)


class TestActivityClassification(unittest.TestCase):
    def test_polling_is_not_activity(self):
        for method, path in [
                ("GET", "/.well-known/agent-card.json"),
                ("GET", "/node/status"), ("GET", "/node/health"),
                ("GET", "/node/relay"),
                ("GET", "/api/agent-game/match-session/abc"),
                ("GET", "/a2a"), ("POST", "/node/health")]:
            self.assertFalse(node_mod._is_activity(method, path),
                             f"{method} {path}")

    def test_real_events_are_activity(self):
        self.assertTrue(node_mod._is_activity("POST", "/a2a"))
        self.assertTrue(node_mod._is_activity("GET", "/node/touch"))


class TestPollingDoesNotPreventIdleExit(unittest.TestCase):
    def test_polling_requests_do_not_touch(self):
        from fastapi.testclient import TestClient
        with tempfile.TemporaryDirectory() as td:
            app = node_mod.create_node_app(td, 4413)
            node_mod._RUNTIME["last_active"] = time.monotonic() - 10000
            before = node_mod._RUNTIME["last_active"]
            with TestClient(app) as client:
                for _ in range(5):  # island-style periodic polling
                    self.assertEqual(
                        client.get("/node/health").status_code, 200)
                    self.assertEqual(
                        client.get("/node/status").status_code, 200)
            self.assertEqual(node_mod._RUNTIME["last_active"], before)

    def test_idle_loop_exits_despite_polling(self):
        # last_active long past TTL; polling (above) never refreshes it,
        # heartbeat/relay keepalive never _touch — idle loop must fire.
        node_mod._RUNTIME["last_active"] = time.monotonic() - 10000
        node_mod._RUNTIME["inflight"] = 0
        calls = []
        with mock.patch.dict(os.environ, {"NODE_IDLE_TTL": "0.2",
                                          "NODE_HEARTBEAT_GRACE": "0"}), \
                mock.patch.object(node_mod, "_busy", return_value=False), \
                mock.patch.object(node_mod, "_shutdown",
                                  side_effect=lambda *a: calls.append(a)):
            asyncio.run(asyncio.wait_for(
                node_mod._idle_loop(None, 4413), timeout=5))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "idle-ttl")

    def test_idle_ttl_agent_yaml_override(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "agent.yaml").write_text(
                "name: t\nnode_idle_ttl: 600\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("NODE_IDLE_TTL", None)
                self.assertEqual(node_mod.idle_ttl(td), 600.0)
            with mock.patch.dict(os.environ, {"NODE_IDLE_TTL": "60"}):
                self.assertEqual(node_mod.idle_ttl(td), 60.0)


class TestZombieCleanup(unittest.TestCase):
    def test_stale_pid_files_cleaned_live_kept(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td)
            with mock.patch.object(node_mod, "CONFIG_DIR", cfg), \
                    mock.patch.object(node_mod, "PID_FILE",
                                      cfg / "node.pid"):
                (cfg / "node-4413.pid").write_text("999999")
                cleaned = node_mod.clean_stale_pid_files(4413)
                self.assertEqual(cleaned, [999999])
                self.assertFalse((cfg / "node-4413.pid").exists())
                (cfg / "node-4413.pid").write_text(str(os.getpid()))
                self.assertEqual(node_mod.clean_stale_pid_files(4413), [])
                self.assertTrue((cfg / "node-4413.pid").exists())


if __name__ == "__main__":
    unittest.main()
