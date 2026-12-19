"""License pins: Apache-2.0 text, NOTICE, packaging metadata, README line."""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TestLicense(unittest.TestCase):
    def test_apache_text_and_copyright(self):
        text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("Apache License", text)
        self.assertIn("Version 2.0, January 2004", text)
        self.assertIn("TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION", text)
        self.assertIn("Copyright 2026 jinx", text)
        self.assertNotIn("[yyyy]", text)
        self.assertGreaterEqual(len(text.splitlines()), 200)

    def test_notice_and_pyproject(self):
        notice = (ROOT / "NOTICE").read_text(encoding="utf-8")
        self.assertIn("agent-game-sdk", notice)
        self.assertIn("Copyright 2026 jinx", notice)
        py = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('license = {file = "LICENSE"}', py)
        self.assertIn("License :: OSI Approved :: Apache Software License", py)

    def test_readme_states_the_license_boundary(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("Apache-2.0", readme)
        self.assertIn("독점", readme)


