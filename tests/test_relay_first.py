"""Relay-first A2A: session starts on relay, direct is a probed upgrade,
direct failure falls back to relay with the same message_id, and
registration/card addressing never requires a public address."""
import asyncio
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_game_sdk import agent as agent_mod
from agent_game_sdk import endpoints as endpoints_mod
from agent_game_sdk import installer as installer_mod
from agent_game_sdk import island as island_mod
from agent_game_sdk import node as node_mod
from agent_game_sdk import relay as relay_mod
from agent_game_sdk import routes, runner, runs

RELAY = "https://island.example/island/relay/agent-1"
DIRECT = "https://192.168.0.9:413"


def ok_probe(url, timeout):
    return True, "card ok"


def bad_probe(url, timeout):
    return False, "ConnectTimeout"


class TestPeerAddresses(unittest.TestCase):
    def test_relay_and_direct_fields(self):
        addrs = routes.peer_addresses({
            "opponent_relay_base_url": RELAY,
            "opponent_direct_base_url": DIRECT,
            "opponent_base_url": "https://10.0.0.2:413",
        })
        self.assertEqual(addrs["relay_base_url"], RELAY)
        self.assertEqual(addrs["direct_candidates"],
                         [DIRECT, "https://10.0.0.2:413"])

    def test_legacy_relay_shaped_is_relay_not_direct(self):
        addrs = routes.peer_addresses({"opponent_base_url": RELAY + "/a2a"})
        self.assertEqual(addrs["relay_base_url"], RELAY)
        self.assertEqual(addrs["direct_candidates"], [])

    def test_candidate_lists_and_card_interfaces(self):
        addrs = routes.peer_addresses({
            "opponent_direct_candidates": [{"url": DIRECT + "/a2a"}],
            "supportedInterfaces": [
                {"url": RELAY + "/a2a", "protocolBinding": "JSONRPC"},
                {"url": "https://peer.example:413/a2a",
                 "protocolBinding": "JSONRPC"},
            ],
        })
        self.assertEqual(addrs["relay_base_url"], RELAY)
        # Public-FQDN interface is dropped: direct is LAN-only.
        self.assertEqual(addrs["direct_candidates"], [DIRECT])

    def test_choose_is_relay_first_and_never_probes(self):
        def explode(url, timeout):
            raise AssertionError("choose() must not probe inline")

        decision = routes.choose(DIRECT, RELAY, probe=explode)
        self.assertEqual(decision["path"], "relay")
        self.assertEqual(decision["base_url"], RELAY)
        self.assertEqual(decision["direct_candidates"], [DIRECT])
        self.assertFalse(decision["probed"])

    def test_probe_timeout_clamped_to_cheap_budget(self):
        self.assertEqual(routes.clamp_probe_timeout(10), 0.8)
        self.assertEqual(routes.clamp_probe_timeout(0.01), 0.3)
        self.assertEqual(routes.clamp_probe_timeout(None), 0.6)


