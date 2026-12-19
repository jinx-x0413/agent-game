"""Launcher pins: python discovery (3.13 -> 3.12 -> 3.11 -> python3), a clear
stop below 3.11, and the Windows batch launcher's Windows-only assumptions.

No network, no venv: the real end-to-end install is opt-in, because it builds
a venv and pulls dependencies:

    AGENT_GAME_INSTALL_E2E=1 python -m unittest tests.test_install_script -v
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SH = ROOT / "scripts" / "install.sh"
BAT = ROOT / "scripts" / "install.bat"
BASH = shutil.which("bash") or "bash"


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)


@unittest.skipUnless(shutil.which("bash"), "bash not available")
class TestInstallSh(unittest.TestCase):
    def _run(self, *args, env=None):
        base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tempfile.gettempdir()}
        if env:
            base.update(env)
        return subprocess.run([BASH, str(SH), *args],
                              capture_output=True, text=True, timeout=60,
                              env=base)

    def test_bash_syntax(self):
        r = subprocess.run([BASH, "-n", str(SH)], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_help_states_prereqs_and_flags(self):
        r = self._run("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Python 3.11+", r.stdout)
        self.assertIn("--mcp-url", r.stdout)
        self.assertIn("--island-url", r.stdout)
        self.assertIn("install.bat", r.stdout)

    def test_missing_interpreter_stops_with_install_hint(self):
        r = self._run(env={"PYTHON": "/nonexistent/python3.12"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Python 3.11", r.stderr)
        self.assertIn("brew install", r.stderr)

    def test_too_old_interpreter_stops_before_creating_venv(self):
        cfg = ROOT / ".venv" / "pyvenv.cfg"
        before = cfg.stat().st_mtime_ns if cfg.exists() else None
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp) / "python-old"
            _stub(old, "exit 1")  # fails the version probe
            r = self._run("--skip-register", env={"PYTHON": str(old)})
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("3.11", r.stderr)
        after = cfg.stat().st_mtime_ns if cfg.exists() else None
        self.assertEqual(before, after,
                         "install.sh must not scaffold/replace a venv with a "
                         "rejected interpreter")

    def test_prefers_newest_interpreter_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.log"
            for name in ("python3.13", "python3.12"):
                _stub(Path(tmp) / name,
                      f'echo "$(basename "$0")" >> "{log}"\nexit 1')
            r = self._run(env={"PATH": f"{tmp}:/usr/bin:/bin", "PYTHON": ""})
            self.assertNotEqual(r.returncode, 0)
            called = log.read_text(encoding="utf-8").split()
            self.assertEqual(called[0], "python3.13",
                             f"expected 3.13 first, got {called}")

    def test_falls_through_to_next_when_newest_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "calls.log"
            _stub(Path(tmp) / "python3.12",
                  f'echo python3.12 >> "{log}"\nexit 1')
            r = self._run(env={"PATH": f"{tmp}:/usr/bin:/bin", "PYTHON": ""})
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("python3.12", log.read_text(encoding="utf-8"))


class TestInstallBat(unittest.TestCase):
    """Static pins: the batch launcher must use the Windows venv layout and
    never assume the POSIX ~/.local/bin link (no Windows here to execute it)."""

    def test_uses_scripts_dir_and_py_launcher(self):
        text = BAT.read_text(encoding="utf-8")
        self.assertIn("\\.venv\\Scripts\\python.exe", text)
        self.assertIn("where py", text)
        self.assertIn("where python", text)
        self.assertIn("%PYTHON%", text)
        self.assertIn("sys.version_info>=(3,11)", text)
        self.assertIn("agent_game_sdk install %*", text)

    def test_crlf_line_endings(self):
        raw = BAT.read_bytes()
        self.assertIn(b"\r\n", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))

    def test_no_posix_only_paths(self):
        for bad in (".venv/bin", "~/.local/bin"):
            self.assertNotIn(bad, BAT.read_text(encoding="utf-8"))


@unittest.skipUnless(os.environ.get("AGENT_GAME_INSTALL_E2E") == "1",
                     "set AGENT_GAME_INSTALL_E2E=1 (builds a venv, needs network)")
class TestInstallEndToEnd(unittest.TestCase):
    def test_skip_register_on_this_interpreter(self):
        """Plan item 11: `install.sh --skip-register` must succeed on the
        interpreter that is actually installed here (3.12, no 3.11)."""
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items()
                   if not k.lower().startswith(("agent_game", "jev", "llm"))}
            env["HOME"] = tmp
            env["PYTHON"] = shutil.which("python3.12") or shutil.which("python3")
            env["AGENT_GAME_AGENT_DIR"] = str(Path(tmp) / "agent")
            r = subprocess.run([BASH, str(SH), "--skip-register"],
                               capture_output=True, text=True, timeout=900,
                               env=env, cwd=str(ROOT))
            self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
            self.assertIn("[agent]", r.stdout)
            self.assertIn("[register] skipped (--skip-register)", r.stdout)
            self.assertTrue((Path(tmp) / "agent" / "agent.yaml").exists())
            self.assertIn("python: 3.", r.stdout)


if __name__ == "__main__":
    unittest.main()
