"""Remote-MCP pins: the SDK installs/starts no MCP server, and refuses to
run without a remote https address. Nothing here touches the network."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


class TestRemoteMcpOnly(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = mock.patch.dict(os.environ, {
            "HOME": str(self.tmp),
            "AGENT_GAME_AGENT_DIR": str(self.tmp / "agent"),
            "AGENT_GAME_MCP_URL": "",
        }, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for key in ("AGENT_GAME_MCP_URL", "AGENT_GAME_ALLOW_LOCAL_MCP"):
            os.environ.pop(key, None)

    def test_install_without_mcp_url_records_the_builtin_default(self):
        """설치는 주소를 묻지 않는다: 내장 공식 https 주소를 agent.yaml 에 적는다."""
        from agent_game_sdk import endpoints, installer

        with mock.patch.object(installer, "ensure_consent",
                               return_value={"ok": True, "text": "ok"}), \
             mock.patch.object(installer, "_mcp_reachable", return_value=False), \
             mock.patch.object(installer, "_ensure_cli_link", return_value="ok"), \
             mock.patch("agent_game_sdk.node.node_status",
                        return_value={"running": True, "port": 413}), \
             mock.patch("agent_game_sdk.agent.key_status",
                        return_value={"jev_present": False, "llm_present": False,
                                      "jev_source": "missing", "llm_source": "missing",
                                      "satisfied": False}), \
             mock.patch.object(installer, "_load_receipt", return_value={"targets": {}}), \
             mock.patch.object(installer, "_save_receipt", return_value=None):
            res = installer.install(accept_terms=True, skip_register=True)
        self.assertFalse(str(res.get("mcp_url", "")).startswith("FAILED"), res)
        self.assertTrue(endpoints.is_official("mcp", res["mcp_url"]))
        self.assertTrue((self.tmp / "agent" / "agent.yaml").exists())

    def test_install_refuses_plain_http(self):
        from agent_game_sdk import installer
        res = installer.install(accept_terms=True, mcp_url="http://192.0.2.50:8899/mcp")
        self.assertTrue(res["mcp_url"].startswith("FAILED"))
        self.assertIn("https", res["mcp_url"])

    def test_install_refuses_loopback_http_without_the_dev_flag(self):
        from agent_game_sdk import installer
        res = installer.install(accept_terms=True,
                                mcp_url="http://127.0.0.1:8899/mcp")
        self.assertTrue(res["mcp_url"].startswith("FAILED"))
        self.assertIn("AGENT_GAME_ALLOW_LOCAL_MCP", res["mcp_url"])

    def test_no_local_mcp_is_started_on_any_path(self):
        """MCP 는 언제나 원격 https 주소다(로컬 기동·루프백 폴백 없음)."""
        from agent_game_sdk import endpoints, installer

        with mock.patch.object(installer, "ensure_consent",
                               return_value={"ok": True, "text": "ok"}), \
             mock.patch.object(installer, "_mcp_reachable", return_value=False), \
             mock.patch.object(installer, "_ensure_cli_link", return_value="ok"), \
             mock.patch("agent_game_sdk.node.node_status",
                        return_value={"running": True, "port": 413}), \
             mock.patch("agent_game_sdk.agent.key_status",
                        return_value={"jev_present": False, "llm_present": False,
                                      "jev_source": "missing", "llm_source": "missing",
                                      "satisfied": False}), \
             mock.patch.object(installer, "_load_receipt", return_value={"targets": {}}), \
             mock.patch.object(installer, "_save_receipt", return_value=None):
            res = installer.install(accept_terms=True, mcp_url="", skip_register=True)
        self.assertTrue(res["mcp_url"].startswith("https://"), res["mcp_url"])
        self.assertNotIn("127.0.0.1", res["mcp_url"])
        self.assertTrue(endpoints.is_official("mcp", res["mcp_url"]))

    def test_client_uses_builtin_when_address_is_missing_and_refuses_plain(self):
        from agent_game_sdk import endpoints, tls
        from agent_game_sdk.client import AgentGameClient
        # 빈 주소 → 내장 공식 https 기본값(더는 거부하지 않는다)
        self.assertTrue(endpoints.is_official("mcp", AgentGameClient(mcp_url="").url))
        with self.assertRaises(tls.TlsError):
            AgentGameClient(mcp_url="http://127.0.0.1:8899/mcp")
        with self.assertRaises(tls.TlsError):
            AgentGameClient(mcp_url="http://mcp.example/mcp")

    def test_dev_flag_allows_a_loopback_fake(self):
        from agent_game_sdk import tls
        from agent_game_sdk.client import AgentGameClient
        tls._WARNED_LOCAL_MCP = False  # the warning is once per process
        with mock.patch.dict(os.environ, {"AGENT_GAME_ALLOW_LOCAL_MCP": "1"}):
            with self.assertLogs("agent_game_sdk.tls", level="WARNING"):
                c = AgentGameClient(mcp_url="http://127.0.0.1:9/mcp")
        self.assertEqual(c.url, "http://127.0.0.1:9/mcp")

    def test_status_reports_the_remote_address_and_tls(self):
        import subprocess, sys
        env = dict(os.environ, HOME=str(self.tmp),
                   AGENT_GAME_AGENT_DIR=str(self.tmp / "agent"))
        env.pop("AGENT_GAME_ALLOW_LOCAL_MCP", None)
        r = subprocess.run([sys.executable, "-m", "agent_game_sdk", "status"],
                           capture_output=True, text=True, timeout=60, env=env)
        out = json.loads(r.stdout)
        from agent_game_sdk import endpoints

        self.assertEqual(out["mcp"]["url"], endpoints.official("mcp"))
        self.assertTrue(out["endpoints"]["mcp_is_official"])
        self.assertEqual(out["endpoints"]["official_mcp_url"], endpoints.official("mcp"))

    def test_skill_doc_has_no_local_mcp_start(self):
        text = (ROOT / "src/agent_game_sdk/skill/SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("start YOUR\n   MCP server", text)
        self.assertIn("never local", text)
        self.assertIn("never run a", text)
        self.assertIn("local MCP server", text)


if __name__ == "__main__":
    unittest.main()
