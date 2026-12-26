"""Exercise the monitor using fixtures; never start or stop real runners."""
import argparse
import http.client
import json
import os
import plistlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import install
import monitor_features as mf
import runner_monitor as rm


class RunnerTests(unittest.TestCase):
    def test_runner_display_name(self):
        for name, host, project, dedicated, expected in [
            ("emm5pro", "emm5pro.local", "mrjrask/desk_display", True, "emm5pro-desk_display"),
            ("emm5pro-color", "emm5pro.local", "mrjrask/color", True, "emm5pro-color"),
            ("custom", "emm5pro.local", "mrjrask/color", True, "custom"),
            ("emm5pro", "emm5pro.local", "mrjrask (organization)", False, "emm5pro"),
        ]:
            with self.subTest(name=name, project=project):
                self.assertEqual(rm.runner_display_name(name, host, project, dedicated), expected)

    def test_discovery_reads_only_configured_runner(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            root = home / "actions-runner-test"
            root.mkdir()
            (root / ".runner").write_text('{"agentName":"test"}')
            fake = home / "actions-runner-empty"
            fake.mkdir()
            with patch.object(rm, "HOME", home):
                self.assertIn(root.resolve(), rm.discover([]))
                self.assertNotIn(fake.resolve(), rm.discover([]))

    def test_project_identity_configuration_and_service_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            expected = ("https://github.com/mrjrask/desk_display", "mrjrask/desk_display", True)
            for key in ("GitHubUrl", "githubUrl", "gitHubUrl"):
                with self.subTest(key=key):
                    self.assertEqual(rm.project_identity(root, {}, {key: expected[0]}), expected)
            info = {"label": "actions.runner.mrjrask-desk_display.emm5pro"}
            self.assertEqual(rm.project_identity(root, info, {"AgentName": "emm5pro"}), expected)
            (root / ".service").write_text(info["label"] + ".service\n")
            self.assertEqual(rm.project_identity(root, {}, {"agentName": "emm5pro"}), expected)
            shared = rm.project_identity(root, info, {"GitHubUrl": "https://github.com/mrjrask"})
            self.assertEqual(shared, ("https://github.com/mrjrask", "mrjrask (organization)", False))
            ambiguous = rm.project_identity(root, {"label": "actions.runner.my-org-my-repo.emm5pro"},
                                            {"agentName": "emm5pro"})
            self.assertEqual(ambiguous[0], "Unknown")
            self.assertFalse(ambiguous[2])
            active, jobs = rm.annotate_jobs({"name": "test"}, [{"name": "build"}], expected[1], True)
            self.assertEqual(active["project"], expected[1])
            self.assertEqual(jobs[0]["project"], expected[1])
            self.assertEqual(rm.annotate_jobs(None, jobs, shared[1], False)[1][0]["project"], "Unknown project")

    def test_project_mapping_without_runner_metadata(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            (root / ".runner").write_bytes(b'\xef\xbb\xbf{"AgentName":"emm5pro"}')
            self.assertEqual(rm.read_json(root / ".runner"), {"AgentName": "emm5pro"})
            expected = ("https://github.com/mrjrask/desk_display", "mrjrask/desk_display", True)
            (root / ".service").write_text("/Users/user/Library/LaunchAgents/actions.runner.mrjrask-desk_display.emm5pro.plist\n")
            self.assertEqual(rm.project_identity(root, {}, {}), expected)
            (root / ".service").unlink()
            projects = {str(root): expected[1]}
            self.assertEqual(rm.project_identity(root, {}, {}, projects), expected)
            conf = root / "config.json"
            conf.write_text(json.dumps({"projects": projects}))
            args = rm.parse_args(["--config", str(conf)])
            self.assertIn(root, args.root)
            self.assertEqual(args.projects, projects)

    def test_process_tree(self):
        root = Path("/tmp/runner")
        rows = {
            1: (0, 0.5, 1024, str(root / "bin/Runner.Listener") + " run"),
            2: (1, 2.5, 2048, str(root / "bin/Runner.Worker") + " spawn"),
            3: (2, 50.0, 3072, "python test.py"),
            4: (0, 90.0, 4096, "/other/Runner.Listener run"),
        }
        self.assertEqual(rm.runner_processes(root, {}, rows), (True, True, 53.0, 6, 3))

    def test_events_dedupe_and_duration(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            logfile = root / "stdout.log"
            logfile.write_text(
                "2026-01-01 00:00:00Z: Running job: quality\n"
                "2026-01-01 00:00:12Z: Job quality completed with result: Succeeded\n"
                "2026-01-01 00:00:13Z: Listening for Jobs\n"
                "2026-01-01 00:01:00Z: Running job: next\n"
            )
            active, history = rm.events(root, {"stdout": str(logfile)})
            self.assertEqual(active["name"], "next")
            self.assertEqual(history[0]["duration"], 12)
            self.assertEqual(history[0]["result"], "Succeeded")

    def test_github_queue(self):
        def fake(gh, endpoint):
            if "/runners/" in endpoint:
                return {"status": "online", "busy": False}, None
            return ({"total_count": 2, "workflow_runs": [{"id": 1, "name": "Quality"}]} if "status=queued&" in endpoint else {"total_count": 0, "workflow_runs": []}), None
        with patch.object(rm, "github_api", fake):
            out = rm.gh_data({"gitHubUrl": "https://github.com/a/b", "agentId": 1}, {}, "/usr/bin/gh")
        self.assertEqual(out["github"], "Idle")
        self.assertEqual(out["queued"], 2)
        self.assertEqual(out["queue_runs"][0]["name"], "Quality")
        self.assertIn("github_error", rm.gh_data({"gitHubUrl": "https://example.org/a/b", "agentId": 1}, {}, "gh"))

    def test_github_poll_budget_includes_scan_time(self):
        # 23 repositories, five API queries each, 40 seconds of scanning.
        self.assertEqual(rm.github_poll_delay(60, 115, 40), 98)
        self.assertEqual(rm.github_poll_delay(60, 5, 10), 50)
        self.assertEqual(rm.github_poll_delay(60, 115, 200), 0)

    def test_github_poll_shares_scope_cache_and_keeps_runner_results(self):
        import threading
        requests = []
        def fake(gh, endpoint):
            requests.append(endpoint)
            if '/runners/' in endpoint:
                rid = int(endpoint.split('/')[-1])
                return {'id': rid, 'name': 'runner-' + str(rid), 'status': 'offline',
                        'busy': False, 'labels': [{'name': 'self-hosted'}]}, None
            return {'total_count': 0, 'workflow_runs': []}, None
        runners = [{'id': str(i), 'scope': 'https://github.com/owner/' + scope,
                    'runner_id': i, 'name': 'runner-' + str(i)}
                   for i, scope in [(1, 'one'), (2, 'one'), (3, 'two')]]
        with patch.object(rm, 'github_api', fake):
            cache, results, limited = rm.github_poll('gh', runners, threading.Event())
        self.assertFalse(limited)
        self.assertEqual(set(results), {'1', '2', '3'})
        self.assertTrue(all(r['runner_verified'] for r in results.values()))
        self.assertEqual(len(requests), 11)  # 3 runner checks + 4 queue checks per scope
        self.assertEqual(len(cache), 11)

    def test_github_queue_independent_of_runner_permissions(self):
        def fake(gh, endpoint):
            if "/runners/" in endpoint:
                return None, "HTTP 403: insufficient permissions"
            return {"total_count": 0, "workflow_runs": []}, None
        with patch.object(rm, "github_api", fake):
            out = rm.gh_data({"gitHubUrl": "https://github.com/a/b", "agentId": 1}, {}, "gh")
        self.assertEqual(out["github"], "Unavailable")
        self.assertIn("403", out["github_error"])
        self.assertEqual(out["queued"], 0)
        self.assertNotIn("queue_error", out)

    def test_github_missing_runner_id_name_fallback(self):
        def fake(gh, endpoint):
            if "/runners?" in endpoint:
                return {"runners": [{"name": "emm5pro", "status": "online", "busy": True}]}, None
            return None, "HTTP 403: insufficient permissions"
        with patch.object(rm, "github_api", fake):
            out = rm.gh_data({"gitHubUrl": "https://github.com/a/b", "agentName": "emm5pro"}, {}, "gh")
        self.assertEqual(out["github"], "Active")
        self.assertIsNone(out["queued"])
        self.assertIn("403", out["queue_error"])

    def test_github_api_diagnostics_do_not_expose_stderr(self):
        for stderr, expected in [
            ("gh: Bad credentials (HTTP 401)", "Not authenticated"),
            ("gh: Resource not accessible (HTTP 403)", "HTTP 403"),
            ("gh: Not Found (HTTP 404)", "HTTP 404"),
            ("gh: API rate limit exceeded (HTTP 403)", "rate limit"),
            ("failed to access keychain", "Keychain"),
        ]:
            with self.subTest(stderr=stderr), patch.object(rm.subprocess, "run",
                    return_value=Mock(returncode=1, stderr=stderr + " secret-fixture", stdout="")):
                result, error = rm.github_api("gh", "user")
                self.assertIsNone(result)
                self.assertIn(expected, error)
                self.assertNotIn("secret-fixture", error)

    def test_config(self):
        with tempfile.TemporaryDirectory() as d:
            conf = Path(d) / "config.json"
            conf.write_text('{"github":true,"root":["~/github-runners"],"remote":["pi@cm5"],"port":8870}')
            args = rm.parse_args(["--config", str(conf), "--port", "8871"])
            self.assertTrue(args.github)
            self.assertEqual(args.root, [Path.home() / "github-runners"])
            self.assertEqual(args.remote, ["pi@cm5"])
            self.assertEqual(args.port, 8871)


class HistoryTests(unittest.TestCase):
    def test_two_year_rollups_preserve_weighted_aggregate_and_retention(self):
        with tempfile.TemporaryDirectory() as d:
            history = mf.History(Path(d) / 'history.sqlite3')
            now = 1_800_000_000
            old = now - 729 * mf.DAY
            a = {'id':'a','name':'A','host':'mac','project':'owner/a','scope':'https://github.com/owner/a',
                 'status':'Active','cpu':10,'ram':100,'history':[{'name':'old','finished':old-1,'result':'Succeeded','duration':10}]}
            b = {**a,'id':'b','name':'B','cpu':20,'ram':200,'history':[]}
            history.record([a,b], old)
            history.record([a], old+30)
            history.record([{**a,'status':'Stopped'}], old+60)
            # Third sample: CPU/RAM sum 10/100; no active runners.
            history.record([], now)
            report = history.report(17520, now)
            self.assertEqual(report['step'],86400)
            self.assertEqual(report['stats'][0]['completed'],1)
            self.assertEqual(report['aggregate'][0]['count'],3)
            self.assertAlmostEqual(report['aggregate'][0]['cpu'],16.7)
            self.assertAlmostEqual(report['aggregate'][0]['ram'],166.7)
            self.assertEqual(report['aggregate'][0]['active'],1.0)
            self.assertEqual(report['series']['a'][0]['active'],66.7)
            self.assertEqual({r['id'] for r in report['runners']},{'a','b'})
            self.assertEqual(len(report['alerts']),1)
            self.assertEqual(history.report(168,now)['series'],{})
            with history.connect() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM samples').fetchone()[0],0)
            history.record([],now+3*mf.DAY)
            report=history.report(17520,now+3*mf.DAY)
            self.assertEqual(report['series'],{})
            self.assertEqual(report['aggregate'],[])
            self.assertEqual(report['stats'],[])
            self.assertEqual(report['alerts'],[])

    def test_recent_and_archived_samples_merge_without_double_counting(self):
        with tempfile.TemporaryDirectory() as d:
            history=mf.History(Path(d)/'history.sqlite3')
            now=1_800_000_000
            runner={'id':'r','name':'R','host':'mac','scope':'repo','status':'Active','cpu':50,'ram':100,'history':[]}
            history.record([runner],now-3*mf.DAY)
            history.record([runner],now-30)
            history.record([{**runner,'status':'Stopped'}],now)
            report=history.report(168,now)
            self.assertEqual(sum(p['count'] for p in report['series']['r']),3)
            self.assertEqual(sum(p['count'] for p in report['aggregate']),3)
            for hours,step in mf.HISTORY_RANGES.items():
                self.assertEqual(history.report(hours,now)['step'],step)
            self.assertEqual(history.report(999999,now)['hours'],24)

    def test_samples_jobs_alerts_and_retention(self):
        with tempfile.TemporaryDirectory() as d:
            db = mf.History(Path(d) / "history.sqlite3")
            now = 1_800_000_000
            runner = {"id": "r", "host": "mac", "name": "runner", "scope": "repo",
                      "status": "Active", "cpu": 120, "ram": 400,
                      "history": [{"name": "quality", "finished": now - 10,
                                   "result": "Succeeded", "duration": 30}]}
            self.assertEqual(db.record([runner], now), [])
            self.assertEqual(db.record([runner], now + 3), [])
            stopped = {**runner, "status": "Stopped", "cpu": 0, "ram": 0}
            self.assertEqual(len(db.record([stopped], now + 31)), 1)
            report = db.report(24, now + 32)
            self.assertEqual(report["stats"][0]["completed"], 1)
            self.assertEqual(report["stats"][0]["success"], 1)
            self.assertEqual(report["stats"][0]["average_seconds"], 30)
            self.assertEqual(sum(p["count"] for p in report["series"]["r"]), 2)
            self.assertEqual(len(report["alerts"]), 1)
            db.record([], now + 10 * mf.DAY)
            self.assertEqual(db.report(168, now + 10 * mf.DAY)["series"], {})

    def test_job_history_project_migration(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "history.sqlite3"
            now = 1_800_000_000
            # Recreate the original schema with two existing rows.
            import sqlite3
            with sqlite3.connect(path) as db:
                db.execute("""CREATE TABLE jobs(runner TEXT, scope TEXT, name TEXT,
                    finished REAL, result TEXT, duration REAL,
                    PRIMARY KEY(runner,name,finished,result))""")
                db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?)",
                           ("r", "Unknown", "build", now - 30, "Succeeded", 10))
                db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?)",
                           ("s", "https://github.com/a/b", "test", now - 20, "Succeeded", 12))
            history = mf.History(path)
            self.assertEqual(history.report(24, now)["jobs"][0]["project"], "a/b")
            runner = {"id": "r", "host": "mac", "name": "runner",
                      "scope": "https://github.com/mrjrask/desk_display", "status": "Listening",
                      "cpu": 0, "ram": 1, "history": [{"name": "build", "finished": now - 30,
                      "result": "Succeeded", "duration": 10, "project": "mrjrask/desk_display"}]}
            history.record([runner], now)
            history.record([runner], now + 1)
            jobs = history.report(24, now + 1)["jobs"]
            self.assertEqual(len(jobs), 2)
            self.assertEqual(jobs[1]["project"], "mrjrask/desk_display")

    def test_explicit_mapping_backfills_old_unknown_jobs(self):
        with tempfile.TemporaryDirectory() as d:
            history = mf.History(Path(d) / "history.sqlite3")
            now = 1_800_000_000
            runner = {"id": "r", "host": "mac", "name": "runner", "scope": "Unknown",
                      "status": "Listening", "cpu": 0, "ram": 1,
                      "history": [{"name": "old", "finished": now - 500, "result": "Succeeded"}]}
            history.record([runner], now)
            mapped = {**runner, "scope": "https://github.com/mrjrask/desk_display",
                      "project": "mrjrask/desk_display", "repository_scoped": True,
                      "explicit_project": True, "history": []}
            history.record([mapped], now + 1)
            self.assertEqual(history.report(24, now + 1)["jobs"][0]["project"], "mrjrask/desk_display")

    def test_summary(self):
        self.assertEqual(mf.summary({"runners": [
            {"status": "Active"}, {"status": "Stopped", "github": "Offline"},
            {"status": "Unknown"}]})["offline"], 1)

    def test_invalid_remote_alias(self):
        with self.assertRaises(ValueError):
            mf.remote_snapshot("-oProxyCommand=anything")

    def test_remote_ssh_is_read_only(self):
        with patch.object(mf, "run", return_value=(0, '{"runners":[]}')) as call:
            self.assertEqual(mf.remote_snapshot("pi@cm5"), {"runners": []})
        args = call.call_args.args[0]
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertEqual(args[-1], "python3 ~/.local/share/runner-monitor/runner_monitor.py --snapshot")


