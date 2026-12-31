"""Missing telemetry must never impersonate a runner outage."""
import argparse
import errno
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor_features as mf
import runner_monitor as rm


class ProcessCheckTests(unittest.TestCase):
    def test_failures_log_reason_without_process_stdout(self):
        secret = 'credential-in-process-arguments'
        cases = [
            (subprocess.TimeoutExpired('ps', 8, output=secret), 'timed out'),
            (PermissionError(errno.EPERM, 'not permitted'), 'PermissionError (errno=1)'),
            (UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid'), 'UnicodeDecodeError'),
            (subprocess.CompletedProcess([], 1, secret, 'ps: permission denied'),
             "ps exit=1; stderr='ps: permission denied'"),
            (subprocess.CompletedProcess([], 0, '', ''), 'no valid process rows'),
            (subprocess.CompletedProcess([], 0, secret, ''), 'no valid process rows'),
        ]
        for result, expected in cases:
            with self.subTest(expected=expected):
                kwargs = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
                with patch.object(rm.subprocess, 'run', **kwargs), self.assertLogs(rm.LOGGER, level='WARNING') as logs:
                    self.assertIsNone(rm.process_table())
                message = '\n'.join(logs.output)
                self.assertIn(expected, message)
                self.assertNotIn(secret, message)

    def test_stderr_is_bounded_and_single_line(self):
        result = subprocess.CompletedProcess([], 2, '', 'failed\n' + 'x' * 1000)
        with patch.object(rm.subprocess, 'run', return_value=result), self.assertLogs(rm.LOGGER) as logs:
            self.assertIsNone(rm.process_table())
        self.assertLess(len(logs.output[0]), 650)
        self.assertNotIn('\n', logs.output[0])

    def test_successful_listing_retains_process_metrics(self):
        result = subprocess.CompletedProcess([], 0, '12 1 23.5 4096 /bin/build --option\n', '')
        with patch.object(rm.subprocess, 'run', return_value=result), self.assertNoLogs(rm.LOGGER):
            self.assertEqual(rm.process_table(), {12: (1, 23.5, 4096, '/bin/build --option')})

    def test_snapshot_marks_failed_check_and_clears_unverified_metrics(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / '.runner').write_text('{"agentName":"test","gitHubUrl":"https://github.com/a/b"}')
            args = argparse.Namespace(root=[], projects={}, manage=False)
            job = {'name': 'build', 'started': 100}
            with patch.object(rm, 'discover', return_value={root: {}}), \
                    patch.object(rm, 'process_table', return_value=None), \
                    patch.object(rm, 'events', return_value=(job, [])), \
                    patch.object(rm, 'runner_processes') as inspect:
                snapshot = rm.local_snapshot(args)
            inspect.assert_not_called()
            self.assertIn('Monitoring unavailable', snapshot['message'])
            runner = snapshot['runners'][0]
            self.assertTrue(runner['process_error'])
            self.assertEqual(runner['status'], 'Unknown')
            for key in ('cpu', 'ram', 'processes', 'job', 'progress'):
                self.assertIsNone(runner[key], key)
            with patch.object(rm, 'discover', return_value={root: {}}), \
                    patch.object(rm, 'process_table', return_value={}), \
                    patch.object(rm, 'runner_processes', return_value=(False, False, 0, 0, 0)), \
                    patch.object(rm, 'events', return_value=(None, [])):
                recovered = rm.local_snapshot(args)
            self.assertEqual(recovered['message'], '')
            self.assertFalse(recovered['runners'][0]['process_error'])
            self.assertEqual(recovered['runners'][0]['status'], 'Stopped')


class AvailabilityTests(unittest.TestCase):
    def test_failure_and_recovery_preserve_states_samples_and_jobs(self):
        with tempfile.TemporaryDirectory() as d:
            history = mf.History(Path(d) / 'history.sqlite3')
            now = 1_800_000_000
            active = {'id': 'active', 'name': 'Active runner', 'host': 'mac', 'scope': 'repo',
                      'status': 'Active', 'github': 'Active', 'cpu': 50, 'ram': 100, 'history': []}
            sleeping = {**active, 'id': 'sleeping', 'name': 'Sleeping runner', 'status': 'Stopped',
                        'github': 'Offline', 'cpu': 0, 'ram': 0, 'automation': {'sleeping': True}}
            history.record([active, sleeping], now)
            failed = [{**r, 'status': 'Unknown', 'process_error': True, 'automation': {'sleeping': False},
                       'cpu': None, 'ram': None} for r in [active, sleeping]]
            failed[0]['history'] = [{'name': 'completed during check failure', 'finished': now + 20,
                                      'result': 'Succeeded', 'duration': 10}]
            self.assertEqual(history.record(failed, now + 30), [])
            self.assertEqual(history.record(failed, now + 60), [])
            with history.connect() as db:
                self.assertEqual(dict(db.execute('SELECT runner,state FROM states')),
                                 {'active': 'Active', 'sleeping': 'Sleeping'})
                self.assertEqual(db.execute('SELECT COUNT(*) FROM samples').fetchone()[0], 2)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0], 1)
            self.assertEqual(history.record([active, sleeping], now + 90), [])
            stopped = {**active, 'status': 'Stopped', 'github': 'Offline', 'cpu': 0, 'ram': 0}
            notices = history.record([stopped, sleeping], now + 120)
            self.assertEqual(len(notices), 1)
            self.assertIn('Active to Offline', notices[0])

    def test_first_failed_check_does_not_establish_availability(self):
        with tempfile.TemporaryDirectory() as d:
            history = mf.History(Path(d) / 'history.sqlite3')
            runner = {'id': 'r', 'name': 'R', 'host': 'mac', 'scope': 'repo', 'status': 'Unknown',
                      'github': 'Offline', 'process_error': True, 'cpu': None}
            self.assertEqual(history.record([runner]), [])
            with history.connect() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM states').fetchone()[0], 0)
            self.assertEqual(history.record([{**runner, 'status': 'Listening', 'github': 'Idle',
                                              'process_error': False}]), [])
