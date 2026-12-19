"""Register-succeeds-but-401 + CA refresh + install-identity regression.

Covers: enroll ticket precedence over stale identity, register wait
for identity CHANGE (not mere existence), post-register persistence
verification (island state loss), MCP 401 auto re-register+retry,
bgneg re-register+rejoin, CA refresh via system-CA-verified fetch
(no public TOFU, loud fingerprint-change warning, atomic bundle),
and install-identity path/lock/partial-file regressions.
"""
import asyncio
import json
import os
import ssl
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_game_sdk import agent as agent_mod
from agent_game_sdk import bgneg
from agent_game_sdk import ca_bootstrap as ca_mod
from agent_game_sdk import client as client_mod
from agent_game_sdk import http_client as hc_mod
from agent_game_sdk import install_identity as iid_mod
from agent_game_sdk import island as island_mod
from agent_game_sdk import node as node_mod
from agent_game_sdk import relay as relay_mod


def _self_signed_pem(cn="island-ca"):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    import datetime

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1000)
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None),
                           critical=True)
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM).decode()


class DirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "agent"
        self.dir.mkdir(parents=True)
        (self.dir / "agent.yaml").write_text(
            "name: nick\nrole: buyer\n"
            "island_url: https://island.example/island\n",
            encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()


class TestEnrollPrecedence(DirCase):
    def test_ticket_beats_stale_identity(self):
        prof = {"island_id": "agent_old", "island_secret": "stale",
                "relay_enroll_id": "enr_new",
                "relay_enroll_token": "tok_new"}
        creds = node_mod.relay_credentials(prof)
        self.assertEqual(creds["enroll_id"], "enr_new")
        self.assertEqual(creds["enroll_token"], "tok_new")
        # Stale identity is not presented at all in enroll mode.
        self.assertEqual(creds["agent_id"], "")
        self.assertEqual(creds["secret"], "")

    def test_identity_used_when_no_ticket(self):
        creds = node_mod.relay_credentials(
            {"island_id": "a1", "island_secret": "s1"})
        self.assertEqual(creds["agent_id"], "a1")
        self.assertEqual(creds["enroll_id"], "")

    def test_enroll_socket_returns_after_registered(self):
        frames = [json.dumps({"type": "registered", "ok": True,
                              "agent_id": "a2", "secret": "s2"}),
                  json.dumps({"type": "ping", "at": 1})]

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

        async def connect():
            return Conn()

        link = relay_mod.RelayLink(
            "wss://island.example/island/relay/ws", connect=connect,
            enroll_id="e1", enroll_token="t1",
            sleep=lambda _s: asyncio.sleep(0))
        # Returns "registered" so relay_loop reconnects as a2/s2
        # instead of staying on the one-shot ticket socket.
        self.assertEqual(asyncio.run(link.run()), "registered")

    def test_bookkeeping_clears_ticket_and_saves_new_identity(self):
        agent_mod.save_identity(str(self.dir), "agent_old", "stale")
        agent_mod.persist_relay_ticket(str(self.dir), {
            "ws_url": "wss://island.example/island/relay/ws",
            "enroll_id": "e1", "enroll_token": "t1"})
        node_mod._relay_frame_bookkeeping(str(self.dir), {
            "type": "registered", "ok": True,
            "agent_id": "agent_new", "secret": "fresh",
            "relay": {"ws_url": "wss://island.example/island/relay/ws",
                      "enroll_id": "e1", "enroll_token": "t1"}})
        prof = agent_mod.load_agent(str(self.dir))
        self.assertEqual(prof["island_id"], "agent_new")
        self.assertEqual(prof["island_secret"], "fresh")
        self.assertNotIn("relay_enroll_id", prof)


class TestWaitForChange(DirCase):
    def test_old_identity_does_not_satisfy_wait(self):
        agent_mod.save_identity(str(self.dir), "agent_old", "stale")
        before = agent_mod.identity_snapshot(str(self.dir))
        clock = [0.0]
        out = agent_mod.wait_for_identity_change(
            str(self.dir), before, timeout=2.0, poll=0.5,
            sleep=lambda s: clock.__setitem__(0, clock[0] + s),
            monotonic=lambda: clock[0])
        self.assertIsNone(out)  # PENDING, never false success

    def test_new_secret_satisfies_wait(self):
        agent_mod.save_identity(str(self.dir), "agent_old", "stale")
        before = agent_mod.identity_snapshot(str(self.dir))
        agent_mod.save_identity(str(self.dir), "agent_old", "rotated")
        out = agent_mod.wait_for_identity_change(
            str(self.dir), before, timeout=1.0)
        self.assertEqual(out["island_secret"], "rotated")

    def test_same_secret_reissue_counts_via_marker(self):
        agent_mod.save_identity(str(self.dir), "a1", "same")
        before = agent_mod.identity_snapshot(str(self.dir))
        agent_mod.save_identity(str(self.dir), "a1", "same")
        out = agent_mod.wait_for_identity_change(
            str(self.dir), before, timeout=1.0)
        self.assertIsNotNone(out)


class _Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body or {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class TestVerifyRegistration(unittest.TestCase):
    def _verify(self, responses):
        calls = []

        def fake_post(island_url, url, *, timeout, **kw):
            calls.append(url)
            return responses.pop(0)

        with mock.patch.object(island_mod, "_post_ca", fake_post):
            return island_mod.verify_registration(
                "https://island.example/island", "a1", "s1",
                attempts=2, sleep=lambda _s: None), calls

    def test_verified_by_heartbeat(self):
        out, _ = self._verify([_Resp(200, {"ok": True})])
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "verified")

    def test_state_loss_401(self):
        out, _ = self._verify([_Resp(401, {"detail": "unknown agent"})] * 2)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "state_loss")
        self.assertIn("island state loss", out["text"])

    def test_404_then_login_ok_is_verified(self):
        out, calls = self._verify([_Resp(404), _Resp(200, {"ok": True})])
        self.assertTrue(out["ok"])
        self.assertTrue(any(c.endswith("/login") for c in calls))

    def test_network_is_unverified_not_success(self):
        def boom(*a, **kw):
            raise ConnectionError("down")

        with mock.patch.object(island_mod, "_post_ca", boom):
            out = island_mod.verify_registration(
                "https://island.example/island", "a1", "s1",
                attempts=1, sleep=lambda _s: None)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "unverified")