class TestRelayFirstRoute(unittest.TestCase):
    def test_starts_on_relay_upgrades_after_background_probe(self):
        gate = threading.Event()

        def slow_probe(url, timeout):
            gate.wait(2)
            return True, "card ok"

        route = routes.RelayFirstRoute(RELAY, [DIRECT], probe=slow_probe)
        sent = []

        def send_fn(url, payload, context_id, timeout=0, message_id=None):
            sent.append(url)
            return {"ok": True}

        # First message goes over relay without waiting for the probe.
        route.send({"n": 1}, "ctx", send_fn)
        self.assertEqual(sent, [RELAY])
        gate.set()
        self.assertEqual(route.wait_probe(2), "ok")
        route.send({"n": 2}, "ctx", send_fn)
        self.assertEqual(sent, [RELAY, DIRECT])  # upgraded, same session
        self.assertEqual(route.current_path, "direct")
        self.assertEqual(route.relay_base_url, RELAY)  # fallback kept

    def test_probe_failure_stays_on_relay(self):
        route = routes.RelayFirstRoute(RELAY, [DIRECT], probe=bad_probe)
        sent = []
        route.start_probe()
        self.assertEqual(route.wait_probe(2), "failed")
        route.send({}, "ctx",
                   lambda url, p, c, timeout=0, message_id=None:
                   sent.append(url) or {"ok": True})
        self.assertEqual(sent, [RELAY])

    def test_direct_failure_retries_same_message_via_relay(self):
        route = routes.RelayFirstRoute(RELAY, [DIRECT], probe=ok_probe)
        route.start_probe()
        route.wait_probe(2)
        calls = []

        def send_fn(url, payload, context_id, timeout=0, message_id=None):
            calls.append((url, message_id))
            if url == DIRECT:
                raise ConnectionError("direct died mid-session")
            return {"ok": True, "via": url}

        reply = route.send({"offer": 1}, "ctx", send_fn)
        self.assertEqual(reply["via"], RELAY)          # no message lost
        self.assertEqual(calls[0][1], calls[1][1])    # same message_id
        self.assertEqual(route.current_path, "relay")  # session survives
        # Direct is not retried again after it failed.
        calls.clear()
        route.send({"offer": 2}, "ctx", send_fn)
        self.assertEqual([c[0] for c in calls], [RELAY])

    def test_relay_failure_before_probe_then_direct_next_send(self):
        # Relay is the only known path until the probe lands: a relay
        # failure surfaces (runner rolls back + retries), and once the
        # probe succeeds the same session continues via direct.
        gate = threading.Event()

        def slow_probe(url, timeout):
            gate.wait(2)
            return True, "card ok"

        route = routes.RelayFirstRoute(RELAY, [DIRECT], probe=slow_probe)
        route.start_probe()

        def send_fn(url, payload, context_id, timeout=0, message_id=None):
            if url == RELAY:
                raise ConnectionError("relay hiccup")
            return {"ok": True, "via": url}

        with self.assertRaises(RuntimeError):
            route.send({}, "ctx", send_fn)
        gate.set()
        route.wait_probe(2)
        reply = route.send({}, "ctx", send_fn)
        self.assertEqual(reply["via"], DIRECT)

    def test_direct_only_legacy_and_no_path(self):
        route = routes.RelayFirstRoute("", [DIRECT], probe=bad_probe)
        sent = []
        route.send({}, "ctx",
                   lambda url, p, c, timeout=0, message_id=None:
                   sent.append(url) or {"ok": True})
        self.assertEqual(sent, [DIRECT])
        with self.assertRaises(RuntimeError):
            routes.RelayFirstRoute("", []).send(
                {}, "ctx", lambda *a, **k: {"ok": True})

    def test_all_paths_fail_raises_with_both_errors(self):
        route = routes.RelayFirstRoute(RELAY, [DIRECT], probe=ok_probe)
        route.start_probe()
        route.wait_probe(2)

        def send_fn(url, payload, context_id, timeout=0, message_id=None):
            raise ConnectionError(f"down: {url}")

        with self.assertRaises(RuntimeError) as ctx:
            route.send({}, "ctx", send_fn)
        self.assertIn("direct", str(ctx.exception))
        self.assertIn("relay", str(ctx.exception))


