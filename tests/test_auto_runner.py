import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from auto_runner import AutoRunners, DEFAULTS, HEARTBEAT_SECONDS, matching_demand, resource_block
import runner_monitor as rm

NOW = 1760000000


def runner(key='r1', **changes):
    return {'id': key, 'local': True, 'manageable': True, 'repository_scoped': True,
            'project': 'owner/' + key, 'status': 'Stopped', 'github': 'Offline',
            'runner_verified': True, 'runner_labels': ['self-hosted', 'macOS', 'ARM64'],
            'github_updated': NOW, 'queued': 0, 'active_count': 0,
            'queue_runs': [], 'active_runs': [], 'ram': 0, **changes}


def metrics(now=NOW, **changes):
    return {'updated': now, 'memory_total_gib': 24, 'memory_used_gib': 10,
            'memory_pressure_level': 1, 'thermal_state': 'Nominal', **changes}


class AutoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'auto.json'
        self.auto = AutoRunners(self.path)
        self.perform = Mock()
        self.get = Mock(return_value=({'total_count': 1, 'jobs': [
            {'status': 'queued', 'labels': ['self-hosted', 'macOS', 'ARM64']}]}, None))

    def enabled(self, *keys):
        self.auto.policy['enabled'] = True
        for key in keys:
            self.auto.modes[key] = 'on_demand'
            self.auto.last_online[key] = NOW

    def tick(self, runners, now=NOW, **kwargs):
        self.auto.tick(runners, metrics(now), self.get, self.perform, now=now, **kwargs)

    def test_opt_in_and_start_matching_job_only(self):
        r = runner(queued=1, queue_runs=[{'id': 10}])
        self.tick([r])
        self.perform.assert_not_called()
        self.enabled('r1')
        self.tick([r])
        self.perform.assert_called_once_with(r, 'start')

    def test_active_workflow_can_contain_queued_job(self):
        self.enabled('r1')
        r = runner(active_count=1, active_runs=[{'id': 11}])
        self.tick([r])
        self.perform.assert_called_once_with(r, 'start')

    def test_labels_and_incomplete_queue(self):
        r = runner(queued=1, queue_runs=[{'id': 10}])
        get = Mock(return_value=({'total_count': 1, 'jobs': [
            {'status': 'queued', 'labels': ['ubuntu-latest']}]}, None))
        self.assertIsNone(matching_demand(get, r))
        with self.assertRaises(ValueError):
            matching_demand(get, runner(queued=2, queue_runs=[{'id': 10}]))
        get.return_value = ({'total_count': 101, 'jobs': []}, None)
        with self.assertRaises(ValueError):
            matching_demand(get, r)

    def test_cooldown_resets_on_workflow_or_unknown(self):
        self.enabled('r1')
        r = runner(status='Listening', github='Idle', ram=140)
        self.tick([r])
        self.tick([{**r, 'github_updated': NOW+240, 'active_count': 1}], NOW+240)
        self.tick([{**r, 'github_updated': NOW+300}], NOW+300)
        self.perform.assert_not_called()
        self.tick([{**r, 'github_updated': NOW+600}], NOW+600)
        self.perform.assert_called_once_with({**r, 'github_updated': NOW+600}, 'stop')

    def test_busy_unverified_stale_never_stops(self):
        self.enabled('r1')
        for r in [runner(status='Active', github='Idle'), runner(status='Listening', github='Active'),
                  runner(status='Listening', github='Idle', runner_verified=False),
                  runner(status='Listening', github='Idle', github_updated=NOW-181),
                  runner(status='Listening', github='Idle', queue_error='timeout')]:
            self.auto.idle_since['r1'] = NOW-600
            self.tick([r])
        self.perform.assert_not_called()

    def test_capacity_priority_and_manual_hold(self):
        self.enabled('r1', 'r2', 'r3')
        self.auto.policy['max_running'] = 1
        r1 = runner('r1', queued=1, queue_runs=[{'id': 10, 'created_at': '2026-01-02T00:00:00Z'}])
        r2 = runner('r2', queued=1, queue_runs=[{'id': 20, 'created_at': '2026-01-01T00:00:00Z'}])
        self.tick([r1, r2, runner('r3')])
        self.perform.assert_called_once_with(r2, 'start')
        self.perform.reset_mock()
        self.tick([r1, runner('r3', status='Listening', github='Idle')], NOW)
        self.perform.assert_not_called()
        self.auto.manual_action('r3', 'start', NOW)
        self.auto.idle_since['r3'] = NOW-1000
        self.tick([runner('r3', status='Listening', github='Idle')])
        self.perform.assert_not_called()
        self.auto.manual_action('r3', 'stop', NOW)
        self.assertEqual(AutoRunners(self.path).modes['r3'], 'disabled')

    def test_heartbeat_only_when_due_and_registered(self):
        self.enabled('r1', 'r2')
        self.auto.last_online['r1'] = NOW-HEARTBEAT_SECONDS
        self.auto.last_online['r2'] = NOW-HEARTBEAT_SECONDS
        self.tick([runner('r1', runner_verified=False), runner('r2')])
        self.perform.assert_called_once_with(runner('r2'), 'start')

    def test_resource_limits(self):
        p = dict(DEFAULTS)
        for m in [metrics(memory_used_gib=20), metrics(memory_pressure_level=4),
                  metrics(thermal_state='Serious'), metrics(NOW-61), metrics(memory_used_gib=None)]:
            self.assertIsNotNone(resource_block(m, p, NOW))
        self.assertIsNotNone(resource_block(metrics(), p, NOW, True))
        self.assertIsNone(resource_block(metrics(), p, NOW))
        self.enabled('r1')
        self.tick([runner(queued=1, queue_runs=[{'id': 10}])], paused=True)
        self.perform.assert_not_called()

    def test_modes_persist_and_remote_ignored(self):
        r = runner()
        remote = runner('remote', local=False)
        self.auto.configure({'action': 'mode', 'id': 'all', 'mode': 'on_demand'}, [r, remote])
        self.auto.configure({'action': 'settings', 'settings': {**DEFAULTS, 'enabled': True}}, [r])
        other = AutoRunners(self.path)
        self.assertEqual(other.modes, {'r1': 'on_demand'})
        self.assertTrue(other.policy['enabled'])
        data = {'automation': other.public([r], True)}
        self.assertFalse(rm.read_only_snapshot(data)['automation']['manageable'])
        self.assertTrue(data['automation']['manageable'])

    def test_invalid_policy_fails_closed(self):
        self.path.write_text('broken')
        a = AutoRunners(self.path)
        self.assertFalse(a.policy['enabled'])
        self.assertTrue(a.error)
        with self.assertRaises(ValueError):
            a.configure({'action': 'settings', 'settings': {**DEFAULTS, 'max_running': True}}, [])

    def test_sleep_immediately_bypasses_cooldown_and_clears_manual_hold(self):
        r = runner(status='Listening', github='Idle')
        self.enabled('r1')
        self.auto.manual_action('r1', 'start', NOW)
        self.assertIn('r1', self.auto.holds)
        self.auto.configure({'action': 'sleep', 'id': 'r1'}, [r])
        self.assertNotIn('r1', self.auto.holds)
        self.assertEqual(self.auto.modes['r1'], 'on_demand')
        self.assertTrue(AutoRunners(self.path).public([r], True)['runners']['r1']['sleep_requested'])
        self.tick([r])
        self.perform.assert_called_once_with(r, 'stop')
        self.assertEqual(self.auto.events[-1]['reason'], 'Manual sleep requested')
        self.perform.reset_mock()
        asleep = runner(github_updated=NOW+180)
        self.tick([asleep], NOW+180)
        self.assertNotIn('r1', self.auto.sleep_requested)
        self.assertTrue(self.auto.public([asleep], True)['runners']['r1']['sleeping'])
        self.tick([runner(github_updated=NOW+181, queued=1, queue_runs=[{'id': 10}])], NOW+181)
        self.assertEqual(self.perform.call_args.args[1], 'start')

    def test_sleep_all_preserves_busy_queued_and_unverified_jobs(self):
        self.enabled('r1', 'r2', 'r3', 'r4')
        idle = runner('r1', status='Listening', github='Idle')
        active = runner('r2', status='Active', github='Active')
        queued = runner('r3', status='Listening', github='Idle', queued=1)
        unknown = runner('r4', status='Listening', github='Idle', runner_verified=False)
        remote = runner('remote', local=False)
        self.auto.modes['r3'] = 'always_on'
        result = self.auto.configure({'action': 'sleep', 'id': 'all'}, [idle,active,queued,unknown,remote])
        self.assertIn('4 runner(s)', result['message'])
        self.assertEqual(self.auto.sleep_requested, {'r1','r2','r3','r4'})
        self.assertEqual(self.auto.modes['r3'], 'on_demand')
        self.tick([idle,active,queued,unknown,remote])
        self.perform.assert_called_once_with(idle, 'stop')
        self.perform.reset_mock()
        ready = runner('r2', status='Listening', github='Idle', github_updated=NOW+180)
        self.tick([ready], NOW+180)
        self.perform.assert_called_once_with(ready, 'stop')

    def test_successful_auto_stop_displays_sleeping_before_github_offline(self):
        self.enabled('r1')
        live = runner(status='Listening', github='Idle')
        self.auto.configure({'action': 'sleep', 'id': 'r1'}, [live])
        self.tick([live])
        stopped = runner(github='Idle')
        self.assertTrue(self.auto.public([stopped], True)['runners']['r1']['sleeping'])
        self.assertFalse(self.auto.public([live], True)['runners']['r1']['sleeping'])
        self.assertFalse(self.auto.public([runner(github='Active')], True)['runners']['r1']['sleeping'])
        self.assertFalse(self.auto.public([runner(github='Idle', github_error='timeout')], True)['runners']['r1']['sleeping'])
        # The prior release recorded project instead of runner ID.
        self.auto.events[-1].pop('runner')
        self.assertTrue(self.auto.public([stopped], True)['runners']['r1']['sleeping'])
        self.auto.events.append({'runner': 'r1', 'project': stopped['project'], 'action': 'start', 'result': 'Requested'})
        self.assertFalse(self.auto.public([stopped], True)['runners']['r1']['sleeping'])
        self.auto.manual_action('r1', 'stop', now=NOW)
        self.assertFalse(self.auto.public([runner()], True)['runners']['r1']['sleeping'])

    def test_sleep_request_can_be_cancelled_and_requires_enabled_automation(self):
        r = runner()
        with self.assertRaisesRegex(ValueError, 'Enable automatic management'):
            self.auto.configure({'action': 'sleep', 'id': 'r1'}, [r])
        self.enabled('r1')
        self.auto.configure({'action': 'sleep', 'id': 'r1'}, [r])
        self.auto.manual_action('r1', 'start', NOW)
        self.assertNotIn('r1', self.auto.sleep_requested)
        self.auto.configure({'action': 'sleep', 'id': 'r1'}, [r])
        self.auto.configure({'action': 'mode', 'id': 'r1', 'mode': 'manual'}, [r])
        self.assertNotIn('r1', AutoRunners(self.path).sleep_requested)
        monitor = rm.Monitor.__new__(rm.Monitor)
        monitor.auto_action = Mock(return_value={'message': 'Sleep requested'})
        self.assertEqual(monitor.control('all', 'sleep'), 'Sleep requested')
        monitor.auto_action.assert_called_once_with({'action': 'sleep', 'id': 'all'})

    def test_disabled_and_manual_never_start(self):
        self.enabled('r1')
        self.auto.modes['r1'] = 'disabled'
        self.tick([runner(queued=1, queue_runs=[{'id': 10}])])
        self.perform.assert_not_called()


if __name__ == '__main__':
    unittest.main()
