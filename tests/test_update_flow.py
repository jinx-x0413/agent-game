"""Update flow pins (H1-H8): single version source, 6h check cache, quiet
session-start output, decline memory, postpone-while-running, auth failure,
and rollback bookkeeping.

Network and the real checkout are mocked; the update/rollback end-to-end run
is covered by the scratch-clone verification noted in the handoff report.
"""
from __future__ import annotations

import json
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_game_sdk import updates


class _Tmp(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.addCleanup(self._td.cleanup)

    def patch_paths(self):
        from agent_game_sdk import installer
        cache = mock.patch.object(updates, "CACHE", self.tmp / "update-check.json")
        receipt = mock.patch.object(installer, "RECEIPT", self.tmp / "receipt.json")
        cache.start()
        receipt.start()
        self.addCleanup(cache.stop)
        self.addCleanup(receipt.stop)
        installer._save_receipt({"version": "0.4.0", "targets": {}})


class TestVersionSource(unittest.TestCase):
    def test_version_json_is_the_only_literal(self):
        from agent_game_sdk import __version__

        pkg = Path(__file__).resolve().parents[1] / "src" / "agent_game_sdk"
        data = json.loads((pkg / "version.json").read_text(encoding="utf-8"))
        self.assertEqual(data["version"], __version__)
        self.assertNotIn("__version__ = \"", (pkg / "__init__.py").read_text(encoding="utf-8"))
        pyproject = (pkg.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('dynamic = ["version"]', pyproject)
        self.assertIn("src/agent_game_sdk/version.json", pyproject)
        self.assertNotRegex(pyproject, r'(?m)^version\s*=\s*"')

    def test_check_reports_python_requirement_and_interpreter(self):
        from agent_game_sdk import updates as _u

        line = _u._python_line()
        self.assertIn("requires >=3.11", line)
        self.assertIn("running 3.", line)


class TestCheckCache(_Tmp):
    def test_second_check_uses_cache_and_skips_git(self):
        self.patch_paths()
        calls = []

        def fake_git(args, cwd, timeout=60.0):
            calls.append(args)
            if args[0] == "rev-parse":
                return 0, "abcdef1"
            if args[0] == "ls-remote":
                return 0, "abcdef1\trefs/heads/main"
            return 1, ""

        with mock.patch.object(updates, "_git", side_effect=fake_git), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp):
            first = updates.check_update(use_cache=False)
            self.assertEqual(first["status"], "up-to-date")
            n = len(calls)
            second = updates.check_update()
            self.assertEqual(len(calls), n, "a cached check must not call git again")
        self.assertIn("cached", second)

    def test_failed_probe_is_cached_briefly(self):
        self.patch_paths()

        def fake_git(args, cwd, timeout=60.0):
            if args[0] == "rev-parse":
                return 0, "abcdef1"
            return 1, "fatal: unable to access: 403"

        with mock.patch.object(updates, "_git", side_effect=fake_git), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp):
            first = updates.check_update(use_cache=False)
            self.assertEqual(first["status"], "unknown")
            cache = json.loads((self.tmp / "update-check.json").read_text())
            self.assertEqual(cache["status"], "unknown")
            # older than FAIL_TTL: probed again
            cache["at"] = time.time() - (updates.FAIL_TTL + 5)
            (self.tmp / "update-check.json").write_text(json.dumps(cache))
            second = updates.check_update()
        self.assertEqual(second["status"], "unknown")

    def test_available_when_remote_moved_ahead(self):
        self.patch_paths()

        def fake_git(args, cwd, timeout=60.0):
            if args[0] == "rev-parse":
                return 0, "abcdef1"
            if args[0] == "ls-remote":
                return 0, "1234567\trefs/heads/main"
            if args[0] == "cat-file":
                return 0, ""
            if args[0] == "merge-base":
                # HEAD is an ancestor of the remote, the reverse is not true
                return (1 if args[2] == "1234567" else 0), ""
            if args[0] == "show":
                return 0, '{"version": "0.4.1"}'
            return 1, ""

        with mock.patch.object(updates, "_git", side_effect=fake_git), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp):
            res = updates.check_update(use_cache=False, quiet=True)
        self.assertEqual(res["status"], "available")
        self.assertEqual(res["remote_version"], "v0.4.1")

    def test_diverged_is_not_reported_as_update(self):
        self.patch_paths()

        def fake_git(args, cwd, timeout=60.0):
            if args[0] == "rev-parse":
                return 0, "abcdef1"
            if args[0] == "ls-remote":
                return 0, "1234567\trefs/heads/main"
            if args[0] == "cat-file":
                return 0, ""
            if args[0] == "merge-base":
                return 1, ""  # neither is an ancestor of the other
            return 1, ""

        with mock.patch.object(updates, "_git", side_effect=fake_git), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp):
            res = updates.check_update(use_cache=False, quiet=True)
        self.assertEqual(res["status"], "diverged")

    def test_quiet_does_not_wait_on_the_server(self):
        self.patch_paths()
        touched = []

        class Client:
            def __init__(self, *a, **k):
                touched.append(1)

            def island_status(self):
                raise AssertionError("quiet check must not contact the server")

        with mock.patch.object(updates, "_git",
                               side_effect=lambda a, c, timeout=60.0:
                               (0, "abc") if a[0] == "rev-parse" else (0, "abc\tref")), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp), \
             mock.patch("agent_game_sdk.client.AgentGameClient", Client):
            updates.check_update(use_cache=False, quiet=True)
        self.assertEqual(touched, [])