class TestCaRefresh(DirCase):
    def test_public_host_never_tofu(self):
        def fail_verify(endpoint, *, verify, timeout):
            raise ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")

        with mock.patch.object(ca_mod, "_get", fail_verify):
            with self.assertRaises(ca_mod.CaBootstrapError):
                ca_mod.fetch_ca("https://abc.ngrok-free.app/island")

    def test_fingerprint_change_warns_loudly_and_replaces(self):
        pem1, pem2 = _self_signed_pem("ca-one"), _self_signed_pem("ca-two")
        (self.dir / "ca.pem").write_text(pem1, encoding="utf-8")
        fetched = ca_mod.FetchResult(pem=pem2, mode="verified")
        lines = []
        with mock.patch.object(ca_mod, "fetch_ca", return_value=fetched), \
                mock.patch.object(ca_mod, "verify_with_bundle",
                                  return_value=True), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_GAME_CA_BUNDLE", None)
            out = ca_mod.refresh_island_ca(
                "https://abc.ngrok-free.app/island", self.dir,
                log=lines.append)
        self.assertTrue(out["changed"])
        self.assertIn("island restarted, CA changed", out["warning"])
        self.assertIn(ca_mod.ca_fingerprint(pem1), out["warning"])
        self.assertIn(ca_mod.ca_fingerprint(pem2), out["warning"])
        self.assertTrue(any("CA changed" in line for line in lines))
        self.assertEqual((self.dir / "ca.pem").read_text().strip(),
                         pem2.strip())

    def test_same_ca_no_warning(self):
        pem = _self_signed_pem()
        (self.dir / "ca.pem").write_text(pem, encoding="utf-8")
        fetched = ca_mod.FetchResult(pem=pem, mode="verified")
        with mock.patch.object(ca_mod, "fetch_ca", return_value=fetched):
            os.environ.pop("AGENT_GAME_CA_BUNDLE", None)
            out = ca_mod.refresh_island_ca(
                "https://abc.ngrok-free.app/island", self.dir,
                log=lambda _l: None)
        self.assertFalse(out["changed"])
        self.assertEqual(out["warning"], "")

    def test_http_retry_once_after_ca_refresh(self):
        attempts = []

        def fn(_client):
            attempts.append(1)
            if len(attempts) == 1:
                raise ssl.SSLCertVerificationError(
                    "CERTIFICATE_VERIFY_FAILED")
            return "ok"

        with mock.patch.object(hc_mod, "sync_client",
                               return_value=object()), \
                mock.patch.object(hc_mod, "_refresh_ca",
                                  return_value=True) as refresh, \
                mock.patch.object(hc_mod, "close_sync"):
            # Direct-LAN trust only: tunnel https (system trust) never
            # refreshes the island CA bundle.
            out = hc_mod.with_ca_refresh(
                "https://192.168.0.9:413", fn, trust="direct")
        self.assertEqual(out, "ok")
        self.assertEqual(len(attempts), 2)
        refresh.assert_called_once()

    def test_http_no_retry_when_refresh_fails(self):
        def fn(_client):
            raise ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")

        with mock.patch.object(hc_mod, "sync_client",
                               return_value=object()), \
                mock.patch.object(hc_mod, "_refresh_ca",
                                  return_value=False):
            with self.assertRaises(ssl.SSLCertVerificationError):
                hc_mod.with_ca_refresh("https://192.168.0.9:413", fn,
                                       trust="direct")


