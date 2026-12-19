"""Numbered target choice + automatic PATH registration pins."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_game_sdk import installer  # noqa: E402


class TestParseTargetChoice(unittest.TestCase):
    def test_single_and_multi(self):
        self.assertEqual(installer.parse_target_choice("1", []), ["opencode"])
        self.assertEqual(installer.parse_target_choice("1,3", []),
                         ["opencode", "codex"])
        self.assertEqual(installer.parse_target_choice("2 3", []),
                         ["claude", "codex"])

    def test_enter_is_detected(self):
        self.assertEqual(installer.parse_target_choice("", ["codex"]), ["codex"])
        self.assertEqual(installer.parse_target_choice("  ", []), [])

    def test_all_and_none_numbers(self):
        n = len(installer.TARGET_CHOICES)
        self.assertEqual(installer.parse_target_choice(str(n + 1), []),
                         [name for name, _ in installer.TARGET_CHOICES])
        self.assertEqual(installer.parse_target_choice(str(n + 2), ["codex"]), [])

    def test_garbage_rejected(self):
        for bad in ("opencode", "0", "99", "1,x"):
            self.assertIsNone(installer.parse_target_choice(bad, []), bad)


class TestPrompt(unittest.TestCase):
    def test_numbered_korean_prompt_and_pick(self):
        lines, answers = [], iter(["1,3"])
        picked = installer.prompt_for_targets(
            ask=lambda prompt: next(answers), detected=["opencode"],
            out=lines.append)
        self.assertEqual(picked, ["opencode", "codex"])
        text = "\n".join(lines)
        self.assertIn("1) OpenCode (감지됨)", text)
        self.assertIn("전부", text)
        self.assertIn("없음", text)

    def test_invalid_then_valid(self):
        answers = iter(["opencode", "2"])
        picked = installer.prompt_for_targets(
            ask=lambda prompt: next(answers), detected=[], out=lambda s: None)
        self.assertEqual(picked, ["claude"])


class TestResolveTargets(unittest.TestCase):
    def test_explicit_target_skips_prompt(self):
        with mock.patch.object(installer, "prompt_for_targets") as prompt:
            self.assertEqual(installer.resolve_targets("opencode"), ["opencode"])
            prompt.assert_not_called()

    def test_remembered_choice_not_reasked(self):
        receipt = {"targets": {"opencode": {}, "codex": {}}}
        with mock.patch.object(installer, "_load_receipt", return_value=receipt), \
                mock.patch.object(installer, "prompt_for_targets") as prompt:
            self.assertEqual(installer.resolve_targets("", is_tty=True),
                             ["opencode", "codex"])
            prompt.assert_not_called()

    def test_remembered_none_not_reasked_but_choose_forces(self):
        receipt = {"targets": {"sdk": {}}, "target_choice": "none"}
        with mock.patch.object(installer, "_load_receipt", return_value=receipt):
            self.assertEqual(installer.resolve_targets("", is_tty=True), [])
            with mock.patch.object(installer, "prompt_for_targets",
                                   return_value=["opencode"]) as prompt:
                self.assertEqual(
                    installer.resolve_targets("", is_tty=True, choose=True),
                    ["opencode"])
                prompt.assert_called_once()

    def test_first_install_tty_asks(self):
        with mock.patch.object(installer, "_load_receipt",
                               return_value={"targets": {}}), \
                mock.patch.object(installer, "prompt_for_targets",
                                  return_value=["claude"]) as prompt:
            self.assertEqual(installer.resolve_targets("", is_tty=True), ["claude"])
            prompt.assert_called_once()

    def test_noninteractive_takes_detected_never_hangs(self):
        with mock.patch.object(installer, "_load_receipt",
                               return_value={"targets": {}}), \
                mock.patch.object(installer, "detect_targets",
                                  return_value=["opencode", "codex"]), \
                mock.patch.object(installer, "prompt_for_targets") as prompt:
            self.assertEqual(installer.resolve_targets("", is_tty=False),
                             ["opencode", "codex"])
            prompt.assert_not_called()


class TestDetectAndPath(unittest.TestCase):
    def test_detect_by_home_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".config" / "opencode").mkdir(parents=True)
            (home / ".claude").mkdir()
            with mock.patch.dict(os.environ), \
                    mock.patch.object(installer.shutil, "which", return_value=None):
                os.environ.pop("PI_CODING_AGENT_DIR", None)
                self.assertEqual(installer.detect_targets(home),
                                 ["opencode", "claude"])

    def test_path_contains_idempotent(self):
        self.assertTrue(installer._path_contains(
            r"C:\Windows;C:\Users\x\AppData\Local\Programs\agent-game;",
            r"c:\users\x\appdata\local\programs\agent-game"))
        self.assertFalse(installer._path_contains(r"C:\Windows", r"C:\other"))

    def test_bat_registers_path_note_and_ascii_crlf(self):
        raw = (ROOT / "scripts" / "install.bat").read_bytes()
        self.assertTrue(all(b < 128 for b in raw))
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        text = raw.decode("ascii")
        self.assertIn("PATH was registered automatically", text)
        self.assertIn("NEW PowerShell window", text)
        self.assertIn("agent-game update", text)


class TestPiTarget(unittest.TestCase):
    def _no_pi_env(self):
        ctx = mock.patch.dict(os.environ)
        ctx.start()
        self.addCleanup(ctx.stop)
        os.environ.pop("PI_CODING_AGENT_DIR", None)

    def test_pi_is_numbered_choice_six(self):
        self.assertIn(("pi", "Pi"), installer.TARGET_CHOICES)
        self.assertEqual(installer.parse_target_choice("6", []), ["pi"])
        self.assertEqual(installer.resolve_targets("pi"), ["pi"])

    def test_pi_agent_dir_default_and_override(self):
        self._no_pi_env()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(Path, "home", return_value=home):
                self.assertEqual(installer.pi_agent_dir(),
                                 home / ".pi" / "agent")
            override = home / "custom-pi"
            with mock.patch.dict(os.environ,
                                 {"PI_CODING_AGENT_DIR": str(override)}):
                self.assertEqual(installer.pi_agent_dir(), override)

    def test_detect_pi_by_home_dir(self):
        self._no_pi_env()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".pi" / "agent").mkdir(parents=True)
            with mock.patch.object(installer.shutil, "which", return_value=None):
                self.assertEqual(installer.detect_targets(home), ["pi"])

    def test_detect_pi_by_env_override_and_multi_host_not_arbitrary(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".claude").mkdir()
            # Override dir need not exist yet; naming it is the signal.
            with mock.patch.dict(
                    os.environ,
                    {"PI_CODING_AGENT_DIR": str(home / "pi-config")}), \
                    mock.patch.object(installer.shutil, "which", return_value=None):
                detected = installer.detect_targets(home)
            # Both hosts are reported; Enter keeps both instead of
            # arbitrarily choosing one.
            self.assertEqual(detected, ["claude", "pi"])
            self.assertEqual(installer.parse_target_choice("", detected),
                             ["claude", "pi"])

    def test_detect_pi_by_executable(self):
        self._no_pi_env()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            which = lambda cmd: "/usr/bin/pi" if cmd == "pi" else None  # noqa: E731
            with mock.patch.object(installer.shutil, "which", side_effect=which):
                self.assertEqual(installer.detect_targets(home), ["pi"])

    def test_install_skill_pi_default_path_and_render(self):
        self._no_pi_env()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            with mock.patch.object(Path, "home", return_value=home):
                msg = installer.install_skill("pi")
                dest = home / ".pi" / "agent" / "skills" / "agent-game"
                self.assertIn(str(dest), msg)
                skill = (dest / "SKILL.md").read_text(encoding="utf-8")
                self.assertTrue((dest / "REQUIREMENTS_TEMPLATE.md").exists())
                removed = installer.remove_skill("pi")
            self.assertTrue(skill.startswith("---\nname: agent-game\n"))
            self.assertIn("description:", skill.split("---", 2)[1])
            self.assertIn("agent-game match --background", skill)
            self.assertIn("**Pi**", skill)
            self.assertIn("SKILL.md", removed)
            self.assertFalse((dest / "SKILL.md").exists())

    def test_install_skill_pi_respects_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "pi-config"
            with mock.patch.dict(os.environ,
                                 {"PI_CODING_AGENT_DIR": str(config)}):
                installer.install_skill("pi")
                dest = config / "skills" / "agent-game" / "SKILL.md"
                self.assertTrue(dest.exists())
                installer.remove_skill("pi")
                self.assertFalse(dest.exists())

    def test_pi_conn_is_skill_and_cli_only(self):
        self.assertIn("no MCP entry written for Pi",
                      installer.install_conn("pi", "https://example.invalid/mcp"))
        self.assertIn("nothing to remove", installer.remove_conn("pi"))

    @unittest.skipUnless(
        importlib.util.find_spec("httpx"),
        "CLI imports SDK deps (httpx); run in the SDK venv")
    def test_cli_target_choices_include_pi(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        for command in ("install", "uninstall", "update", "patch"):
            out = subprocess.run(
                [sys.executable, "-m", "agent_game_sdk", command, "--help"],
                capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("opencode,pi", out.stdout.replace(" ", ""), command)


if __name__ == "__main__":
    unittest.main()