class TestDecline(_Tmp):
    def test_decline_is_remembered_and_surfaced(self):
        self.patch_paths()
        out = updates.decline_update("0.4.1")
        self.assertIn("0.4.1", out["declined"])

        def fake_git(args, cwd, timeout=60.0):
            if args[0] == "rev-parse":
                return 0, "abcdef1"
            return 0, "1234567\trefs/heads/main"

        with mock.patch.object(updates, "_git", side_effect=fake_git), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp):
            res = updates.check_update(use_cache=False, quiet=True)
        self.assertEqual(res.get("declined"), "0.4.1")


class TestApplyGuards(_Tmp):
    def test_live_run_postpones_update_without_touching_git(self):
        self.patch_paths()
        called = []

        def fake_git(args, cwd, timeout=60.0):
            called.append(args)
            return 1, "should not be called"

        with mock.patch.object(updates, "_live_runs", return_value=["s42"]), \
             mock.patch.object(updates, "_git", side_effect=fake_git), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp):
            res = updates.update()
        self.assertEqual(res["update"], "postponed")
        self.assertIn("s42", res["reason"])
        self.assertEqual(called, [])

    def test_private_repo_auth_failure_is_final(self):
        self.patch_paths()
        pulls = []

        def fake_git(args, cwd, timeout=60.0):
            if args[0] == "rev-parse":
                return 0, "HEADSHA"
            if args[0] == "ls-remote":
                return 0, "1234567\trefs/heads/main"
            if args[0] == "cat-file":
                return 1, ""
            if args[0] == "merge-base":
                return 0, ""
            if args[0] == "pull":
                pulls.append(args)
                return 128, "fatal: Authentication failed for 'https://github.com/x/y'"
            return 1, ""

        with mock.patch.object(updates, "_live_runs", return_value=[]), \
             mock.patch.object(updates, "_git", side_effect=fake_git), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp):
            res = updates.update()
        self.assertEqual(res["update"], "unavailable")
        self.assertIn("operator", res["reason"])
        self.assertIn("not retried", res["note"])
        self.assertEqual(len(pulls), 1, "an auth failure must not be retried")

    def test_auth_markers(self):
        for text in ("fatal: Authentication failed", "could not read Username",
                     "remote: Permission denied", "repository not found",
                     "fatal: could not read Password for ...: terminal prompts disabled",
                     "The requested URL returned error: 403"):
            self.assertTrue(updates._looks_like_auth_failure(text), text)
        self.assertFalse(updates._looks_like_auth_failure("Already up to date."))

    def test_rollback_without_recorded_commit(self):
        self.patch_paths()
        with mock.patch.object(updates, "_repo_root", return_value=self.tmp):
            res = updates.rollback()
        self.assertIn("nothing recorded", res["rollback"])

    def test_rollback_refuses_dirty_checkout(self):
        self.patch_paths()
        from agent_game_sdk import installer
        installer._save_receipt({"version": "0.4.1", "targets": {},
                                 "previous": {"commit": "abc1234",
                                              "version": "0.4.0"}})

        def fake_git(args, cwd, timeout=60.0):
            if args[0] == "status":
                return 0, " M src/x.py"
            return 0, ""

        with mock.patch.object(updates, "_git", side_effect=fake_git), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp):
            res = updates.rollback()
        self.assertIn("local changes", res["rollback"])


class TestCurrentBranchUpdate(_Tmp):
    def test_ref_defaults_to_current_branch(self):
        def fake_git(args, cwd, timeout=60.0):
            if args[:2] == ["rev-parse", "--abbrev-ref"]:
                return 0, "dev"
            return 1, ""
        with mock.patch.object(updates, "_git", side_effect=fake_git):
            self.assertEqual(updates._resolve_ref(self.tmp, None), "dev")
            self.assertEqual(updates._resolve_ref(self.tmp, "release"), "release")

    def test_dirty_checkout_refuses_without_pull(self):
        self.patch_paths()
        pulls = []
        def fake_git(args, cwd, timeout=60.0):
            if args[:2] == ["rev-parse", "--abbrev-ref"]:
                return 0, "dev"
            if args[0] == "status":
                return 0, " M src/agent_game_sdk/client.py"
            if args[0] == "pull":
                pulls.append(args)
            return 0, ""
        with mock.patch.object(updates, "_live_runs", return_value=[]), \
             mock.patch.object(updates, "_git", side_effect=fake_git), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp):
            res = updates.update()
        self.assertIn("로컬 변경", res["update"])
        self.assertEqual(pulls, [])

    def test_up_to_date_still_syncs_config_and_endpoints(self):
        self.patch_paths()
        (self.tmp / "config.yaml").write_text(
            'island_url: "https://x.example/island"\n'
            'mcp_url: "https://x.example/mcp"\n'
            'endpoints_version: "2026-12-12.1"\n', encoding="utf-8")
        def fake_git(args, cwd, timeout=60.0):
            if args[:2] == ["rev-parse", "--abbrev-ref"]:
                return 0, "dev"
            if args[0] == "status":
                return 0, ""
            if args[0] == "rev-parse":
                return 0, "abcdef1"
            if args[0] == "ls-remote":
                return 0, "abcdef1\trefs/heads/dev"
            return 0, ""
        with mock.patch.object(updates, "_live_runs", return_value=[]), \
             mock.patch.object(updates, "_git", side_effect=fake_git), \
             mock.patch.object(updates, "_repo_root", return_value=self.tmp), \
             mock.patch.object(updates, "sync_endpoints",
                               return_value={"endpoints": "ok"}):
            res = updates.update()
        self.assertIn("이미 최신", res["update"])
        self.assertEqual(res["branch"], "dev")
        self.assertEqual(res["endpoints_version"], "2026-12-12.1")
        bundled = self.tmp / "src" / "agent_game_sdk" / "config.yaml"
        self.assertEqual(bundled.read_text(encoding="utf-8"),
                         (self.tmp / "config.yaml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