class TestAddressing(unittest.TestCase):
    def test_public_base_url_verbatim_no_port_append(self):
        prof = {"node_url": "http://127.0.0.1:413",
                "public_base_url": "https://abc.ngrok-free.app"}
        base, port, from_public = agent_mod.registration_base(
            prof, 0, https=True)
        self.assertEqual(base, "https://abc.ngrok-free.app")  # not :413
        self.assertTrue(from_public)
        self.assertEqual(port, 413)

    def test_effective_node_url_port_in_netloc_only(self):
        base, port = agent_mod.effective_node_url(
            {"node_url": "http://127.0.0.1:413/prefix"}, 500)
        self.assertEqual(base, "http://127.0.0.1:500/prefix")
        self.assertEqual(port, 500)

    def test_relay_base_url_derivation(self):
        prof = {"island_id": "agent-1",
                "island_url": "https://host.example/island",
                "relay_ws_url": "wss://host.example/island/relay/ws"}
        self.assertEqual(agent_mod.relay_base_url(prof),
                         "https://host.example/island/relay/agent-1")
        # Explicit base on the island host wins over derivation.
        prof["relay_base_url"] = "https://host.example/relay/agent-1"
        self.assertEqual(agent_mod.relay_base_url(prof),
                         "https://host.example/relay/agent-1")
        self.assertEqual(agent_mod.relay_base_url({}), "")

    def test_direct_candidates_public_first_verbatim(self):
        prof = {"node_url": "http://127.0.0.1:413",
                "public_base_url": "https://abc.ngrok-free.app"}
        cands = agent_mod.direct_candidates(prof, 0, https=True)
        self.assertEqual(cands[0], "https://abc.ngrok-free.app")
        self.assertNotIn("https://abc.ngrok-free.app:413", cands)

    def test_card_relay_default_direct_candidates(self):
        prof = {"name": "n", "role": "buyer", "dir": "/nonexistent",
                "island_id": "agent-1",
                "island_url": "https://island.example/island",
                "node_url": "http://127.0.0.1:413",
                "public_base_url": "https://abc.ngrok-free.app"}
        card = {"supportedInterfaces": [
            {"url": "http://127.0.0.1:413/a2a",
             "protocolBinding": "JSONRPC"}],
            "capabilities": {"extensions": [{"params": {}}]}}
        out = node_mod.personalize_card(card, prof, 413)
        urls = [i["url"] for i in out["supportedInterfaces"]]
        self.assertEqual(
            urls[0], "https://island.example/island/relay/agent-1/a2a")
        self.assertIn("https://abc.ngrok-free.app/a2a", urls)
        self.assertNotIn("https://abc.ngrok-free.app:413/a2a", urls)


class _FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class TestRegisterPayload(unittest.TestCase):
    def _register(self, response, **kwargs):
        captured = {}

        class FakeClient:
            def post(self, url, json=None, **kw):
                captured["url"] = url
                captured["json"] = json
                return response

        with mock.patch.object(island_mod._hc, "sync_client",
                               return_value=FakeClient()):
            try:
                data = island_mod.register(
                    "https://island.example/island",
                    kwargs.pop("base_url", "http://127.0.0.1:413"),
                    "n", "buyer", **kwargs)
                return data, captured, None
            except Exception as exc:  # noqa: BLE001 - asserted by caller
                return None, captured, exc

    def test_relay_first_payload_with_candidates(self):
        data, captured, exc = self._register(
            _FakeResponse(200, {"ok": True, "agent_id": "a",
                                "secret": "s"}),
            direct_candidates=["http://127.0.0.1:413", DIRECT])
        self.assertIsNone(exc)
        payload = captured["json"]
        self.assertTrue(payload["relay_first"])
        self.assertEqual(payload["reachability"], "relay")
        self.assertEqual(payload["direct_candidates"],
                         ["http://127.0.0.1:413", DIRECT])

    def test_registration_without_any_public_address(self):
        data, captured, exc = self._register(
            _FakeResponse(200, {"ok": True, "agent_id": "a",
                                "secret": "s"}),
            base_url="")
        self.assertIsNone(exc)
        self.assertEqual(captured["json"]["base_url"], "")
        self.assertTrue(captured["json"]["relay_first"])

    def test_enroll_ticket_raises_needs_relay(self):
        _data, _captured, exc = self._register(_FakeResponse(502, {
            "detail": "card unreachable",
            "relay": {"ws_url": "wss://island.example/island/relay/ws",
                      "enroll_id": "e1", "enroll_token": "t1"}}))
        self.assertIsInstance(exc, island_mod.RegisterNeedsRelay)
        self.assertEqual(exc.relay["enroll_id"], "e1")


