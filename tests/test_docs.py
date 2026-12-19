"""Distribution docs pins: a short README, the demo slot, and one port story.

The island port is 8001 everywhere in code, so every doc says 8001 too — a
page that says 4000 sends a new user straight into a connection failure.
A LAN IP from the author's own network must never ship.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
DOCS = ROOT / "docs"


class TestReadme(unittest.TestCase):
    def setUp(self):
        self.text = README.read_text(encoding="utf-8")

    def test_is_short_and_starts_with_the_one_liner(self):
        lines = self.text.splitlines()
        self.assertLessEqual(len(lines), 70, f"README is {len(lines)} lines")
        self.assertTrue(lines[0].startswith("# "))

    def test_has_the_demo_slot(self):
        self.assertIn("docs/demo.gif", self.text)
        self.assertIn("DEMO", self.text)

    def test_both_installers_and_builtin_endpoints(self):
        """설치는 주소를 묻지 않는다 — 내장 기본값을 쓰고, 수동 수정·동기화 경로만 안내."""
        self.assertIn("install.sh", self.text)
        self.assertIn("install.bat", self.text)
        self.assertIn("endpoints.py", self.text)
        self.assertIn("--sync-urls", self.text)
        self.assertNotIn("--mcp-url https://<MCP호스트>", self.text)
        self.assertNotIn("--island-url https://<서버주소>", self.text)

    def test_points_at_the_detail_docs(self):
        for link in ("docs/install.md", "docs/private-access.md"):
            self.assertIn(link, self.text)
            self.assertTrue((ROOT / link).exists(), link)

    def test_no_author_lan_ip_and_no_port_4000(self):
        self.assertNotRegex(self.text, r"\b192\.168\.\d+\.\d+\b")
        self.assertNotIn(":4000", self.text)
        # 주소는 내장 기본값이라 README 가 접속 포트를 제시하지 않는다
        self.assertIn("endpoints.py", self.text)


class TestDocs(unittest.TestCase):
    def test_every_doc_uses_port_8001(self):
        files = [README, *DOCS.glob("*.md")]
        self.assertTrue(files, "no docs found")
        for f in files:
            text = f.read_text(encoding="utf-8")
            self.assertNotIn(":4000", text, f"{f.name} still says :4000")
            self.assertNotRegex(text, r"\b192\.168\.\d+\.\d+\b", f.name)

    def test_install_doc_covers_targets_update_and_removal(self):
        text = (DOCS / "install.md").read_text(encoding="utf-8")
        for token in ("hermes", "claude", "codex", "opencode", "openclaw",
                      "--target pi", "PI_CODING_AGENT_DIR", "~/.pi/agent",
                      "--rollback", "uninstall", "NODE_IDLE_TTL", "8001"):
            self.assertIn(token, text)

    def test_private_access_doc_covers_the_blocks(self):
        text = (DOCS / "private-access.md").read_text(encoding="utf-8")
        for token in ("agent-game-sdk-pub", "install.sh", "install.bat",
                      "agent-game update"):
            self.assertIn(token, text)

    def test_skills_file_mentions_the_session_start_check(self):
        skill = (ROOT / "src" / "agent_game_sdk" / "skill" / "SKILL.md").read_text(
            encoding="utf-8")
        self.assertIn("update --check --quiet", skill)
        self.assertIn("--decline", skill)
        self.assertIn("--rollback", skill)


class TestNoHardcodedServerDefaults(unittest.TestCase):
    def test_package_source_has_no_loopback_server_default(self):
        offenders = []
        for p in (ROOT / "src").rglob("*.py"):
            text = p.read_text(encoding="utf-8")
            for pat in ("127.0.0.1:8899", "127.0.0.1:8001"):
                if pat in text:
                    offenders.append(f"{p.relative_to(ROOT)}: {pat}")
        self.assertEqual(offenders, [])

    def test_install_script_has_no_python_311_pin(self):
        text = (ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"PY=.*python3\.11", text))
        self.assertIn("python3.13", text)


if __name__ == "__main__":
    unittest.main()
