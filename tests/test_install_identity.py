"""Stable install identity: created once, survives everything except
an explicit reset; legacy instance_id.txt adopted; payload + relay
enroll carry install_id/install_secret with instance_id mirroring it."""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_game_sdk import agent as agent_mod
from agent_game_sdk import install_identity as iid_mod
from agent_game_sdk import island as island_mod
from agent_game_sdk import node as node_mod
from agent_game_sdk import relay as relay_mod


class IdentityCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "agent"
        self.dir.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()


class TestCreatedOnce(IdentityCase):
    def test_created_once_with_expected_shape_and_perms(self):
        ident = iid_mod.ensure_install_identity(self.dir)
        self.assertTrue(ident["install_id"].startswith("inst_"))
        self.assertGreaterEqual(len(ident["install_id"]), len("inst_") + 32)
        self.assertTrue(ident["install_secret"])
        self.assertTrue(ident["created_at"])
        f = self.dir / "install_identity.json"
        on_disk = json.loads(f.read_text(encoding="utf-8"))
        self.assertEqual(on_disk, ident)
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        # Legacy mirror written on creation too.
        self.assertEqual(
            (self.dir / "instance_id.txt").read_text(encoding="utf-8"),
            ident["install_id"])
        # Second ensure: verbatim, no regeneration.
        self.assertEqual(iid_mod.ensure_install_identity(self.dir), ident)

    def test_survives_update_and_name_role_ip_change(self):
        ident = iid_mod.ensure_install_identity(self.dir)
        # Simulate an SDK update + profile churn: agent.yaml rewritten
        # with new name/role/node_url (new IP), init re-run, update
        # helper run against this dir.
        (self.dir / "agent.yaml").write_text(
            "name: new-name\nrole: seller\n"
            "node_url: https://192.168.99.7:413\n", encoding="utf-8")
        agent_mod.init_agent(str(self.dir))
        agent_mod.persist_profile(str(self.dir), name="another", role="buyer")
        agent_mod.persist_node_url(str(self.dir), "https://10.0.0.55:413")
        with mock.patch.dict(os.environ,
                             {"AGENT_GAME_AGENT_DIR": str(self.dir)}):
            from agent_game_sdk import updates as updates_mod
            self.assertEqual(updates_mod._ensure_install_identity(),
                             ident["install_id"])
        self.assertEqual(iid_mod.ensure_install_identity(self.dir), ident)

    def test_init_agent_creates_identity_once(self):
        fresh = Path(self._tmp.name) / "fresh-agent"
        agent_mod.init_agent(str(fresh))
        first = iid_mod.load_install_identity(fresh)
        self.assertIsNotNone(first)
        agent_mod.init_agent(str(fresh))  # reinstall/init again
        self.assertEqual(iid_mod.load_install_identity(fresh), first)