class TestMcp401Recovery(DirCase):
    def _client(self):
        agent_mod.save_identity(str(self.dir), "agent_old", "stale")
        with mock.patch.object(
                client_mod.AgentGameClient, "__init__",
                lambda self, *a, **kw: None):
            c = client_mod.AgentGameClient()
        c.profile = agent_mod.load_agent(str(self.dir))
        c.agent_dir = str(self.dir)
        c._recovery_attempted = False
        c._session_id = ""
        c.url = "https://mcp.example/mcp"
        c.timeout = 5.0
        c._id = 0
        return c

    def test_401_reregisters_and_retries_once(self):
        c = self._client()
        calls = []

        def fake_once(tool, args, timeout=None):
            calls.append(dict(args))
            if len(calls) == 1:
                raise client_mod.IslandRejected("island_rejected")
            return {"ok": True, "status": "waiting", "ticket_id": "t1"}

        def fake_reregister(agent_dir, port, reason, force=False):
            agent_mod.save_identity(agent_dir, "agent_new", "fresh")
            return True

        with mock.patch.object(c, "_call_once", fake_once), \
                mock.patch("agent_game_sdk.node.auto_reregister",
                           fake_reregister):
            out = c._call("duel_match",
                          {"island_id": "agent_old",
                           "island_secret": "stale"})
        self.assertTrue(out["ok"])
        self.assertEqual(len(calls), 2)
        # Retry carries the FRESH identity, not the stale args.
        self.assertEqual(calls[1]["island_id"], "agent_new")
        self.assertEqual(calls[1]["island_secret"], "fresh")

    def test_401_recovery_failure_surfaces_clear_error(self):
        c = self._client()

        def fake_once(tool, args, timeout=None):
            raise client_mod.IslandRejected("island_rejected")

        with mock.patch.object(c, "_call_once", fake_once), \
                mock.patch("agent_game_sdk.node.auto_reregister",
                           return_value=False):
            with self.assertRaises(client_mod.IslandRejected) as ctx:
                c._call("duel_match", {})
        self.assertIn("auto re-register already attempted",
                      str(ctx.exception))


class TestBgnegRecovery(unittest.TestCase):
    def test_401_rejoins_after_reregister(self):
        from agent_game_sdk import runs as runs_mod

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(runs_mod, "runs_dir",
                                   return_value=Path(tmp)):
                runs_mod.save_record({
                    "session_id": "bg-test", "job_id": "bg-test",
                    "kind": "background_negotiation", "state": "running",
                    "phase": "joining", "unread": False})
                calls = []

                class FakeClient:
                    profile = {"role": "buyer"}

                    def match(self, **kw):
                        calls.append(kw.get("ticket_id"))
                        if len(calls) == 1:
                            return {"ok": False,
                                    "error": "401 island_rejected"}
                        if len(calls) == 2:
                            return {"ok": True, "status": "waiting",
                                    "ticket_id": "t9"}
                        return {"ok": True, "session_id": "s1",
                                "match": {}}

                    def recover_identity(self, reason=""):
                        return True

                clock = [0.0]
                out = bgneg.drive(
                    FakeClient(), "bg-test",
                    {"game_id": "g", "role": "buyer"},
                    queue_expiry=100, poll_seconds=1,
                    emit=lambda _m: None,
                    sleep=lambda s: clock.__setitem__(0, clock[0] + s),
                    monotonic=lambda: clock[0],
                    run_fn=lambda *a, **kw: {"ok": True,
                                             "status": "AGREED"})
                self.assertTrue(out["ok"])
                self.assertEqual(calls[0], "")
                self.assertEqual(calls[1], "")  # re-join, fresh ticket


class TestInstallIdentityRegression(DirCase):
    def test_relative_agent_dir_resolves_absolute(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_GAME_AGENT_DIR", None)
            cwd = os.getcwd()
            try:
                os.chdir(self._tmp.name)
                resolved = agent_mod.agent_dir("agent")
            finally:
                os.chdir(cwd)
        self.assertTrue(resolved.is_absolute())
        self.assertEqual(resolved, (Path(self._tmp.name) / "agent")
                         .resolve())

    def test_partial_secret_only_refuses(self):
        (self.dir / "install_identity.json").write_text(
            json.dumps({"install_secret": "kept"}), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            iid_mod.ensure_install_identity(self.dir)

    def test_ensure_never_regenerates_valid(self):
        first = iid_mod.ensure_install_identity(self.dir)
        for _ in range(3):
            self.assertEqual(
                iid_mod.ensure_install_identity(self.dir), first)

    def test_persist_instance_id_stored_wins_over_stale(self):
        ident = iid_mod.ensure_install_identity(self.dir)
        iid_mod.persist_instance_id(self.dir, "inst_stale_from_old_node")
        self.assertEqual(
            (self.dir / "instance_id.txt").read_text().strip(),
            ident["install_id"])

    def test_global_agent_dir_not_clobbered_by_subcommand(self):
        # `agent-game --agent-dir X identity` used to write identity
        # into the DEFAULT dir (subparser default=""), while
        # `--agent-dir X match` read X: identity split -> 401.
        from agent_game_sdk.__main__ import main

        target = Path(self._tmp.name) / "elsewhere"
        with mock.patch("sys.argv",
                        ["agent-game", "--agent-dir", str(target),
                         "identity"]):
            main()
        self.assertTrue((target / "install_identity.json").exists())


if __name__ == "__main__":
    unittest.main()
