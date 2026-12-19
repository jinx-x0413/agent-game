"""private.md 선호 기록 계약 고정 (stdlib unittest — 추가 의존성 없음).

agent_game_mcp/preferences.py 와 같은 파일의 사본이다(두 패키지는 서로 import
하지 않는다). 그래서 규칙 표와 동작을 여기서도 그대로 고정한다. 한쪽만 바뀌면
두 저장소 테스트가 같이 깨진다.

추가로 여기서만 보는 것:
- `agent-game private add|list` CLI (직접 쓰기 / --via-mcp 실패 안내)
- `agent-game init` 이 만드는 private.md 안내(선호는 private add 로)
- install 이 로컬 MCP config 의 agent_dir 를 이 디렉터리로 맞춘다
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_game_sdk import preferences as prefs

# 규칙 표의 사본 — 한쪽만 바뀌면 두 저장소 테스트가 같이 깨진다.
EXPECTED_ROLE_TERMS = (
    "role", "buyer", "seller", "바이어", "셀러", "구매자", "판매자",
    "매수자", "매도자", "역할",
)
EXPECTED_FIELD_TERMS = (
    "price", "unit_price", "min_price", "max_price", "budget", "max_turns",
    "soft_min", "soft_max", "hard_min", "hard_max", "constraint",
    "constraints", "initial_state", "terms_schema", "batna", "walk-away",
    "walkaway", "가격", "예산", "최저가", "최고가", "상한", "하한",
    "목표가", "최대 턴",
)
USER_BODY = "# 내 협상 노트\n\n## 목표\n조용한 상대와 빠르게 끝내고 싶다.\n"


def _closed_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class _Tmp(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.dir = Path(self._dir.name)
        self.path = self.dir / "private.md"

    def tearDown(self) -> None:
        self._dir.cleanup()

    def _text(self) -> str:
        return self.path.read_text(encoding="utf-8")


class TestRuleTable(_Tmp):
    def test_role_table_is_pinned(self):
        self.assertEqual(prefs.ROLE_TERMS, EXPECTED_ROLE_TERMS)
        self.assertEqual(prefs.FIELD_TERMS, EXPECTED_FIELD_TERMS)
        self.assertEqual(prefs.FORBIDDEN_TERMS,
                         EXPECTED_ROLE_TERMS + EXPECTED_FIELD_TERMS)

    def test_markers_sections_and_caps_are_pinned(self):
        self.assertEqual(prefs.MANAGED_START, "<!-- agent-game:preferences:start -->")
        self.assertEqual(prefs.MANAGED_END, "<!-- agent-game:preferences:end -->")
        self.assertEqual(prefs.DEFAULT_SECTION, "관찰된 선호")
        self.assertEqual(prefs.SECTIONS,
                         ("관찰된 선호", "말하지 않았지만 드러난 성향",
                          "협상 화법에서의 호불호"))
        self.assertEqual(prefs.MAX_ITEMS, 200)
        self.assertEqual(prefs.MAX_BYTES, 8192)


class TestAdd(_Tmp):
    def test_new_file_gets_rule_header_and_managed_block(self):
        res = prefs.add(self.path, "직감적으로 짧은 협상 반복을 좋아함",
                        today="2026-12-10")
        self.assertTrue(res["added"])
        self.assertTrue(res["created"])
        text = self._text()
        self.assertIn("주관적 선호", text)
        self.assertIn("agent.yaml", text)
        self.assertIn("constraints.json", text)
        self.assertIn("agent-game private add", text)   # 안내 한 줄
        self.assertIn("## 관찰된 선호", text)

    def test_user_prose_is_preserved_and_block_goes_to_the_end(self):
        self.path.write_text(USER_BODY, encoding="utf-8")
        prefs.add(self.path, "명분을 앞세우는 화법에 약함", today="2026-12-10")
        text = self._text()
        self.assertTrue(text.startswith(USER_BODY))
        self.assertLess(text.index(prefs.MANAGED_START), len(text))

    def test_duplicate_whitespace_and_case_insensitive(self):
        prefs.add(self.path, "직감적으로  짧은 협상 반복을 좋아함", today="2026-12-10")
        before = self._text()
        res = prefs.add(self.path, "직감적으로 짧은 협상 반복을 좋아함",
                        today="2026-12-11")
        self.assertTrue(res["duplicate"])
        self.assertFalse(res["added"])
        self.assertEqual(self._text(), before)

    def test_role_and_number_notes_are_refused_without_writing(self):
        self.path.write_text(USER_BODY, encoding="utf-8")
        for note in ("나는 셀러 쪽이 편하다", "buyer 로 협상할 때 더 편하다",
                     "max_turns 는 5가 좋다", "예산을 아끼는 상대를 좋아함"):
            with self.assertRaises(prefs.PreferenceError) as ctx:
                prefs.add(self.path, note)
            self.assertEqual(ctx.exception.code, "role_or_numeric_rejected")
        self.assertEqual(self._text(), USER_BODY)

    def test_secret_looking_values_are_refused(self):
        with self.assertRaises(prefs.PreferenceError) as ctx:
            prefs.add(self.path, "내 키 sk-" + "a" * 32)
        self.assertEqual(ctx.exception.code, "secret_rejected")

    def test_half_present_marker_is_refused_and_file_is_untouched(self):
        broken = "본문\n" + prefs.MANAGED_START + "\n## 관찰된 선호\n"
        self.path.write_text(broken, encoding="utf-8")
        with self.assertRaises(prefs.PreferenceError) as ctx:
            prefs.add(self.path, "조용한 상대를 선호함")
        self.assertEqual(ctx.exception.code, "malformed_markers")
        self.assertEqual(self._text(), broken)

    def test_oldest_dated_items_are_trimmed_first(self):
        self.path.write_text(USER_BODY, encoding="utf-8")
        prefs.add(self.path, "오래된 선호", today="2025-01-01")
        for i in range(prefs.MAX_ITEMS):
            prefs.add(self.path, f"선호 {i}", today="2026-12-10")
        listing = prefs.list_notes(self.path)
        self.assertLessEqual(listing["total"], prefs.MAX_ITEMS)
        self.assertNotIn("오래된 선호", json.dumps(listing, ensure_ascii=False))
        self.assertTrue(self._text().startswith(USER_BODY))


class TestAtomicWrite(_Tmp):
    def test_mode_is_preserved(self):
        self.path.write_text(USER_BODY, encoding="utf-8")
        os.chmod(self.path, 0o640)
        prefs.add(self.path, "짧은 협상을 좋아함", today="2026-12-10")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)

    def test_new_file_is_0600(self):
        prefs.add(self.path, "짧은 협상을 좋아함", today="2026-12-10")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_failed_replace_leaves_the_original_and_no_temp_file(self):
        self.path.write_text(USER_BODY, encoding="utf-8")
        with mock.patch.object(prefs.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                prefs.add(self.path, "짧은 협상을 좋아함", today="2026-12-10")
        self.assertEqual(self._text(), USER_BODY)
        self.assertEqual([p.name for p in self.dir.iterdir()], ["private.md"])


class TestAgentDirSetting(_Tmp):
    def test_unset_agent_dir_is_an_error_not_a_guess(self):
        with self.assertRaises(prefs.PreferenceError) as ctx:
            prefs.resolve_agent_dir("")
        self.assertEqual(ctx.exception.code, "agent_dir_not_configured")

    def test_missing_directory_is_refused(self):
        with self.assertRaises(prefs.PreferenceError) as ctx:
            prefs.resolve_agent_dir(str(self.dir / "nope"))
        self.assertEqual(ctx.exception.code, "agent_dir_missing")


class TestBodyMigrationWarning(_Tmp):
    """예전 private.md 본문의 역할 문구는 지우지 않고 알려만 준다."""

    def test_body_role_line_is_reported_not_edited(self):
        body = ("# 규칙: 역할(buyer/seller)은 agent.yaml\n"
                "\n## Goal\n나는 셀러 협상이 편하다\n<!-- 주석 안 바이어 -->\n")
        self.path.write_text(body, encoding="utf-8")
        warnings = prefs.list_notes(self.path)["body_warnings"]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["line"], 4)
        self.assertEqual(warnings[0]["term"], "셀러")
        self.assertEqual(self._text(), body)

    def test_template_header_and_examples_are_not_warnings(self):
        template = (Path(prefs.__file__).resolve().parent
                    / "agent_template" / "private.md")
        self.assertEqual(prefs.warn_body_roles(template), [])

    def test_managed_items_are_not_scanned_again(self):
        prefs.add(self.path, "짧은 협상을 좋아함", today="2026-12-10")
        self.assertEqual(prefs.warn_body_roles(self.path), [])


class TestCli(_Tmp):
    def _env(self, **extra: str) -> dict:
        env = dict(os.environ)
        env.update({"AGENT_GAME_AGENT_DIR": str(self.dir),
                    "AGENT_GAME_SKIP_UPDATE_CHECK": "1",
                    "AGENT_GAME_MCP_CONFIG": str(self.dir / "no-mcp-config.yaml")})
        env.update(extra)
        return env

    def _run(self, *args: str, **extra: str):
        return subprocess.run([sys.executable, "-m", "agent_game_sdk", *args],
                              cwd=str(self.dir), env=self._env(**extra),
                              capture_output=True, text=True, timeout=120)

    def test_init_private_md_guides_to_private_add(self):
        res = self._run("init")
        self.assertEqual(res.returncode, 0, res.stderr)
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("agent-game private add", text)
        self.assertIn("agent.yaml", text)
        self.assertIn(prefs.MANAGED_START, text)
        self.assertIn("상대에게 절대 가지 않는다", text)

    def test_add_then_list_then_duplicate(self):
        first = self._run("private", "add", "직감적으로 짧은 협상 반복을 좋아함")
        self.assertEqual(first.returncode, 0, first.stderr)
        added = json.loads(first.stdout)
        self.assertTrue(added["added"])
        second = self._run("private", "add", "직감적으로  짧은 협상 반복을 좋아함")
        self.assertTrue(json.loads(second.stdout)["duplicate"])
        listed = json.loads(self._run("private", "list").stdout)
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["sections"]["관찰된 선호"][0]["note"],
                         "직감적으로 짧은 협상 반복을 좋아함")

    def test_cli_refuses_role_note_with_the_reason(self):
        res = self._run("private", "add", "나는 셀러다")
        self.assertEqual(res.returncode, 1)
        self.assertIn("role_or_numeric_rejected", res.stdout)
        self.assertIn("agent.yaml", res.stdout)
        self.assertFalse(self.path.exists())

    def test_cli_without_agent_dir_says_run_init(self):
        env_dir = self.dir / "missing"
        res = self._run("private", "add", "짧은 협상을 좋아함",
                        **{"AGENT_GAME_AGENT_DIR": str(env_dir)})
        self.assertEqual(res.returncode, 1)
        self.assertIn("agent-game init", res.stdout)

    def test_cli_warns_about_a_role_line_left_in_the_body(self):
        self.path.write_text("## Goal\n나는 바이어 협상이 편하다\n", encoding="utf-8")
        res = self._run("private", "list")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("역할 문구", res.stderr)
        self.assertIn("바이어", res.stderr)
        self.assertEqual(self.path.read_text(encoding="utf-8"),
                         "## Goal\n나는 바이어 협상이 편하다\n")

    def test_via_mcp_failure_points_back_at_local_write(self):
        port = _closed_port()
        res = self._run("private", "add", "짧은 협상을 좋아함", "--via-mcp",
                        **{"AGENT_GAME_MCP_URL": f"http://127.0.0.1:{port}/mcp",
                           "AGENT_GAME_ALLOW_LOCAL_MCP": "1"})
        self.assertEqual(res.returncode, 1)
        self.assertIn("MCP 도구 호출 실패", res.stdout)
        self.assertIn("--via-mcp 없이", res.stdout)


class TestInstallWiring(_Tmp):
    """install 이 로컬 MCP config 의 agent_dir 를 이 디렉터리로 맞춘다."""

    def setUp(self) -> None:
        super().setUp()
        self.config = self.dir / "config.yaml"

    def _sync(self) -> str:
        from agent_game_sdk import installer
        with mock.patch.dict(os.environ,
                             {"AGENT_GAME_MCP_CONFIG": str(self.config)}):
            return installer.sync_mcp_agent_dir(self.dir)

    def test_missing_config_is_skipped_not_created(self):
        message = self._sync()
        self.assertIn("skipped", message)
        self.assertFalse(self.config.exists())

    def test_existing_config_gets_one_key_and_keeps_the_rest(self):
        self.config.write_text("game: used_goods_bargaining\n"
                               "# 주석은 남는다\nrole: buyer\n", encoding="utf-8")
        message = self._sync()
        self.assertIn("added", message)
        text = self.config.read_text(encoding="utf-8")
        self.assertIn(f'agent_dir: "{self.dir}"', text)
        self.assertIn("# 주석은 남는다", text)
        self.assertIn("role: buyer", text)
        self.assertEqual(text.count("agent_dir:"), 1)

    def test_second_run_is_idempotent(self):
        self.config.write_text(f'agent_dir: "{self.dir}"\n', encoding="utf-8")
        before = self.config.read_text(encoding="utf-8")
        self.assertIn("ok", self._sync())
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)

    def test_stale_value_is_replaced(self):
        self.config.write_text("agent_dir: /somewhere/else\nport: 8899\n",
                               encoding="utf-8")
        self.assertIn("updated", self._sync())
        text = self.config.read_text(encoding="utf-8")
        self.assertIn(f'agent_dir: "{self.dir}"', text)
        self.assertIn("port: 8899", text)


if __name__ == "__main__":
    unittest.main()