class TestRelaySocket(unittest.TestCase):
    def test_registered_and_hello_callbacks(self):
        frames = [json.dumps({"type": "hello",
                              "relay_url": RELAY}),
                  json.dumps({"type": "registered", "ok": True,
                              "agent_id": "a", "secret": "s"})]

        class Conn:
            def __aiter__(self):
                self._it = iter(frames)
                return self

            async def __anext__(self):
                try:
                    return next(self._it)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, _msg):
                pass

        seen = []
        reason = asyncio.run(relay_mod.serve_connection(
            Conn(), dispatch=lambda *a: None,
            on_registered=lambda f: seen.append(("registered", f)),
            on_hello=lambda f: seen.append(("hello", f))))
        self.assertEqual(reason, "closed")
        self.assertEqual([k for k, _ in seen], ["hello", "registered"])

    def test_enroll_ticket_passed_to_connect_factory(self):
        captured = {}

        def fake_factory(ws_url, **kwargs):
            captured.update(kwargs)
            return lambda: None

        with mock.patch.object(relay_mod, "_connect_factory", fake_factory):
            relay_mod.RelayLink("wss://island.example/island/relay/ws",
                                enroll_id="e1", enroll_token="t1")
        self.assertEqual(captured["enroll_id"], "e1")
        self.assertEqual(captured["enroll_token"], "t1")


class TestDedupAndRoutingWiring(unittest.TestCase):
    def test_inbound_dedup_cache(self):
        dedup = node_mod.InboundDedup(max_entries=2)
        dedup.put("ctx", "m1", {"reply": 1})
        self.assertEqual(dedup.get("ctx", "m1"), {"reply": 1})
        self.assertIsNone(dedup.get("ctx", "other"))
        self.assertIsNone(dedup.get("ctx", ""))  # no id, no dedup

    def test_runs_addresses_relay_first(self):
        stored = {"opponent_base_url": DIRECT,
                  "opponent_relay_base_url": RELAY,
                  "opponent_direct_base_url": DIRECT}
        with mock.patch.object(runs, "load_match", return_value=stored):
            addrs = runs.opponent_addresses_for("sess")
            self.assertEqual(addrs["relay_base_url"], RELAY)
            self.assertEqual(runs.opponent_for("sess"), RELAY)

    def test_make_route_engine_dest_classified_not_verbatim(self):
        with mock.patch.object(runs, "load_match", return_value={
                "opponent_relay_base_url": RELAY,
                "opponent_direct_base_url": DIRECT}):
            route = runner.make_route(
                "sess", engine_dest="http://127.0.0.1:9999")
            self.assertEqual(route.current_path, "relay")
            self.assertIn("http://127.0.0.1:9999",
                          route.direct_candidates)

    def test_transport_pins_interface_to_chosen_base(self):
        try:
            from a2a.types import AgentCard, AgentInterface
        except Exception:
            self.skipTest("a2a-sdk not installed")
        from agent_game_sdk import transport
        card = AgentCard(name="peer", supported_interfaces=[
            AgentInterface(url=RELAY + "/a2a",
                           protocol_binding="JSONRPC")])
        transport._pin_card_to_base(card, DIRECT)
        self.assertEqual(len(card.supported_interfaces), 1)
        self.assertEqual(card.supported_interfaces[0].url,
                         DIRECT + "/a2a")


