import unittest
from unittest.mock import Mock
import runner_monitor as rm


class QueueTests(unittest.TestCase):
    def test_pending_states_are_included_and_active_is_separate(self):
        def get(endpoint):
            state = endpoint.split("status=")[1].split("&")[0]
            identifier = ["queued", "pending", "requested", "in_progress"].index(state) + 1
            return {"total_count": 1, "workflow_runs": [{"id": identifier, "status": state}]}, None
        data = rm.workflow_queue(get, "owner/repo")
        self.assertEqual(data["queued"], 3)
        self.assertEqual(len(data["queue_runs"]), 3)
        self.assertEqual(data["active_runs"][0]["status"], "in_progress")

    def test_bulk_cancel_rechecks_status(self):
        api = Mock(return_value=({"status": "in_progress"}, None))
        self.assertEqual(rm.cancel_workflow(api, "owner/repo", 42)[0], "skipped")
        api.assert_called_once_with("repos/owner/repo/actions/runs/42")

    def test_active_cancel_requires_explicit_mode(self):
        api = Mock(side_effect=[({"status": "in_progress"}, None), ({}, None)])
        self.assertEqual(rm.cancel_workflow(api, "owner/repo", 42, active=True)[0], "requested")
        self.assertEqual(api.call_args.args, ("repos/owner/repo/actions/runs/42/cancel", "POST"))

    def test_pending_cancel(self):
        api = Mock(side_effect=[({"status": "pending"}, None), ({}, None)])
        self.assertEqual(rm.cancel_workflow(api, "owner/repo", 42)[0], "requested")

    def test_candidate_ids_deduplicated(self):
        get = Mock(return_value=({"workflow_runs": [{"id": 42}]}, None))
        self.assertEqual(rm.cancellation_candidates(get, "owner/repo"), [42])
        self.assertEqual(get.call_count, 3)

    def test_lan_snapshot_cannot_manage_queue(self):
        original = {"queue_policy": {"manageable": True, "paused": True}}
        data = rm.read_only_snapshot(original)
        self.assertFalse(data["queue_policy"]["manageable"])
        self.assertTrue(original["queue_policy"]["manageable"])

if __name__ == "__main__":
    unittest.main()
