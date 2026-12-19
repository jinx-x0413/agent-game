"""Install-time consent pins: refusal stops the install, --accept-terms passes.

The same gate now covers every island-touching command (`match`, `duel`,
`run`, `auto`, `decide`, `send`, `deal`, `negotiate`, `register`): a refusal
exits 1 with NO request sent, and read-only lookups stay open on purpose.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

# --------------------------------------------------------------------------
# consent
# --------------------------------------------------------------------------

class TestConsent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"HOME": self.tmp}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_refusal_installs_nothing(self):
        from agent_game_sdk import installer
        res = installer.ensure_consent(ask=lambda prompt: "아니오")
        self.assertFalse(res["ok"])
        self.assertIn("consent refused", res["text"])
        self.assertFalse((Path(self.tmp) / ".config/agent-game-sdk/consent.json").exists())

    def test_acceptance_writes_version_time_and_hash(self):
        from agent_game_sdk import consent, installer
        res = installer.ensure_consent(ask=lambda prompt: "동의")
        self.assertTrue(res["ok"])
        rec = json.loads((Path(self.tmp) / ".config/agent-game-sdk/consent.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual(rec["terms_version"], consent.terms_version())
        self.assertEqual(rec["text_hash"], consent.text_hash())
        self.assertTrue(rec["accepted_at"])
        self.assertTrue(consent.has_consent())

    def test_accept_terms_flag_is_the_non_interactive_path(self):
        from agent_game_sdk import installer
        self.assertTrue(installer.ensure_consent(accept_terms=True)["ok"])
        res = installer.ensure_consent()  # already recorded
        self.assertTrue(res["ok"])
        self.assertIn("already accepted", res["text"])

    def test_no_tty_and_no_flag_stops(self):
        import contextlib
        import io
        from agent_game_sdk import installer
        with contextlib.redirect_stdout(io.StringIO()):  # the summary is printed
            res = installer.ensure_consent(is_tty=False)
        self.assertFalse(res["ok"])
        self.assertIn("--accept-terms", res["text"])

    def test_changed_terms_require_new_consent(self):
        from agent_game_sdk import consent
        consent.save_consent(source="test")
        rec = consent.load_consent()
        rec["text_hash"] = "0" * 64
        consent.consent_path().write_text(json.dumps(rec), encoding="utf-8")
        self.assertFalse(consent.has_consent())
        with self.assertRaises(consent.ConsentRequired):
            consent.require_consent()

    def test_cli_refuses_to_duel_without_consent(self):
        agent_dir = Path(self.tmp) / "agent"
        env = dict(os.environ, HOME=self.tmp, AGENT_GAME_AGENT_DIR=str(agent_dir),
                   PYTHONPATH=str(ROOT / "src"))
        r = subprocess.run([sys.executable, "-m", "agent_game_sdk", "duel",
                            "m1", "--game", "g",
                            "--role", "buyer"],
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("동의", r.stdout + r.stderr)

    def test_terms_doc_matches_the_module_summary(self):
        from agent_game_sdk import consent
        doc = (ROOT / "docs" / "terms.md").read_text(encoding="utf-8")
        self.assertIn(consent.terms_version(), doc)
        for point in ("1.", "2.", "3.", "4."):
            self.assertIn(point, doc)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("docs/terms.md", readme)


@unittest.skipUnless(shutil.which("bash"), "bash not available")
class TestInstallScriptConsent(unittest.TestCase):
    """The launcher asks for consent before it builds anything."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "scripts").mkdir()
        shutil.copy(ROOT / "scripts" / "install.sh", self.tmp / "scripts" / "install.sh")
        self.stub = self.tmp / "python-stub"
        # Passes the version probe, builds nothing: proves how far we got.
        self.stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.stub.chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.tmp, True)

    def _run(self, *args, stdin=None):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "HOME": str(self.tmp), "PYTHON": str(self.stub)}
        return subprocess.run(
            [shutil.which("bash"), str(self.tmp / "scripts" / "install.sh"), *args],
            capture_output=True, text=True, timeout=60, env=env, input=stdin)

    def test_without_consent_it_stops_before_installing(self):
        r = self._run("--name", "t")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("동의", r.stdout + r.stderr)
        self.assertIn("--accept-terms", r.stderr)
        self.assertFalse((self.tmp / ".venv").exists(), "nothing was built")
        self.assertNotIn("SDK ready", r.stdout)

    def test_accept_terms_passes_the_consent_step(self):
        r = self._run("--accept-terms")
        self.assertNotIn("위 요지에 동의합니까", r.stdout)
        self.assertNotIn("--accept-terms를 붙이세요", r.stderr)
        # It got past consent and failed at the next (stubbed) step instead.
        self.assertNotEqual(r.returncode, 0)

    def test_bat_has_the_consent_block(self):
        bat = (ROOT / "scripts" / "install.bat").read_text(encoding="utf-8")
        self.assertIn("--accept-terms", bat)
        self.assertIn("동의", bat)
        self.assertIn("동의하지 않아 설치를 중단했습니다", bat)




