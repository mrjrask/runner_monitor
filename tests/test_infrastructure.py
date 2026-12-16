import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import ci_guard
import host_metrics
import register_runners
import runner_monitor


class InfrastructureTests(unittest.TestCase):
    def test_worker_policy_is_persistent_and_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "policy.json"
            self.assertEqual(ci_guard.worker_count(path, 15), 14)
            self.assertEqual(ci_guard.worker_count(path, 1), 1)
            path.write_text(json.dumps({'workers': 4, 'min_free_gib': 20}))
            self.assertEqual(ci_guard.worker_count(path, 15), 14)
            runner_monitor.save_workers(6, path, 15)
            self.assertEqual(ci_guard.worker_count(path, 15), 6)
            self.assertEqual(ci_guard.worker_count(path, 4), 3)
            for bad in (0, 15, 16, True, "5", None):
                with self.assertRaises(ValueError):
                    runner_monitor.save_workers(bad, path, 15)
            self.assertEqual(json.loads(path.read_text())["workers_override"], 6)
            runner_monitor.save_workers(14, path, 15)
            self.assertEqual(ci_guard.worker_count(path, 8), 7)
            self.assertIsNone(json.loads(path.read_text())["workers_override"])
            self.assertEqual(json.loads(path.read_text())["min_free_gib"], 20)

    def test_cleanup_only_ignored_build_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / ".gitignore").write_text(".build/\n")
            (root / ".build").mkdir()
            (root / ".build" / "generated").write_text("cache")
            (root / "personal.txt").write_text("keep")
            (root / ".build" / "tracked").write_text("keep tracked")
            subprocess.run(["git", "-C", str(root), "add", "-f", ".build/tracked"], check=True)
            ci_guard.clean(root)
            self.assertFalse((root / ".build" / "generated").exists())
            self.assertTrue((root / ".build" / "tracked").exists())
            self.assertTrue((root / "personal.txt").exists())

    def test_cleanup_retries_busy_directory(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            (root / ".build").mkdir()
            with patch.object(ci_guard.subprocess, "run", side_effect=[
                    Mock(returncode=1), Mock(returncode=0)]) as run, \
                    patch.object(ci_guard.time, "sleep") as sleep:
                self.assertTrue(ci_guard.clean(root))
                self.assertEqual(run.call_count, 2)
                sleep.assert_called_once_with(1)

    def test_cleanup_failure_does_not_replace_build_result(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            (root / ".build").mkdir()
            with patch.object(ci_guard.subprocess, "run", return_value=Mock(returncode=1)), \
                    patch.object(ci_guard.time, "sleep"):
                self.assertFalse(ci_guard.clean(root))
            with patch.object(ci_guard, "clean", return_value=False), \
                    patch.object(ci_guard, "require_space"), \
                    patch.object(ci_guard, "worker_count", return_value=3):
                for code in (0, 7):
                    self.assertEqual(ci_guard.run_locked(
                        root, ["python3", "-c", f"raise SystemExit({code})"],
                        10, 1, lock_dir=root), code)

    def test_cleanup_does_not_follow_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            outside = root / "personal"
            outside.mkdir()
            (outside / "keep").write_text("keep")
            (root / ".build").symlink_to(outside, target_is_directory=True)
            with patch.object(ci_guard.subprocess, "run") as run:
                self.assertTrue(ci_guard.clean(root))
                run.assert_not_called()
            self.assertTrue((outside / "keep").exists())

    def test_cache_settings_are_read_from_policy(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "policy.json"
            self.assertEqual(ci_guard.cache_settings(path), (True, 25, 20))
            path.write_text(json.dumps({"keep_build_caches": False, "low_free_gib": 40, "max_cache_gib": 8}))
            self.assertEqual(ci_guard.cache_settings(path), (False, 40, 8))
            path.write_text(json.dumps({"keep_build_caches": "no", "low_free_gib": 5, "max_cache_gib": 0}))
            self.assertEqual(ci_guard.cache_settings(path), (True, 25, 20))

    def test_caches_are_kept_while_space_and_size_allow(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            policy = root / "policy.json"
            roomy = Mock(free=200 * ci_guard.GIB)
            with patch.object(ci_guard.shutil, "disk_usage", return_value=roomy), \
                    patch.object(ci_guard, "allocated_cache_bytes", return_value=2 * ci_guard.GIB):
                self.assertIsNone(ci_guard.cleanup_reason(root, 10, policy))
            with patch.object(ci_guard.shutil, "disk_usage", return_value=Mock(free=20 * ci_guard.GIB)), \
                    patch.object(ci_guard, "allocated_cache_bytes", return_value=0):
                self.assertIn("below 25 GiB", ci_guard.cleanup_reason(root, 10, policy))
            with patch.object(ci_guard.shutil, "disk_usage", return_value=roomy), \
                    patch.object(ci_guard, "allocated_cache_bytes", return_value=30 * ci_guard.GIB):
                self.assertIn("above 20 GiB", ci_guard.cleanup_reason(root, 10, policy))
            with patch.object(ci_guard.shutil, "disk_usage", return_value=roomy), \
                    patch.object(ci_guard, "allocated_cache_bytes", return_value=None):
                self.assertIsNotNone(ci_guard.cleanup_reason(root, 10, policy))
            policy.write_text(json.dumps({"keep_build_caches": False}))
            self.assertEqual(ci_guard.cleanup_reason(root, 10, policy), "keep_build_caches is off")

    def test_run_locked_cleans_only_when_needed(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            for reason, calls in ((None, 0), ("low disk", 2)):
                with patch.object(ci_guard, "cleanup_reason", return_value=reason), \
                        patch.object(ci_guard, "measured_clean", return_value=True) as cleaned, \
                        patch.object(ci_guard, "require_space"), \
                        patch.object(ci_guard, "worker_count", return_value=1):
                    self.assertEqual(ci_guard.run_locked(root, ["python3", "-c", "pass"], 10, 1, lock_dir=root), 0)
                    self.assertEqual(cleaned.call_count, calls)

    def test_disk_metrics_deduplicate_volumes(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(len(host_metrics.disk_metrics([root, root])), 1)

    def test_lock_passes_worker_setting_to_child(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            with patch.object(ci_guard, "require_space"), patch.object(ci_guard, "worker_count", return_value=3):
                result = ci_guard.run_locked(root, ["python3", "-c",
                    f"import os; assert os.environ['CI_BUILD_WORKERS']=='3' and os.environ['PYTEST_XDIST_AUTO_NUM_WORKERS']=='3'; assert os.getpriority(os.PRIO_PROCESS, 0) >= {min(19, os.getpriority(os.PRIO_PROCESS, 0) + 5)}"],
                    10, 1, cleanup=False, lock_dir=root)
            self.assertEqual(result, 0)

    def test_registration_name_validation(self):
        self.assertEqual(register_runners.repository_name("ski", "mrjrask"), "mrjrask/ski")
        with self.assertRaises(ValueError):
            register_runners.repository_name("../ski", "mrjrask")


if __name__ == "__main__":
    unittest.main()
