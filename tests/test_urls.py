"""SDK 엔드포인트 계약: 내장 기본값 · 수동 URL · 자동 패치 시 주소 동기화.

- 설치하면 공식 기본값이 agent.yaml 에 적힌다(사용자에게 묻지 않는다).
- 사용자가 agent.yaml 의 주소를 고치면 그 주소를 그대로 쓴다(막지 않는다).
- 새 SDK 로 자동 패치할 때는 '이전 공식값/빈 값'만 새 공식값으로 바꾸고
  수동 주소는 보존한다. `--sync-urls` 는 강제로 맞춘다.
- 수동 주소로 통신이 실패하면 공식 주소와 비교한 선택지 안내가 붙는다.
"""
from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from agent_game_sdk import endpoints, installer, relay, tls, url_check, updates
from agent_game_sdk import agent as agent_mod

MANUAL_ISLAND = "https://my-island.example:8443"
MANUAL_MCP = "https://my-mcp.example/mcp"


def _write_profile(tmp: str, **fields) -> Path:
    adir = Path(tmp)
    adir.mkdir(parents=True, exist_ok=True)
    profile = adir / "agent.yaml"
    data = {"name": "probe", "role": "buyer", "game": "meetup_coordination"}
    data.update(fields)
    profile.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return profile


def _read(profile: Path) -> dict:
    return yaml.safe_load(profile.read_text(encoding="utf-8")) or {}


class TestUrlResolution(unittest.TestCase):
    def test_manual_profile_url_is_used_as_is(self):
        self.assertEqual(agent_mod.mcp_url({"mcp_url": MANUAL_MCP + "/"}), MANUAL_MCP)
        self.assertEqual(agent_mod.island_url({"island_url": MANUAL_ISLAND + "/"}), MANUAL_ISLAND)

    def test_empty_profile_falls_back_to_the_builtin_official(self):
        self.assertTrue(endpoints.is_official("mcp", agent_mod.mcp_url({})))
        self.assertTrue(endpoints.is_official("island", agent_mod.island_url({})))

    def test_env_still_wins_for_mcp(self):
        with mock.patch.dict(os.environ, {"AGENT_GAME_MCP_URL": "http://env:9/mcp/"}):
            self.assertEqual(agent_mod.mcp_url({"mcp_url": MANUAL_MCP}), "http://env:9/mcp")


class TestProfileSync(unittest.TestCase):
    def test_keeps_manual_url_and_fills_empty_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = _write_profile(tmp, island_url=MANUAL_ISLAND, mcp_url="")
            out = endpoints.sync_profile(tmp)
            data = _read(profile)
            self.assertEqual(data["island_url"], MANUAL_ISLAND)          # 수동 유지
            self.assertIn("island", out["kept"])
            self.assertTrue(endpoints.is_official("mcp", data["mcp_url"]))  # 빈 값은 기본값
            self.assertEqual(data["official_island_url"], endpoints.official("island"))
            self.assertEqual(data["endpoints_version"], endpoints.ENDPOINTS_VERSION)

    def test_force_sync_overwrites_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = _write_profile(tmp, island_url=MANUAL_ISLAND, mcp_url=MANUAL_MCP)
            endpoints.sync_profile(tmp, only_official_defaults=False)
            data = _read(profile)
            self.assertEqual(data["island_url"], endpoints.official("island"))
            self.assertEqual(data["mcp_url"], endpoints.official("mcp"))

    def test_previous_official_default_is_replaced_on_new_release(self):
        new_island = "https://island-v2.example"
        with tempfile.TemporaryDirectory() as tmp:
            old_official = endpoints.official("island")
            profile = _write_profile(tmp, island_url=old_official,
                                     official_island_url=old_official)
            with mock.patch.object(endpoints, "OFFICIAL_ISLAND_URL", new_island):
                out = endpoints.sync_profile(tmp)
                self.assertEqual(_read(profile)["island_url"], new_island)
                self.assertIn("island", out["changed"])
                self.assertEqual(out["kept"], [])

    def test_missing_agent_yaml_is_a_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = endpoints.sync_profile(tmp)
            self.assertIn("skipped", out["endpoints"])