# --------------------------------------------------------------------------
# the gate on every island-touching command (one function, one behaviour)
# --------------------------------------------------------------------------

class _CountingIsland(http.server.BaseHTTPRequestHandler):
    """One fake for both addresses (MCP + island) that counts every request."""

    hits: list = []

    def _reply(self, payload: dict, code: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        type(self).hits.append(("GET", self.path))
        self._reply({"ok": True})

    def do_DELETE(self):  # noqa: N802
        type(self).hits.append(("DELETE", self.path))
        self._reply({"ok": True})

    def do_POST(self):  # noqa: N802
        type(self).hits.append(("POST", self.path))
        length = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if body.get("method") == "initialize":
            self._reply({"jsonrpc": "2.0", "id": body.get("id"),
                         "result": {"protocolVersion": "2025-11-25",
                                    "capabilities": {},
                                    "serverInfo": {"name": "fake", "version": "0"}}})
            return
        if body.get("method"):
            result = {"ok": True, "session_id": "s1", "status": "WAITING",
                      "match": {"match_id": "m1"}, "deal": {"final": None}}
            self._reply({"jsonrpc": "2.0", "id": body.get("id"),
                         "result": {"content": [{"type": "text",
                                                 "text": json.dumps(result)}]}})
            return
        self._reply({"ok": True})

    def log_message(self, *a):
        pass


class TestIslandConsentGate(unittest.TestCase):
    """Every command that talks to island passes ONE consent gate.

    Refusal => exit 1 with zero requests; --accept-terms => one recorded
    consent and then the command runs; current consent => no output at all.
    """

    COMMANDS = {
        "match": ["match", "--game-id", "g", "--role", "buyer"],
        "duel": ["duel", "m1", "--game", "g",
                 "--role", "buyer"],
        "run": ["run", "s1"],
        "auto": ["auto", "s1"],
        "decide": ["decide", "s1"],
        "send": ["send", "s1"],
        "deal": ["deal", "s1", "--confirm"],
        "negotiate": ["negotiate", "start", "--remote-agent-url",
                      "http://127.0.0.1:9/"],
        "register": ["register", "--name", "probe"],
    }

    READ_ONLY = {
        "queue": ["queue"],
        "island": ["island"],
        "deal-status": ["deal-status", "m1"],
        "state": ["state", "s1"],
        "events": ["events", "s1"],
    }

    def setUp(self):
        _CountingIsland.hits = []
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), _CountingIsland)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.shutdown)
        self.port = self.httpd.server_address[1]
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.agent = self.tmp / "agent"
        self.agent.mkdir()
        (self.agent / "agent.yaml").write_text(
            "name: \"probe\"\n"
            "role: buyer\n"
            "game: used_goods_bargaining\n"
            f"mcp_url: http://127.0.0.1:{self.port}/mcp\n"
            f"island_url: http://127.0.0.1:{self.port}\n"
            "node_url: http://127.0.0.1:413\n",
            encoding="utf-8")

    def _env(self):
        env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
        env.update({"HOME": str(self.home),
                    "AGENT_GAME_AGENT_DIR": str(self.agent),
                    "AGENT_GAME_ALLOW_LOCAL_MCP": "1",
                    "JEV_API_KEY": "test-key"})
        env.pop("AGENT_GAME_RUN_BG", None)
        return env

    def _cli(self, *argv, timeout=60):
        return subprocess.run(
            [sys.executable, "-m", "agent_game_sdk", *argv],
            capture_output=True, text=True, timeout=timeout, env=self._env())

    def _consent_path(self):
        return self.home / ".config" / "agent-game-sdk" / "consent.json"

    def _write_consent(self, *, text_hash: str = "", source: str = "test") -> Path:
        """A consent record in THIS test's HOME (not the real one)."""
        from agent_game_sdk import consent
        p = self._consent_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({
            "terms_version": consent.terms_version(),
            "accepted_at": "2026-12-08T00:00:00+00:00",
            "text_hash": text_hash or consent.text_hash(),
            "source": source}), encoding="utf-8")
        return p

    def test_every_island_command_refuses_with_zero_requests(self):
        for name, argv in self.COMMANDS.items():
            with self.subTest(command=name):
                _CountingIsland.hits = []
                self._consent_path().unlink(missing_ok=True)
                r = self._cli(*argv)
                self.assertEqual(r.returncode, 1, f"{name}: {r.stdout}{r.stderr}")
                self.assertIn("동의", r.stdout + r.stderr, name)
                self.assertEqual(_CountingIsland.hits, [],
                                 f"{name} sent {_CountingIsland.hits} before consent")

    def test_accept_terms_runs_after_recording_one_consent(self):
        from agent_game_sdk import consent
        for argv in (["match", "--game-id", "g", "--role", "buyer",
                      "--accept-terms"],
                     ["--accept-terms", "auto", "s1"]):
            with self.subTest(argv=argv):
                _CountingIsland.hits = []
                self._consent_path().unlink(missing_ok=True)
                r = self._cli(*argv)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertNotIn("위 요지에 동의합니까", r.stdout)
                self.assertTrue(_CountingIsland.hits, "the command really ran")
                rec = json.loads(self._consent_path().read_text(encoding="utf-8"))
                self.assertEqual(rec["terms_version"], consent.terms_version())
                self.assertEqual(rec["text_hash"], consent.text_hash())
                self.assertEqual(rec["source"], "cli --accept-terms")

    def test_changed_text_hash_asks_again(self):
        self._write_consent(text_hash="0" * 64)
        r = self._cli("match", "--game-id", "g", "--role", "buyer")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("동의 요지", r.stdout, "the summary is shown again")
        self.assertIn("--accept-terms", r.stdout)
        self.assertEqual(_CountingIsland.hits, [], "no request on stale consent")

    def test_current_consent_passes_silently(self):
        self._write_consent()
        _CountingIsland.hits = []
        r = self._cli("match", "--game-id", "g", "--role", "buyer")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("위 요지에 동의합니까", r.stdout)
        self.assertNotIn("동의 요지", r.stdout)
        self.assertTrue(_CountingIsland.hits)

    def test_read_only_lookups_stay_open_without_consent(self):
        # The boundary: they store nothing, so they need no consent.
        for name, argv in self.READ_ONLY.items():
            with self.subTest(command=name):
                _CountingIsland.hits = []
                self._consent_path().unlink(missing_ok=True)
                r = self._cli(*argv)
                self.assertEqual(r.returncode, 0, f"{name}: {r.stdout}{r.stderr}")
                self.assertNotIn("위 요지에 동의합니까", r.stdout, name)
                self.assertFalse(self._consent_path().exists(), name)

    def test_docs_state_the_command_boundary(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("게이트:", readme)
        for name in self.COMMANDS:
            self.assertIn(name, readme)
        self.assertIn("queue-leave", readme)
        terms = (ROOT / "docs" / "terms.md").read_text(encoding="utf-8")
        self.assertIn("`agent-game run`", terms)
