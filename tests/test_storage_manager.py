import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import os
import subprocess
import time

import ci_guard
import storage_manager as sm


class StorageTests(unittest.TestCase):
    def test_policy_preserves_workers_and_validates_thresholds(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ci-policy.json"
            sm.save_policy(path, {"workers": 6})
            sm.save_policy(path, {"low_free_gib": 40, "min_free_gib": 20})
            self.assertEqual(json.loads(path.read_text())["workers"], 6)
            self.assertEqual(ci_guard.configured_minimum(path), 20)
            with self.assertRaises(ValueError):
                sm.save_policy(path, {"min_free_gib": 50})
            self.assertEqual(sm.settings(path)["min_free_gib"], 20)

    def test_checkout_requires_matching_registered_repository(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            checkout = root / "_work" / "repo" / "repo"
            checkout.mkdir(parents=True)
            (root / ".runner").write_text(json.dumps({
                "GitHubUrl": "https://github.com/owner/repo", "WorkFolder": "_work"}))
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            subprocess.run(["git", "-C", str(checkout), "remote", "add", "origin",
                            "https://github.com/owner/repo"], check=True)
            guard = checkout / ".github/scripts/ci_guard.py"
            guard.parent.mkdir(parents=True)
            guard.write_text("# fixture")
            subprocess.run(["git", "-C", str(checkout), "add", str(guard)], check=True)
            runner = {"local": True, "repository_scoped": True,
                      "project": "owner/repo", "path": str(root)}
            self.assertEqual(sm.verified_checkout(runner), checkout)
            self.assertIsNone(sm.verified_checkout({**runner, "project": "owner/other"}))
            self.assertIsNone(sm.verified_checkout({**runner, "local": False}))
            subprocess.run(["git", "-C", str(checkout), "remote", "set-url", "origin",
                            "https://github.com/other/repo"], check=True)
            self.assertIsNone(sm.verified_checkout(runner))

    def test_expired_diagnostics_preserve_newest_and_unrelated_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            diag = root / "_diag"
            diag.mkdir()
            names = ["Runner_1.log", "Runner_2.log", "Worker_1.log", "Worker_2.log", "other.log"]
            for index, name in enumerate(names):
                p = diag / name
                p.write_text("fixture")
                stamp = time.time() - (30 - index) * 86400
                os.utime(p, (stamp, stamp))
            self.assertEqual({p.name for p, _ in sm.diagnostic_logs(root, 14)},
                             {"Runner_1.log", "Worker_1.log"})

    def test_cleanup_skips_active_or_unverified_runner(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            idle = Mock(return_value=False)
            manager = sm.Storage(root / "storage.sqlite3", root / "policy.json", idle)
            runner = {"id": "r", "manageable": True, "project": "owner/repo", "path": str(root)}
            with patch.object(sm, "LOCK_PATH", root / "build.lock"), \
                    patch.object(sm, "verified_checkout", return_value=root), \
                    patch.object(sm, "clean") as cleanup:
                manager.cleanup_idle([runner], sm.DEFAULTS, True)
                cleanup.assert_not_called()
            self.assertEqual(manager.get()["recovered_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