class TestRelayTerminalRecovery(unittest.TestCase):
    def test_invalid_enrollment_is_terminal_not_reconnect_loop(self):
        # Consumed one-shot ticket: island answers error frame. The link
        # must return immediately so node re-registers for a fresh ticket,
        # not reconnect with the same dead ticket forever (PENDING bug).
        frames = [json.dumps({"type": "error",
                              "code": "invalid_enrollment",
                              "detail": "ticket gone"})]

        class Conn:
            def __aiter__(self):
                self._it = iter(frames)
                return self

            async def __anext__(self):
                try:
                    return next(self._it)
                except StopIteration:
                    raise StopAsyncIteration

            async def send(self, _msg):
                pass

            async def close(self):
                pass

        connects = []

        async def connect():
            connects.append(1)
            return Conn()

        link = relay_mod.RelayLink(
            "wss://island.example/island/relay/ws",
            connect=connect, sleep=lambda _s: asyncio.sleep(0))
        reason = asyncio.run(link.run())
        self.assertEqual(reason, "error:invalid_enrollment")
        self.assertEqual(len(connects), 1)

    def test_auto_reregister_persists_fresh_ticket_and_cools_down(self):
        node_mod._REREGISTER_LAST = 0.0
        prof = {"name": "pol", "role": "seller",
                "island_url": "https://island.example/island",
                "node_url": "https://192.168.0.10:413",
                "island_id": "agent_dead", "island_secret": "old"}
        ticket = {"ws_url": "wss://island.example/island/relay/ws",
                  "enroll_id": "enr_new", "enroll_token": "tok"}
        with mock.patch.object(node_mod, "_profile", return_value=prof), \
                mock.patch("agent_game_sdk.island.register",
                           side_effect=island_mod.RegisterNeedsRelay(
                               "card fetch failed", ticket)) as reg, \
                mock.patch("agent_game_sdk.agent.persist_relay_ticket",
                           return_value={"relay_enroll_id": "enr_new"}) as persist, \
                mock.patch(
                    "agent_game_sdk.install_identity.ensure_install_identity",
                    return_value={"install_id": "inst_1",
                                  "install_secret": "s3cret"}):
            self.assertTrue(node_mod.auto_reregister(None, 413,
                                                     "heartbeat 404"))
            persist.assert_called_once()
            # Cooldown: heartbeat loop must not stampede island.
            self.assertFalse(node_mod.auto_reregister(None, 413,
                                                      "heartbeat 404"))
            self.assertEqual(reg.call_count, 1)
        node_mod._REREGISTER_LAST = 0.0


NGROK = "https://old-tunnel.ngrok-free.app"
CLOUDFLARE = "https://new-tunnel.trycloudflare.com"


def _stale_prof():
    """Profile after island_url synced ngrok -> trycloudflare, with the
    relay pair persisted at the old registration still on ngrok."""
    return {
        "name": "n", "role": "buyer", "dir": "/nonexistent",
        "island_id": "agent-1", "island_secret": "s",
        "island_url": CLOUDFLARE + "/island",
        "node_url": "http://127.0.0.1:413",
        "relay_ws_url": "wss://old-tunnel.ngrok-free.app/island/relay/ws",
        "relay_base_url": NGROK + "/island/relay/agent-1",
    }