class ManagementTests(unittest.TestCase):
    def test_refuses_busy_runner_and_unknown_label(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            label = "actions.runner.owner.repo.runner"
            plist = home / "Library/LaunchAgents" / (label + ".plist")
            plist.parent.mkdir(parents=True)
            plist.write_text("fixture")
            info = {"label": label, "plist": str(plist)}
            execute = Mock(return_value=(0, ""))
            with self.assertRaises(ValueError):
                mf.manage_agent(info, "stop", True, home, execute)
            with self.assertRaises(ValueError):
                mf.manage_agent({"label": "unrelated"}, "start", False, home, execute)
            execute.assert_not_called()
            mf.manage_agent(info, "restart", False, home, execute)
            self.assertEqual([c.args[0][1] for c in execute.call_args_list],
                             ["print", "bootout", "enable", "bootstrap"])


    def test_stop_is_persistent_and_start_enables_service(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            label = "actions.runner.owner.repo.runner"
            plist = home / "Library/LaunchAgents" / (label + ".plist")
            plist.parent.mkdir(parents=True)
            plist.write_text("fixture")
            info = {"label": label, "plist": str(plist)}
            execute = Mock(return_value=(0, ""))
            mf.manage_agent(info, "stop", False, home, execute)
            self.assertEqual([c.args[0][1] for c in execute.call_args_list],
                             ["print", "disable", "bootout"])
            execute.reset_mock()
            execute.side_effect = [(1, ""), (0, ""), (0, "")]
            mf.manage_agent(info, "start", False, home, execute)
            self.assertEqual([c.args[0][1] for c in execute.call_args_list],
                             ["print", "enable", "bootstrap"])


class ControlRefreshTests(unittest.TestCase):
    def test_control_wakes_collectors_even_on_failure(self):
        monitor = rm.Monitor.__new__(rm.Monitor)
        monitor.args = argparse.Namespace(manage=True, root=[], projects={})
        monitor.control_lock = threading.Lock()
        monitor.local_wake = threading.Event()
        monitor.api_wake = threading.Event()
        root = Path("/mock/runner")
        with patch.object(rm.platform, "system", return_value="Darwin"), \
                patch.object(rm, "discover", return_value={root: {}}), \
                patch.object(rm, "runner_id", return_value="r"), \
                patch.object(monitor, "_control_one", return_value="OK") as control:
            self.assertEqual(monitor.control("r", "start"), "OK")
            self.assertTrue(monitor.local_wake.is_set())
            self.assertTrue(monitor.api_wake.is_set())
            monitor.local_wake.clear()
            monitor.api_wake.clear()
            control.side_effect = RuntimeError("launchctl failed")
            with self.assertRaisesRegex(RuntimeError, "launchctl failed"):
                monitor.control("r", "stop")
            self.assertTrue(monitor.local_wake.is_set())
            self.assertTrue(monitor.api_wake.is_set())
            self.assertFalse(monitor.control_lock.locked())


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.monitor = Mock()
        self.monitor.snapshot = {"runners": [], "updated": 1}
        self.monitor.history.report.return_value = {"hours": 24}
        self.monitor.control.return_value = "OK"

    def server(self, metrics=False, token="test-token"):
        server = rm.ThreadingHTTPServer(("127.0.0.1", 0), rm.make_handler(self.monitor, 0, token, metrics))
        port = server.server_address[1]
        server.RequestHandlerClass = rm.make_handler(self.monitor, port, token, metrics)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return port

    def request(self, port, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def test_lan_access_rules(self):
        access = rm.access_mode
        self.assertEqual(access("127.0.0.1", "127.0.0.1", "localhost:8768", 8768), "local")
        self.assertIsNone(access("192.168.1.20", "192.168.1.10", "192.168.1.10:8768", 8768))
        for host in ("192.168.1.10:8768", "emm5pro.local:8768"):
            self.assertEqual(access("192.168.1.20", "192.168.1.10", host, 8768, True, "emm5pro.local"), "lan")
        for host in ("evil.example:8768", "localhost:8768", "127.0.0.1:8768"):
            self.assertIsNone(access("192.168.1.20", "192.168.1.10", host, 8768, True, "emm5pro.local"))
        self.assertIsNone(access("8.8.8.8", "192.168.1.10", "192.168.1.10:8768", 8768, True))
        self.assertIsNone(access("192.168.1.20", "8.8.8.8", "8.8.8.8:8768", 8768, True))

    def test_lan_is_read_only_even_with_valid_control_token(self):
        port = self.server()
        self.monitor.snapshot = {"runners": [{"manageable": True}], "ci_policy": {"manageable": True}}
        with patch.object(rm, "access_mode", return_value="lan"):
            status, body = self.request(port, "GET", "/")
            self.assertEqual(status, 200)
            self.assertNotIn(b"test-token", body)
            self.assertIn(b"read only", body)
            status, body = self.request(port, "GET", "/api/status")
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertFalse(data["runners"][0]["manageable"])
            self.assertFalse(data["ci_policy"]["manageable"])
            headers = {"Origin": f"http://127.0.0.1:{port}", "X-Runner-Control": "test-token"}
            for path in ("/api/control", "/api/ci-policy", "/api/storage", "/api/queue", "/api/automation"):
                self.assertEqual(self.request(port, "POST", path, headers, "{}")[0], 403)
        self.assertTrue(self.monitor.snapshot["runners"][0]["manageable"])

    def test_history_api_accepts_long_ranges_and_caps_invalid_values(self):
        port = self.server()
        for query, expected in [('17520',17520),('8760',8760),('2160',2160),('999999999',24),('bad',24),('24&hours=17520',24)]:
            self.assertEqual(self.request(port, 'GET', '/api/history?hours='+query)[0],200)
            self.monitor.history.report.assert_called_with(expected)

    def test_dashboard_and_csrf(self):
        port = self.server()
        code, body = self.request(port, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn(b"test-token", body)
        self.assertEqual(self.request(port, "GET", "/dashboard.js")[0], 200)
        self.assertEqual(self.request(port, "GET", "/api/status", {"Host": "evil.example"})[0], 403)
        self.assertEqual(self.request(port, "POST", "/api/control", body="{}")[0], 403)
        headers = {"Origin": f"http://127.0.0.1:{port}", "X-Runner-Control": "test-token",
                   "Content-Type": "application/json"}
        self.assertEqual(self.request(port, "POST", "/api/control", headers, '{"id":"r","action":"start"}')[0], 200)
        self.monitor.control.assert_called_once_with("r", "start")

    def test_restarted_session_rejects_stale_token_without_executing(self):
        # The restarted service has a new token while an older tab is open.
        port = self.server(token="new-token")
        origin = f"http://127.0.0.1:{port}"
        stale = {"Origin": origin, "X-Runner-Control": "old-token",
                 "Content-Type": "application/json"}
        for target, action in (("r", "start"), ("r", "stop"), ("all", "start"), ("all", "stop")):
            with self.subTest(target=target, action=action):
                body = json.dumps({"id": target, "action": action})
                self.monitor.control.reset_mock()
                status, rejected = self.request(port, "POST", "/api/control", stale, body)
                self.assertEqual(status, 403)
                self.assertEqual(json.loads(rejected)["code"], "session_expired")
                self.monitor.control.assert_not_called()
                status, session = self.request(port, "GET", "/api/control-session",
                                               {"X-Runner-Session": "refresh"})
                self.assertEqual(status, 200)
                fresh = {**stale, "X-Runner-Control": json.loads(session)["token"]}
                self.assertEqual(self.request(port, "POST", "/api/control", fresh, body)[0], 200)
                self.monitor.control.assert_called_once_with(target, action)

    def test_control_session_is_local_and_same_origin_only(self):
        port = self.server()
        self.assertEqual(self.request(port, "GET", "/api/control-session")[0], 403)
        headers = {"X-Runner-Session": "refresh"}
        self.assertEqual(self.request(port, "GET", "/api/control-session",
                                      {**headers, "Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.request(port, "GET", "/api/control-session",
                                      {**headers, "Host": "evil.example"})[0], 403)
        with patch.object(rm, "access_mode", return_value="lan"):
            status, body = self.request(port, "GET", "/api/control-session", headers)
            self.assertEqual(status, 403)
            self.assertNotIn(b"test-token", body)
        metrics = self.server(True)
        self.assertEqual(self.request(metrics, "GET", "/api/control-session", headers)[0], 404)
        # An invalid origin is not classified as a renew-able session error.
        status, body = self.request(port, "POST", "/api/control",
                                    {"Origin": "https://evil.example", "X-Runner-Control": "wrong"}, "{}")
        self.assertEqual(status, 403)
        self.assertNotEqual(json.loads(body).get("code"), "session_expired")
        self.monitor.control.assert_not_called()

    def test_storage_management_requires_csrf(self):
        port = self.server()
        self.monitor.storage.get.return_value = {"runners": []}
        self.monitor.storage_action.return_value = {"message": "Queued"}
        self.assertEqual(self.request(port, "GET", "/api/storage")[0], 200)
        self.assertEqual(self.request(port, "POST", "/api/storage", body="{}")[0], 403)
        headers = {"Origin": f"http://127.0.0.1:{port}", "X-Runner-Control": "test-token",
                   "Content-Type": "application/json"}
        self.assertEqual(self.request(port, "POST", "/api/storage", headers, '{"action":"cleanup"}')[0], 200)
        self.monitor.storage_action.assert_called_once_with({"action": "cleanup"})

    def test_queue_management_requires_csrf(self):
        port = self.server()
        self.monitor.queue_action.return_value = {"message": "Started"}
        self.assertEqual(self.request(port, "POST", "/api/queue", body="{}")[0], 403)
        headers = {"Origin": f"http://127.0.0.1:{port}", "X-Runner-Control": "test-token",
                   "Content-Type": "application/json"}
        self.assertEqual(self.request(port, "POST", "/api/queue", headers, '{"action":"clear_all","confirmed":true}')[0], 200)
        self.monitor.queue_action.assert_called_once_with({"action": "clear_all", "confirmed": True})

    def test_automation_management_requires_csrf(self):
        port = self.server()
        self.monitor.auto_action.return_value = {"message": "saved"}
        body = json.dumps({"action": "mode", "id": "all", "mode": "on_demand"})
        origin = f"http://127.0.0.1:{port}"
        self.assertEqual(self.request(port, "POST", "/api/automation", {"Origin": origin}, body)[0], 403)
        self.monitor.auto_action.assert_not_called()
        headers = {"Origin": origin, "X-Runner-Control": "test-token"}
        self.assertEqual(self.request(port, "POST", "/api/automation", headers, body)[0], 200)
        self.monitor.auto_action.assert_called_once_with(json.loads(body))

    def test_metrics_port_only_serves_summary(self):
        port = self.server(True)
        self.assertEqual(json.loads(self.request(port, "GET", "/api/summary")[1])["runners"], 0)
        self.assertEqual(self.request(port, "GET", "/api/status")[0], 404)
        self.assertEqual(self.request(port, "POST", "/api/control", body="{}")[0], 403)


class InstallerTests(unittest.TestCase):
    def test_agent_install_uninstall_preserves_history(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            args = argparse.Namespace(agent_only=True, github=False, manage=False, notify=False,
                                      remote=[], root=["~/runners"], port=None, summary_port=None)
            with patch.object(install.platform, "system", return_value="Linux"):
                install.install(args, home)
                app, config, state, plist = install.paths(home)
                self.assertTrue((app / "runner_monitor.py").is_file())
                self.assertFalse(plist.exists())
                (state / "test.db").write_text("history")
                install.uninstall(argparse.Namespace(purge=False), home)
                self.assertFalse((app / "runner_monitor.py").exists())
                self.assertTrue((state / "test.db").exists())
                self.assertTrue((config / "config.json").exists())
                install.uninstall(argparse.Namespace(purge=True), home)
                self.assertFalse(state.exists())
                self.assertFalse(config.exists())

    def test_installer_persists_explicit_mapping(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            root = home / "actions-runner"
            root.mkdir()
            (root / ".runner").write_text("{}")
            args = argparse.Namespace(agent_only=True, github=False, manage=False, notify=False,
                                      remote=[], root=[], port=None, summary_port=None,
                                      project=[str(root) + "=mrjrask/desk_display"])
            with patch.object(install.platform, "system", return_value="Linux"):
                install.install(args, home)
            _, config, _, _ = install.paths(home)
            self.assertEqual(json.loads((config / "config.json").read_text())["projects"],
                             {str(root): "mrjrask/desk_display"})

    def test_launchagent_has_absolute_paths(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            args = argparse.Namespace(agent_only=False, github=True, manage=True, notify=False,
                                      remote=[], root=[], port=8870, summary_port=8871)
            with patch.object(install.platform, "system", return_value="Darwin"), \
                    patch.object(install, "invoke", return_value=Mock(returncode=1)):
                install.install(args, home)
                app, config, state, plist = install.paths(home)
                data = plistlib.loads(plist.read_bytes())
                self.assertEqual(data["ProgramArguments"][1], str(app / "runner_monitor.py"))
                self.assertTrue(data["RunAtLoad"])
                self.assertTrue(data["KeepAlive"])
                self.assertTrue(json.loads((config / "config.json").read_text())["manage"])


if __name__ == "__main__":
    unittest.main()