class TestLegacyAdoption(IdentityCase):
    def test_legacy_instance_id_adopted_verbatim(self):
        (self.dir / "instance_id.txt").write_text(
            "inst_legacyabc123", encoding="utf-8")
        ident = iid_mod.ensure_install_identity(self.dir)
        self.assertEqual(ident["install_id"], "inst_legacyabc123")
        self.assertTrue(ident["install_secret"])  # only the secret is new
        self.assertEqual(
            (self.dir / "instance_id.txt").read_text(encoding="utf-8"),
            "inst_legacyabc123")
        self.assertEqual(iid_mod.ensure_install_identity(self.dir), ident)

    def test_stale_legacy_mirror_resynced_to_identity(self):
        ident = iid_mod.ensure_install_identity(self.dir)
        (self.dir / "instance_id.txt").write_text("inst_stale",
                                                  encoding="utf-8")
        self.assertEqual(iid_mod.ensure_install_identity(self.dir), ident)
        self.assertEqual(
            (self.dir / "instance_id.txt").read_text(encoding="utf-8"),
            ident["install_id"])

    def test_partial_file_refuses_silent_secret_regeneration(self):
        # id without secret: minting a fresh secret silently would
        # mismatch any binding island already holds for inst_kept
        # (register-succeeds-but-401). Explicit reset only.
        (self.dir / "install_identity.json").write_text(
            json.dumps({"install_id": "inst_kept"}), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            iid_mod.ensure_install_identity(self.dir)
        # File untouched: no silent rewrite happened.
        self.assertEqual(
            json.loads((self.dir / "install_identity.json").read_text(
                encoding="utf-8")),
            {"install_id": "inst_kept"})

    def test_corrupt_file_refuses_silent_regeneration(self):
        (self.dir / "install_identity.json").write_text("{nope",
                                                       encoding="utf-8")
        with self.assertRaises(RuntimeError):
            iid_mod.ensure_install_identity(self.dir)


class TestReset(IdentityCase):
    def test_reset_creates_brand_new_identity(self):
        first = iid_mod.ensure_install_identity(self.dir)
        second = iid_mod.reset_install_identity(self.dir)
        self.assertNotEqual(second["install_id"], first["install_id"])
        self.assertNotEqual(second["install_secret"],
                            first["install_secret"])
        self.assertEqual(
            (self.dir / "instance_id.txt").read_text(encoding="utf-8"),
            second["install_id"])
        # And the new one is then stable again.
        self.assertEqual(iid_mod.ensure_install_identity(self.dir), second)


class _FakeResponse:
    status_code = 200
    text = "{}"

    def json(self):
        return {"ok": True, "agent_id": "a1", "secret": "s1"}

    def raise_for_status(self):
        pass


class TestPayload(IdentityCase):
    def _capture_register(self, *args, **kwargs):
        captured = {}

        class FakeClient:
            def post(self, url, json=None, **kw):
                captured["url"] = url
                captured["json"] = json
                return _FakeResponse()

        with mock.patch.object(island_mod._hc, "sync_client",
                               return_value=FakeClient()):
            island_mod.register("https://island.example/island",
                                "http://127.0.0.1:413", "n", "buyer",
                                *args, **kwargs)
        return captured["json"]

    def test_register_payload_fields(self):
        ident = iid_mod.ensure_install_identity(self.dir)
        payload = self._capture_register(
            ident["install_id"], install_id=ident["install_id"],
            install_secret=ident["install_secret"])
        self.assertEqual(payload["install_id"], ident["install_id"])
        self.assertEqual(payload["install_secret"],
                         ident["install_secret"])
        self.assertEqual(payload["instance_id"], ident["install_id"])

    def test_identity_payload_helper(self):
        payload = iid_mod.identity_payload(self.dir)
        ident = iid_mod.load_install_identity(self.dir)
        self.assertEqual(payload, {
            "install_id": ident["install_id"],
            "install_secret": ident["install_secret"],
            "instance_id": ident["install_id"]})

    def test_no_unpersisted_secret_invented(self):
        # Direct API call without the persisted secret: ids present and
        # mirroring, but no made-up secret island would bind to.
        payload = self._capture_register("inst_given")
        self.assertEqual(payload["install_id"], "inst_given")
        self.assertEqual(payload["instance_id"], "inst_given")
        self.assertNotIn("install_secret", payload)

    def test_secret_stripped_from_negotiation_records(self):
        ident = iid_mod.ensure_install_identity(self.dir)
        scrubbed = island_mod.scrub(
            {"install_secret": ident["install_secret"], "keep": 1})
        self.assertEqual(scrubbed, {"keep": 1})


class TestRelayEnroll(IdentityCase):
    def test_enroll_connect_headers_carry_identity(self):
        ident = iid_mod.ensure_install_identity(self.dir)
        captured = {}

        class FakeWebsockets:
            @staticmethod
            async def connect(url, additional_headers=None, **kw):
                captured["url"] = url
                captured["headers"] = additional_headers
                return object()

        with mock.patch.dict(sys.modules,
                             {"websockets": FakeWebsockets}):
            factory = relay_mod._connect_factory(
                "wss://island.example/island/relay/ws",
                enroll_id="e1", enroll_token="t1",
                install_id=ident["install_id"],
                install_secret=ident["install_secret"])
            import asyncio
            asyncio.run(factory())
        self.assertIn("enroll=e1", captured["url"])
        self.assertNotIn(ident["install_secret"], captured["url"])
        self.assertEqual(captured["headers"]["X-Install-Id"],
                         ident["install_id"])
        self.assertEqual(captured["headers"]["X-Instance-Id"],
                         ident["install_id"])
        self.assertEqual(captured["headers"]["X-Install-Secret"],
                         ident["install_secret"])

    def test_relay_registered_frame_persists_instance_id(self):
        ident = iid_mod.ensure_install_identity(self.dir)
        (self.dir / "instance_id.txt").unlink()  # the old relay-path gap
        node_mod._relay_frame_bookkeeping(str(self.dir), {
            "type": "registered", "ok": True,
            "agent_id": "a1", "secret": "s1",
            "install_id": ident["install_id"],
            "instance_id": ident["install_id"]})
        self.assertEqual(
            (self.dir / "instance_id.txt").read_text(encoding="utf-8"),
            ident["install_id"])
        saved = json.loads(
            (self.dir / "identity.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["agent_id"], "a1")


if __name__ == "__main__":
    unittest.main()