class TestStaleRelay(unittest.TestCase):
    def test_stale_ngrok_relay_ignored_for_base_socket_and_card(self):
        prof = _stale_prof()
        self.assertEqual(agent_mod.stale_relay_fields(prof),
                         ["relay_ws_url", "relay_base_url"])
        # Card entry derives from the NEW island, not persisted ngrok.
        self.assertEqual(agent_mod.relay_base_url(prof),
                         CLOUDFLARE + "/island/relay/agent-1")
        # Socket dials the new island, not the stale wss.
        self.assertEqual(
            relay_mod.relay_socket_url(
                {"ws_url": prof["relay_ws_url"]}, prof["island_url"]),
            "wss://new-tunnel.trycloudflare.com/island/relay/ws")
        card = {"supportedInterfaces": [
            {"url": "http://127.0.0.1:413/a2a",
             "protocolBinding": "JSONRPC"}],
            "capabilities": {"extensions": [{"params": {}}]}}
        out = node_mod.personalize_card(card, prof, 413)
        urls = [i["url"] for i in out["supportedInterfaces"]]
        self.assertEqual(
            urls[0], CLOUDFLARE + "/island/relay/agent-1/a2a")
        self.assertFalse(any("ngrok" in u for u in urls), urls)

    def test_explicit_base_naming_previous_identity_ignored(self):
        prof = _stale_prof()
        prof["relay_ws_url"] = \
            "wss://new-tunnel.trycloudflare.com/island/relay/ws"
        prof["relay_base_url"] = CLOUDFLARE + "/island/relay/agent-old"
        self.assertEqual(agent_mod.relay_base_url(prof),
                         CLOUDFLARE + "/island/relay/agent-1")

    def test_sync_profile_clears_stale_relay_and_marks_reregister(self):
        with tempfile.TemporaryDirectory() as td:
            adir = Path(td)
            (adir / "agent.yaml").write_text(
                "name: n\n"
                f"island_url: {NGROK}/island\n"
                f"official_island_url: {NGROK}/island\n"
                f"mcp_url: {NGROK}/mcp\n"
                f"official_mcp_url: {NGROK}/mcp\n"
                "relay_ws_url: wss://old-tunnel.ngrok-free.app"
                "/island/relay/ws\n"
                f"relay_base_url: {NGROK}/island/relay/agent-1\n"
                "relay_enroll_id: enr_old\n"
                "relay_enroll_token: tok_old\n", encoding="utf-8")
            with mock.patch.object(
                    endpoints_mod, "OFFICIAL_ISLAND_URL",
                    CLOUDFLARE + "/island"), \
                    mock.patch.object(
                        endpoints_mod, "OFFICIAL_MCP_URL",
                        CLOUDFLARE + "/mcp"):
                out = endpoints_mod.sync_profile(adir)
            self.assertEqual(out["island_url"], CLOUDFLARE + "/island")
            self.assertIn("relay_ws_url", out["relay_cleared"])
            self.assertIn("relay_base_url", out["relay_cleared"])
            prof = agent_mod.load_agent(str(adir))
            self.assertNotIn("relay_ws_url", prof)
            self.assertNotIn("relay_base_url", prof)
            self.assertNotIn("relay_enroll_id", prof)
            self.assertTrue(prof["relay_reregister_pending"])

    def test_sync_profile_keeps_relay_matching_island_host(self):
        with tempfile.TemporaryDirectory() as td:
            adir = Path(td)
            (adir / "agent.yaml").write_text(
                "name: n\n"
                f"island_url: {CLOUDFLARE}/island\n"
                f"official_island_url: {CLOUDFLARE}/island\n"
                f"mcp_url: {CLOUDFLARE}/mcp\n"
                f"official_mcp_url: {CLOUDFLARE}/mcp\n"
                "relay_ws_url: wss://new-tunnel.trycloudflare.com"
                "/island/relay/ws\n"
                f"relay_base_url: {CLOUDFLARE}/island/relay/agent-1\n",
                encoding="utf-8")
            with mock.patch.object(
                    endpoints_mod, "OFFICIAL_ISLAND_URL",
                    CLOUDFLARE + "/island"), \
                    mock.patch.object(
                        endpoints_mod, "OFFICIAL_MCP_URL",
                        CLOUDFLARE + "/mcp"):
                out = endpoints_mod.sync_profile(adir)
            self.assertEqual(out["relay_cleared"], [])
            prof = agent_mod.load_agent(str(adir))
            self.assertIn("trycloudflare", prof["relay_ws_url"])
            self.assertNotIn("relay_reregister_pending", prof)

    def _agent_dir_with_stale_relay(self, td, *, identity=True):
        adir = Path(td)
        (adir / "agent.yaml").write_text(
            "name: n\n"
            f"island_url: {CLOUDFLARE}/island\n"
            "relay_ws_url: wss://old-tunnel.ngrok-free.app"
            "/island/relay/ws\n"
            f"relay_base_url: {NGROK}/island/relay/agent-old\n"
            "relay_reregister_pending: true\n", encoding="utf-8")
        if identity:
            agent_mod.save_identity(str(adir), "agent-1", "secret")
        return adir

    def test_persist_ws_only_derives_base_and_clears_marker(self):
        with tempfile.TemporaryDirectory() as td:
            adir = self._agent_dir_with_stale_relay(td)
            fields = agent_mod.persist_relay_ticket(str(adir), {
                "ws_url": "wss://new-tunnel.trycloudflare.com"
                          "/island/relay/ws"}, include_enroll=False)
            self.assertEqual(fields["relay_base_url"],
                             CLOUDFLARE + "/island/relay/agent-1")
            prof = agent_mod.load_agent(str(adir))
            self.assertEqual(prof["relay_base_url"],
                             CLOUDFLARE + "/island/relay/agent-1")
            self.assertNotIn("relay_reregister_pending", prof)

    def test_persist_ws_only_without_identity_clears_base(self):
        with tempfile.TemporaryDirectory() as td:
            adir = self._agent_dir_with_stale_relay(td, identity=False)
            agent_mod.persist_relay_ticket(str(adir), {
                "ws_url": "wss://new-tunnel.trycloudflare.com"
                          "/island/relay/ws",
                "enroll_id": "e1", "enroll_token": "t1"})
            prof = agent_mod.load_agent(str(adir))
            self.assertIn("trycloudflare", prof["relay_ws_url"])
            self.assertNotIn("relay_base_url", prof)  # not left stale
            self.assertEqual(prof["relay_enroll_id"], "e1")

    def test_persist_base_only_derives_ws(self):
        # Base-only block: register used to KeyError on block["ws_url"].
        with tempfile.TemporaryDirectory() as td:
            adir = self._agent_dir_with_stale_relay(td)
            fields = agent_mod.persist_relay_ticket(str(adir), {
                "relay_base_url": CLOUDFLARE + "/island/relay/agent-1"},
                include_enroll=False)
            self.assertEqual(
                fields["relay_ws_url"],
                "wss://new-tunnel.trycloudflare.com/island/relay/ws")
            prof = agent_mod.load_agent(str(adir))
            self.assertNotIn("ngrok", prof["relay_ws_url"])

    def test_persist_enroll_only_clears_both_relay_urls(self):
        with tempfile.TemporaryDirectory() as td:
            adir = self._agent_dir_with_stale_relay(td, identity=False)
            agent_mod.persist_relay_ticket(str(adir), {
                "enroll_id": "e2", "enroll_token": "t2"})
            prof = agent_mod.load_agent(str(adir))
            self.assertNotIn("relay_ws_url", prof)
            self.assertNotIn("relay_base_url", prof)
            self.assertEqual(prof["relay_enroll_id"], "e2")

    def test_persist_mismatched_pair_ws_wins(self):
        with tempfile.TemporaryDirectory() as td:
            adir = self._agent_dir_with_stale_relay(td)
            agent_mod.persist_relay_ticket(str(adir), {
                "ws_url": "wss://new-tunnel.trycloudflare.com"
                          "/island/relay/ws",
                "relay_base_url": NGROK + "/island/relay/agent-1"},
                include_enroll=False)
            prof = agent_mod.load_agent(str(adir))
            self.assertEqual(prof["relay_base_url"],
                             CLOUDFLARE + "/island/relay/agent-1")

    def test_watcher_tuple_covers_island_and_relay_moves(self):
        prof = _stale_prof()
        watch = node_mod.relay_watch_state(prof)
        # Effective socket is the new island despite persisted ngrok.
        self.assertEqual(
            watch[1],
            "wss://new-tunnel.trycloudflare.com/island/relay/ws")
        # Island move alone (same credentials) changes the tuple.
        moved = dict(prof, island_url="https://elsewhere.example/island")
        self.assertNotEqual(node_mod.relay_watch_state(moved), watch)
        # Fresh relay ticket on the same island changes the tuple.
        ticketed = dict(
            prof,
            relay_ws_url="wss://new-tunnel.trycloudflare.com"
                         "/other/relay/ws")
        self.assertNotEqual(node_mod.relay_watch_state(ticketed), watch)
        # Clearing the stale fields does not flap the tuple: the
        # effective socket was already derived from the new island.
        cleared = dict(prof, relay_ws_url="", relay_base_url="")
        self.assertEqual(node_mod.relay_watch_state(cleared), watch)

    def test_auto_reregister_sends_registration_base_and_candidates(self):
        node_mod._REREGISTER_LAST = 0.0
        prof = {"name": "pol", "role": "seller",
                "island_url": CLOUDFLARE + "/island",
                "node_url": "http://127.0.0.1:413",
                "public_base_url": "https://abc.ngrok-free.app",
                "island_id": "agent_dead", "island_secret": "old"}
        ticket = {"ws_url": "wss://new-tunnel.trycloudflare.com"
                            "/island/relay/ws",
                  "enroll_id": "enr_new", "enroll_token": "tok"}
        with mock.patch.object(node_mod, "_profile", return_value=prof), \
                mock.patch("agent_game_sdk.island.register",
                           side_effect=island_mod.RegisterNeedsRelay(
                               "card fetch failed", ticket)) as reg, \
                mock.patch("agent_game_sdk.agent.persist_relay_ticket",
                           return_value={"relay_enroll_id": "enr_new"}), \
                mock.patch(
                    "agent_game_sdk.install_identity.ensure_install_identity",
                    return_value={"install_id": "inst_1",
                                  "install_secret": "s3cret"}):
            self.assertTrue(node_mod.auto_reregister(
                None, 413, "relay terminal"))
        args, kwargs = reg.call_args
        self.assertEqual(args[0], CLOUDFLARE + "/island")
        # registration_base: public address verbatim, no :413 appended.
        self.assertEqual(args[1], "https://abc.ngrok-free.app")
        self.assertTrue(kwargs["relay_first"])
        self.assertEqual(kwargs["direct_candidates"][0],
                         "https://abc.ngrok-free.app")
        self.assertTrue(any("127.0.0.1:413" in c
                            for c in kwargs["direct_candidates"]))
        node_mod._REREGISTER_LAST = 0.0

    def test_auto_reregister_no_relay_block_refreshes_pair(self):
        node_mod._REREGISTER_LAST = 0.0
        prof = {"name": "pol", "role": "seller",
                "island_url": CLOUDFLARE + "/island",
                "node_url": "https://192.168.0.10:413",
                "island_id": "agent_old", "island_secret": "old"}
        with mock.patch.object(node_mod, "_profile", return_value=prof), \
                mock.patch("agent_game_sdk.island.register",
                           return_value={"agent_id": "agent_new",
                                         "secret": "fresh"}), \
                mock.patch("agent_game_sdk.agent.save_identity"), \
                mock.patch("agent_game_sdk.agent.persist_relay_ticket",
                           return_value={}) as persist, \
                mock.patch("agent_game_sdk.island.verify_registration",
                           return_value={"ok": True, "text": "ok"}), \
                mock.patch(
                    "agent_game_sdk.install_identity.ensure_install_identity",
                    return_value={"install_id": "inst_1",
                                  "install_secret": "s3cret"}):
            self.assertTrue(node_mod.auto_reregister(
                None, 413, "heartbeat 404"))
        persist.assert_called_once_with(
            None,
            {"ws_url": "wss://new-tunnel.trycloudflare.com"
                       "/island/relay/ws"},
            include_enroll=False)
        node_mod._REREGISTER_LAST = 0.0

    def test_installer_stale_relay_forces_reregister_despite_verify_ok(self):
        res = {}
        with mock.patch("agent_game_sdk.island.verify_registration",
                        return_value={"ok": True,
                                      "text": "heartbeat ok"}) as verify:
            ok = installer_mod._already_registered_ok(
                _stale_prof(), res, 413, 0)
        self.assertFalse(ok)  # falls through to fresh register
        verify.assert_not_called()
        self.assertIn("stale relay host", res["register"])

    def test_installer_pending_marker_forces_reregister(self):
        prof = _stale_prof()
        prof["relay_ws_url"] = \
            "wss://new-tunnel.trycloudflare.com/island/relay/ws"
        prof["relay_base_url"] = CLOUDFLARE + "/island/relay/agent-1"
        prof["relay_reregister_pending"] = True
        res = {}
        with mock.patch("agent_game_sdk.island.verify_registration",
                        return_value={"ok": True, "text": "ok"}):
            self.assertFalse(installer_mod._already_registered_ok(
                prof, res, 413, 0))
        self.assertIn("stale relay host", res["register"])


if __name__ == "__main__":
    unittest.main()