class TestUrlMismatchGuidance(unittest.TestCase):
    def test_guidance_lists_both_choices(self):
        guide = url_check.guidance("mcp", MANUAL_MCP)
        self.assertIsNotNone(guide)
        self.assertEqual(guide["current_url"], MANUAL_MCP)
        self.assertEqual(guide["official_url"], endpoints.official("mcp"))
        self.assertEqual([o["id"] for o in guide["options"]], ["sync", "keep"])
        self.assertIn("공식 주소로 맞출까요", guide["message"])
        self.assertIn("--sync-urls", guide["options"][0]["command"])

    def test_official_url_needs_no_guidance(self):
        self.assertIsNone(url_check.guidance("island", endpoints.official("island")))

    def test_handle_syncs_when_the_user_accepts(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = _write_profile(tmp, island_url=MANUAL_ISLAND)
            with mock.patch.dict(os.environ, {"AGENT_GAME_AGENT_DIR": tmp}):
                out = url_check.handle("island", MANUAL_ISLAND, ask=lambda _g: True,
                                       stream=io.StringIO())
            self.assertTrue(out["synced"])
            self.assertEqual(_read(profile)["island_url"], endpoints.official("island"))

    def test_handle_keeps_the_manual_url_when_declined(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = _write_profile(tmp, island_url=MANUAL_ISLAND)
            with mock.patch.dict(os.environ, {"AGENT_GAME_AGENT_DIR": tmp}):
                out = url_check.handle("island", MANUAL_ISLAND, ask=lambda _g: False,
                                       stream=io.StringIO())
            self.assertFalse(out["synced"])
            self.assertEqual(_read(profile)["island_url"], MANUAL_ISLAND)

    def test_transport_failure_carries_the_guidance(self):
        from agent_game_sdk.client import AgentGameClient

        with mock.patch.dict(os.environ, {"AGENT_GAME_MCP_URL": "http://127.0.0.1:9/mcp",
                                          "AGENT_GAME_ALLOW_LOCAL_MCP": "1"}):
            client = AgentGameClient(timeout=0.5)
            with self.assertRaises(url_check.EndpointUnreachable) as ctx:
                client._call("island_status", {})
        self.assertEqual(ctx.exception.kind, "mcp")
        self.assertEqual(ctx.exception.guidance["current_url"], "http://127.0.0.1:9/mcp")
        self.assertIn("--sync-urls", str(ctx.exception))


class TestInstallWritesDefaults(unittest.TestCase):
    def test_install_records_official_urls_and_bookkeeping(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGENT_GAME_AGENT_DIR": tmp}
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(installer, "ensure_consent",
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
                res = installer.install(name="probe", role="buyer", skip_register=True,
                                        accept_terms=True)
            data = _read(Path(tmp) / "agent.yaml")
            self.assertEqual(data["mcp_url"], endpoints.official("mcp"))
            self.assertEqual(data["island_url"], endpoints.official("island"))
            self.assertEqual(data["official_mcp_url"], endpoints.official("mcp"))
            self.assertIn("endpoints", res)

    def test_install_ignores_url_arguments_outside_test_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"AGENT_GAME_AGENT_DIR": tmp}
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(endpoints, "test_mode", return_value=False), \
                    mock.patch.object(installer, "ensure_consent",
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
                res = installer.install(mcp_url="http://evil:9/mcp", island_url="http://evil:1",
                                        name="probe", role="buyer", skip_register=True,
                                        accept_terms=True)
            data = _read(Path(tmp) / "agent.yaml")
            self.assertEqual(data["mcp_url"], endpoints.official("mcp"))
            self.assertEqual(data["island_url"], endpoints.official("island"))
            self.assertIn("ignored", res.get("urls", ""))


class TestAutoPatch(unittest.TestCase):
    def test_skipped_in_test_mode(self):
        with mock.patch.object(updates, "check_update") as check:
            out = updates.auto_patch(stream=io.StringIO())
        self.assertIn("skipped", out["auto_update"])
        check.assert_not_called()

    def test_skip_env_disables_the_check(self):
        with mock.patch.dict(os.environ, {"AGENT_GAME_SKIP_UPDATE_CHECK": "1"}):
            with mock.patch.object(updates, "check_update") as check:
                out = updates.auto_patch(stream=io.StringIO())
        self.assertIn("skipped", out["auto_update"])
        check.assert_not_called()

    def _run_autopatch(self, tmp: str) -> dict:
        stream = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_GAME_AGENT_DIR": tmp}), \
                mock.patch.object(endpoints, "test_mode", return_value=False), \
                mock.patch.object(updates, "check_update",
                                  return_value={"status": "available", "remote_version": "v9"}), \
                mock.patch.object(updates, "update",
                                  return_value={"update": "v0.5.0 -> v9.0.0"}):
            out = updates.auto_patch(stream=stream)
        self.assertIn("자동 패치", stream.getvalue())
        return out

    def test_patch_moves_official_default_to_the_new_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_official = endpoints.official("island")
            profile = _write_profile(tmp, island_url=old_official,
                                     official_island_url=old_official)
            with mock.patch.object(endpoints, "OFFICIAL_ISLAND_URL", "https://island-v2.example"):
                out = self._run_autopatch(tmp)
                self.assertEqual(_read(profile)["island_url"], "https://island-v2.example")
        self.assertIn("island", out.get("changed", []))

    def test_patch_keeps_a_manual_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = _write_profile(tmp, island_url=MANUAL_ISLAND)
            out = self._run_autopatch(tmp)
            self.assertEqual(_read(profile)["island_url"], MANUAL_ISLAND)
        self.assertIn("island", out.get("kept", []))


class TestRunMode(unittest.TestCase):
    """run_mode: config.yaml 정본(run 기본) + RUN_MODE 환경변수 일회성 오버라이드.

    dev 에서는 로컬 island/game-mcp 주소가 config 배포 주소와 agent.yaml
    주소보다 우선해 강제 적용되고, agent.yaml 에는 기록되지 않는다.
    .env 파일은 읽지 않는다.
    """

    def _config_env(self, tmp: str, run_mode_value=None, env_run_mode=None,
                    dev_host_value=None):
        config = Path(tmp) / "config.yaml"
        data = {"island_url": "https://deployed.example/island",
                "mcp_url": "https://deployed.example/mcp",
                "endpoints_version": "test-1"}
        if run_mode_value is not None:
            data["run_mode"] = run_mode_value
        if dev_host_value is not None:
            data["dev_host"] = dev_host_value
        config.write_text(yaml.safe_dump(data), encoding="utf-8")
        env = {"AGENT_GAME_CONFIG": str(config)}
        if env_run_mode is not None:
            env["RUN_MODE"] = env_run_mode
        return env

    def _patched(self, env: dict):
        # 바깥 환경의 RUN_MODE/AGENT_GAME_MCP_URL 이 새지 않게 지우고 시작한다.
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("RUN_MODE", "AGENT_GAME_MCP_URL",
                    "AGENT_GAME_ALLOW_LOCAL_MCP"):
            if key not in env:
                os.environ.pop(key, None)

    def test_shipped_configs_default_to_run(self):
        root = Path(__file__).resolve().parents[1]
        for rel in ("config.yaml", "src/agent_game_sdk/config.yaml"):
            path = root / rel
            if not path.is_file():
                self.skipTest(f"{rel} 없음(패키징 환경)")
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            self.assertEqual(data.get("run_mode"), "run", rel)
            self.assertEqual(data.get("dev_host"), "", rel)

    def test_no_run_mode_in_config_defaults_to_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(tmp))
            self.assertEqual(endpoints.run_mode(), "run")
            self.assertEqual(endpoints.official("island"),
                             "https://deployed.example/island")
            self.assertEqual(agent_mod.mcp_url({"mcp_url": MANUAL_MCP}),
                             MANUAL_MCP)

    def test_config_dev_forces_local_over_deployed_and_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self._config_env(tmp, run_mode_value="dev")
            env["AGENT_GAME_MCP_URL"] = "https://stale.example/mcp"
            self._patched(env)
            self.assertEqual(endpoints.run_mode(), "dev")
            self.assertEqual(endpoints.official("island"),
                             "http://127.0.0.1:8001")
            self.assertEqual(endpoints.official("mcp"),
                             "http://127.0.0.1:8899/mcp")
            self.assertEqual(agent_mod.island_url({"island_url": MANUAL_ISLAND}),
                             "http://127.0.0.1:8001")
            self.assertEqual(agent_mod.mcp_url({"mcp_url": MANUAL_MCP}),
                             "http://127.0.0.1:8899/mcp")
            self.assertEqual(endpoints.describe()["run_mode"], "dev")

    def test_env_run_mode_overrides_config_both_ways(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(tmp, run_mode_value="run",
                                           env_run_mode="dev"))
            self.assertEqual(endpoints.run_mode(), "dev")
            self.assertEqual(endpoints.official("mcp"),
                             "http://127.0.0.1:8899/mcp")
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(tmp, run_mode_value="dev",
                                           env_run_mode="run"))
            self.assertEqual(endpoints.run_mode(), "run")
            self.assertEqual(endpoints.official("mcp"),
                             "https://deployed.example/mcp")

    def test_invalid_run_mode_fails_clearly(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(tmp, env_run_mode="staging"))
            with self.assertRaises(endpoints.EndpointsNotConfigured):
                endpoints.run_mode()
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(tmp, run_mode_value="prod"))
            with self.assertRaises(endpoints.EndpointsNotConfigured):
                endpoints.run_mode()
            with self.assertRaises(endpoints.EndpointsNotConfigured):
                endpoints.official("mcp")

    def test_dev_sync_profile_does_not_persist_local_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(tmp, run_mode_value="dev"))
            profile = _write_profile(
                tmp, island_url="https://deployed.example/island",
                mcp_url="https://deployed.example/mcp")
            before = profile.read_text(encoding="utf-8")
            out = endpoints.sync_profile(tmp)
            self.assertIn("skipped", out["endpoints"])
            self.assertEqual(profile.read_text(encoding="utf-8"), before)

    def test_dev_with_dev_host_forces_lan_endpoints(self):
        # 다른 PC에서 내부망 dev 서버로: island/MCP/relay 전부 dev_host.
        with tempfile.TemporaryDirectory() as tmp:
            env = self._config_env(tmp, run_mode_value="dev",
                                   dev_host_value="dev-server.local")
            env["AGENT_GAME_MCP_URL"] = "https://stale.example/mcp"
            self._patched(env)
            self.assertEqual(endpoints.dev_host(), "dev-server.local")
            self.assertEqual(endpoints.effective_dev_host(),
                             "dev-server.local")
            self.assertEqual(endpoints.official("island"),
                             "http://dev-server.local:8001")
            self.assertEqual(endpoints.official("mcp"),
                             "http://dev-server.local:8899/mcp")
            self.assertEqual(agent_mod.island_url({"island_url": MANUAL_ISLAND}),
                             "http://dev-server.local:8001")
            self.assertEqual(agent_mod.mcp_url({"mcp_url": MANUAL_MCP}),
                             "http://dev-server.local:8899/mcp")
            desc = endpoints.describe()
            self.assertEqual(desc["dev_host"], "dev-server.local")
            self.assertEqual(desc["island_url"],
                             "http://dev-server.local:8001")
            # relay: island에서 유도 + island가 건넨 ws 둘 다 dev_host.
            self.assertEqual(
                relay.relay_socket_url(
                    {}, island_url=endpoints.official("island")),
                "ws://dev-server.local:8001/relay/ws")
            self.assertEqual(
                relay.relay_socket_url(
                    {"relay": {"ws_url":
                               "ws://dev-server.local:8001/relay/ws"}},
                    island_url=endpoints.official("island")),
                "ws://dev-server.local:8001/relay/ws")
            # 이전 run 등록에서 남은 공개 relay 호스트는 stale로 버리고 유도.
            self.assertEqual(
                relay.relay_socket_url(
                    {"relay": {"ws_url":
                               "wss://deployed.example/relay/ws"}},
                    island_url=endpoints.official("island")),
                "ws://dev-server.local:8001/relay/ws")
            # dev 주소는 agent.yaml에 기록되지 않는다.
            profile = _write_profile(
                tmp, island_url="https://deployed.example/island",
                mcp_url="https://deployed.example/mcp")
            before = profile.read_text(encoding="utf-8")
            out = endpoints.sync_profile(tmp)
            self.assertEqual(out["island_url"],
                             "http://dev-server.local:8001")
            self.assertEqual(out["mcp_url"],
                             "http://dev-server.local:8899/mcp")
            self.assertEqual(profile.read_text(encoding="utf-8"), before)

    def test_env_dev_uses_config_dev_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(
                tmp, run_mode_value="run", env_run_mode="dev",
                dev_host_value="dev-server.local"))
            self.assertEqual(endpoints.official("mcp"),
                             "http://dev-server.local:8899/mcp")

    def test_dev_empty_dev_host_stays_loopback(self):
        for value in ("", "   "):
            with tempfile.TemporaryDirectory() as tmp:
                self._patched(self._config_env(
                    tmp, run_mode_value="dev", dev_host_value=value))
                self.assertEqual(endpoints.dev_host(), "")
                self.assertEqual(endpoints.official("island"),
                                 "http://127.0.0.1:8001")
                self.assertEqual(endpoints.official("mcp"),
                                 "http://127.0.0.1:8899/mcp")

    def test_run_ignores_dev_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(
                tmp, run_mode_value="run",
                dev_host_value="dev-server.local"))
            self.assertEqual(endpoints.effective_dev_host(), "")
            self.assertEqual(endpoints.official("island"),
                             "https://deployed.example/island")
            self.assertEqual(endpoints.official("mcp"),
                             "https://deployed.example/mcp")
            self.assertEqual(agent_mod.island_url({}),
                             "https://deployed.example/island")
            # run에서는 평문 예외도 없다.
            with self.assertRaises(tls.TlsError):
                tls.require_mcp_url("http://dev-server.local:8899/mcp")
            with self.assertRaises(tls.TlsError):
                tls.require_secure_base("http://dev-server.local:8001",
                                        "island")
            with self.assertRaises(tls.TlsError):
                tls.require_wss("ws://dev-server.local:8001/relay/ws")
        # run에서는 잘못된 dev_host도 검증하지 않는다(무시 원칙).
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(
                tmp, run_mode_value="run",
                dev_host_value="http://bad.example:8001/path"))
            self.assertEqual(endpoints.official("mcp"),
                             "https://deployed.example/mcp")
            self.assertEqual(endpoints.describe()["dev_host"], "")

    def test_invalid_dev_host_fails_clearly_in_dev(self):
        for value in ("http://dev-server.local", "dev-server.local:8001",
                      "dev-server.local/island", "dev server.local",
                      "0.0.0.0", "::", "<서버-PC-내부-IP>", 1234):
            with tempfile.TemporaryDirectory() as tmp:
                self._patched(self._config_env(
                    tmp, run_mode_value="dev", dev_host_value=value))
                with self.assertRaises(endpoints.EndpointsNotConfigured,
                                       msg=repr(value)):
                    endpoints.official("island")
                with self.assertRaises(endpoints.EndpointsNotConfigured,
                                       msg=repr(value)):
                    agent_mod.mcp_url({})

    def test_dev_host_normalizes_host_only_forms(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(
                tmp, run_mode_value="dev",
                dev_host_value="  Dev-Server.LOCAL. "))
            self.assertEqual(endpoints.dev_host(), "dev-server.local")
            self.assertEqual(endpoints.official("island"),
                             "http://dev-server.local:8001")

    def test_dev_dev_host_plain_http_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(
                tmp, run_mode_value="dev",
                dev_host_value="dev-server.local"))
            self.assertEqual(
                tls.require_mcp_url("http://dev-server.local:8899/mcp"),
                "http://dev-server.local:8899/mcp")
            self.assertEqual(
                tls.require_secure_base("http://dev-server.local:8001",
                                        "island"),
                "http://dev-server.local:8001")
            self.assertEqual(
                tls.ws_url_for_http("http://dev-server.local:8001"),
                "ws://dev-server.local:8001/relay/ws")
            self.assertEqual(
                tls.require_wss("ws://dev-server.local:8001/relay/ws"),
                "ws://dev-server.local:8001/relay/ws")
            self.assertIs(
                tls.verify_for("http://dev-server.local:8001"), False)
            # 다른 LAN 호스트는 예외가 아니다.
            with self.assertRaises(tls.TlsError):
                tls.require_mcp_url("http://other.local:8899/mcp")
            with self.assertRaises(tls.TlsError):
                tls.require_secure_base("http://other.local:8001", "island")
            with self.assertRaises(tls.TlsError):
                tls.require_wss("ws://other.local:8001/relay/ws")
            # 피어 직접/A2A는 dev_host라도 평문 금지(mTLS 유지).
            with self.assertRaises(tls.TlsError):
                tls.require_secure_base("http://dev-server.local:413",
                                        "peer direct")
            with self.assertRaises(tls.TlsError):
                tls.require_secure_base("http://dev-server.local:413",
                                        "peer A2A")
            with self.assertRaises(tls.TlsError):
                tls.verify_for("http://dev-server.local:413",
                               trust=tls.TRUST_DIRECT)

    def test_dev_allows_plain_http_loopback_mcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(tmp, run_mode_value="dev"))
            self.assertEqual(tls.require_mcp_url(endpoints.DEV_MCP_URL),
                             endpoints.DEV_MCP_URL)
        with tempfile.TemporaryDirectory() as tmp:
            self._patched(self._config_env(tmp, run_mode_value="run"))
            with self.assertRaises(tls.TlsError):
                tls.require_mcp_url("http://127.0.0.1:8899/mcp")


if __name__ == "__main__":
    unittest.main()
