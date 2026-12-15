import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ci_guard import Progress
from runner_monitor import active_progress


class ProgressTests(unittest.TestCase):
    def test_percent_and_count_are_distinct(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {
                "RUNNER_TEMP": d, "GITHUB_ACTIONS": "true"}):
            p = Progress()
            p.update("Waiting for shared build slot")
            self.assertIsNone(json.loads(p.path.read_text())["percent"])
            p.line("[gw0] PASSED tests/test_demo.py::test_case [ 42%]")
            state = json.loads(p.path.read_text())
            self.assertEqual((state["percent"], state["kind"]), (42, "tests"))
            p.line("CI_PROGRESS 1/3 Building app")
            state = json.loads(p.path.read_text())
            self.assertEqual((state["percent"], state["kind"]), (33, "phases"))
            p.line("Test Case '-[Suite testExample]' passed (0.01 seconds).")
            p.line("Test Case '-[Suite testExample]' passed (0.01 seconds).")
            state = json.loads(p.path.read_text())
            self.assertEqual((state["completed"], state["percent"], state["kind"]), (1, None, "count"))
            p.close()
            self.assertFalse(p.path.exists())

    def test_snapshot_rejects_stale_progress(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            temp = root / "_work" / "_temp"
            temp.mkdir(parents=True)
            path = temp / "runner-monitor-progress.json"
            now = time.time()
            data = {"pid": 123, "started": now, "phase": "pytest tests",
                    "kind": "tests", "percent": 50}
            path.write_text(json.dumps(data))
            rows = {123: (1, 0, 0, "python3 .github/scripts/ci_guard.py")}
            self.assertEqual(active_progress(root, {}, {"started": now}, rows)["percent"], 50)
            self.assertIsNone(active_progress(root, {}, {"started": now + 10}, rows))
            self.assertIsNone(active_progress(root, {}, {"started": now}, {}))
            self.assertIsNone(active_progress(root, {}, None, rows))

if __name__ == "__main__":
    unittest.main()
