#!/usr/bin/env python3
"""GitHub Actions runner dashboard for macOS and Linux (Python 3.10+)."""
from __future__ import annotations

import argparse
import ipaddress
import datetime as dt
import json
import logging
import os
import plistlib
import platform
import secrets
import re
import shutil
import socket
import subprocess
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from monitor_features import HISTORY_RANGES, History, manage_agent, notify_mac, remote_snapshot, runner_id, summary
from host_metrics import host_metrics
from auto_runner import AutoRunners, resource_block
from ci_guard import max_workers, worker_count
from storage_manager import Storage, DEFAULTS, save_policy, settings

CONFIG_DIR = Path.home() / '.config/runner-monitor'
STATE_DIR = Path.home() / '.local/state/runner-monitor'
POLICY_FILE = CONFIG_DIR / 'ci-policy.json'

HOME = Path.home()
EVENT = re.compile(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*Z:\s*(?:Running job:\s*(.*)|Job (.*?) completed with result:\s*(\w+)|Listening for Jobs)', re.I)
LOGGER = logging.getLogger(__name__)


def command(*args, timeout=8):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.stdout if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {}


def read_plist(path):
    try:
        with path.open('rb') as f:
            return plistlib.load(f)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


def discover(extra):
    found = {}
    def add(root, info=None):
        root = root.expanduser().resolve()
        if (root / '.runner').is_file():
            found.setdefault(root, {}).update(info or {})
    for directory in (HOME/'Library/LaunchAgents', Path('/Library/LaunchAgents'), Path('/Library/LaunchDaemons')):
        for path in directory.glob('actions.runner.*.plist'):
            p = read_plist(path)
            root = p.get('WorkingDirectory')
            if not root:
                args = p.get('ProgramArguments', [])
                root = next((str(Path(a).parent) for a in args if a.endswith('/runsvc.sh')), None)
            if root:
                add(Path(root), {'label': p.get('Label', path.stem), 'stdout': p.get('StandardOutPath'),
                                 'system': directory.name == 'LaunchDaemons', 'plist': str(path)})
    # Common personal installations; --root adds arbitrary locations.
    for pattern in ('actions-runner*', 'github-runners/*', 'runners/*', 'actions-runners/*', 'actions-runner*/*'):
        for root in HOME.glob(pattern):
            add(root)
    for root in extra:
        add(root)
        if root.is_dir():
            for marker in root.glob('*/.runner'):
                add(marker.parent)
    if platform.system() == 'Linux':
        # The GitHub Linux runner writes the systemd unit name to .service.
        for root, info in found.items():
            try:
                unit = (root / '.service').read_text().strip()
            except OSError:
                continue
            if re.fullmatch(r'actions\.runner\.[A-Za-z0-9_.-]+\.service', unit):
                info.update(label=unit, system=True, linux=True)
    return found


def process_table():
    rows = {}
    started = time.monotonic()
    try:
        proc = subprocess.run(['/bin/ps', '-axo', 'pid=,ppid=,%cpu=,rss=,command='],
                              capture_output=True, text=True, timeout=8)
    except subprocess.TimeoutExpired:
        # Never log process stdout: command arguments may contain credentials.
        LOGGER.warning('Process check failed after %.2fs: ps timed out (limit 8s)',
                       time.monotonic() - started)
        return None
    except (OSError, UnicodeError) as exc:
        LOGGER.warning('Process check failed after %.2fs: %s (errno=%s)',
                       time.monotonic() - started, type(exc).__name__, getattr(exc, 'errno', None))
        return None
    if proc.returncode:
        detail = ' '.join(proc.stderr.split())[:500]
        LOGGER.warning('Process check failed after %.2fs: ps exit=%s; stderr=%r',
                       time.monotonic() - started, proc.returncode, detail)
        return None
    for line in proc.stdout.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) != 5:
            continue
        try:
            pid, parent = map(int, parts[:2])
            rows[pid] = (parent, float(parts[2]), int(parts[3]), parts[4])
        except ValueError:
            continue
    if not rows:
        LOGGER.warning('Process check failed after %.2fs: ps returned no valid process rows',
                       time.monotonic() - started)
        return None
    return rows


def service_pid(info):
    label = info.get('label')
    if not label:
        return None
    if info.get('linux'):
        output = command('systemctl', 'show', '--property=MainPID', '--value', label, timeout=3)
        return int(output.strip()) if output and output.strip().isdigit() else None
    domains = ['system'] if info.get('system') else [f'gui/{os.getuid()}', f'user/{os.getuid()}']
    for domain in domains:
        output = command('/bin/launchctl', 'print', f'{domain}/{label}', timeout=3)
        if output is not None:
            match = re.search(r'^\s*pid = (\d+)\s*$', output, re.M)
            return int(match.group(1)) if match else None
    return None


def descendants(rows, roots):
    ids = set(roots) & rows.keys()
    while True:
        more = {pid for pid, (parent, *_rest) in rows.items() if parent in ids}
        if more <= ids:
            return ids
        ids.update(more)


def runner_processes(root, info, rows):
    roots = set()
    pid = service_pid(info)
    if pid:
        roots.add(pid)
    for pid, (_parent, _cpu, _rss, cmd) in rows.items():
        # Match the runner executable itself, not arbitrary command arguments.
        if cmd.startswith((str(root/'bin/Runner.Listener')+' ', str(root/'bin/Runner.Worker')+' ')):
            roots.add(pid)
        elif cmd in (str(root/'bin/Runner.Listener'), str(root/'bin/Runner.Worker')):
            roots.add(pid)
        elif re.match(r'^(?:\./)?(?:bin/)?Runner\.Listener(?:\s|$)', cmd):
            cwd = command('/usr/sbin/lsof', '-a', '-p', str(pid), '-d', 'cwd', '-Fn', timeout=2) if platform.system() == 'Darwin' else None
            if platform.system() == 'Linux':
                try:
                    cwd = 'n' + str(Path(f'/proc/{pid}/cwd').resolve(strict=True))
                except OSError:
                    cwd = None
            if cwd and any(line == 'n'+str(root) or line == 'n'+str(root/'bin') for line in cwd.splitlines()):
                roots.add(pid)
    ids = descendants(rows, roots)
    listener = any(re.search(r'(?:^|/)Runner\.Listener(?:\s|$)', rows[p][3]) for p in ids)
    worker = any(re.search(r'(?:^|/)Runner\.Worker(?:\s|$)', rows[p][3]) for p in ids)
    return listener, worker, round(sum(rows[p][1] for p in ids), 1), round(sum(rows[p][2] for p in ids)/1024), len(ids)


def tail(path, limit=1024*1024):
    try:
        with path.open('rb') as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell()-limit))
            return f.read().decode('utf-8', errors='replace')
    except OSError:
        return ''


def events(root, info):
    paths = []
    if info.get('stdout'):
        paths.append(Path(info['stdout']))
    # Standard macOS service output location, or a manually configured log.
    if info.get('label'):
        paths.append(HOME/'Library/Logs'/info['label']/'stdout.log')
    active = None
    history = []
    seen = set()
    matches = []
    texts = [tail(path) for path in dict.fromkeys(paths)]
    if info.get('linux'):
        texts.append(command('journalctl', '-u', info['label'], '-n', '500', '-o', 'cat', '--no-pager', timeout=4) or '')
    for log in texts:
        for m in EVENT.finditer(log):
            entry = m.groups()
            if entry not in seen:
                seen.add(entry)
                matches.append(entry)
    for stamp, start, done, result in sorted(matches, key=lambda x:x[0]):
        when = dt.datetime.fromisoformat(stamp).replace(tzinfo=dt.timezone.utc).timestamp()
        if start is not None:
            active = {'name': start.strip(), 'started': when}
        elif done is not None:
            history.append({'name': done.strip(), 'result': result, 'finished': when,
                            'duration': round(when-active['started']) if active and active['name']==done.strip() else None})
            active = None
        else:
            active = None
    return active, history[-30:][::-1]


def github_api(gh, endpoint, method=None):
    """Return parsed data and a safe diagnosis; never expose raw stderr or tokens."""
    env = {**os.environ, 'GH_PROMPT_DISABLED': '1', 'GH_NO_UPDATE_NOTIFIER': '1'}
    try:
        proc = subprocess.run([gh, 'api', '--hostname', 'github.com', *(['--method', method] if method else []), endpoint],
                              capture_output=True, text=True, timeout=12, env=env,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, 'GitHub API request timed out'
    except OSError:
        return None, 'GitHub CLI could not be executed'
    if proc.returncode:
        message = proc.stderr.casefold()
        match = re.search(r'\bhttp\s+(\d{3})\b', message)
        status = int(match.group(1)) if match else None
        if status == 401 or any(term in message for term in (
                'gh auth login', 'not logged', 'authentication required', 'bad credentials')):
            reason = 'Not authenticated or credentials expired; run gh auth login'
        elif 'keychain' in message or 'credential store' in message:
            reason = 'GitHub CLI could not access saved credentials; check macOS Keychain'
        elif status == 429 or 'rate limit' in message:
            reason = 'GitHub API rate limit reached'
        elif status == 403:
            reason = 'HTTP 403: insufficient permissions or access restricted'
        elif status == 404:
            reason = 'HTTP 404: resource not found or private repository access denied'
        elif status is not None:
            reason = f'GitHub API HTTP {status}'
        elif any(term in message for term in ('connection', 'network', 'dial tcp', 'lookup', 'tls', 'certificate')):
            reason = 'GitHub network or TLS connection failed'
        else:
            reason = 'GitHub CLI request failed; run gh auth status and gh api in Terminal'
        return None, reason
    if method == 'POST' and not proc.stdout.strip():
        return {}, None
    try:
        return json.loads(proc.stdout), None
    except ValueError:
        return None, 'GitHub CLI returned invalid JSON'


QUEUE_STATUSES = ('queued', 'pending', 'requested')
RUN_FIELDS = ('id', 'name', 'display_title', 'created_at', 'html_url', 'status', 'head_branch')


def workflow_queue(get, project):
    """Read all relevant pending states, plus active runs for explicit cancellation."""
    out = {'queued': 0, 'queue_runs': [], 'active_runs': [], 'active_count': None}
    errors = []
    for status in (*QUEUE_STATUSES, 'in_progress'):
        page, error = get(f'repos/{project}/actions/runs?status={status}&per_page=30')
        if not isinstance(page, dict) or type(page.get('total_count')) is not int or not isinstance(page.get('workflow_runs'), list):
            errors.append(error or 'Unexpected workflow API response')
            if status != 'in_progress':
                out['queued'] = None
            continue
        key = 'active_runs' if status == 'in_progress' else 'queue_runs'
        if status == 'in_progress':
            out['active_count'] = page['total_count']
        if status != 'in_progress' and out['queued'] is not None:
            out['queued'] += page['total_count']
        # Some runs transition between status queries. Dedupe displayed IDs.
        for run in page.get('workflow_runs', []):
            if isinstance(run, dict) and type(run.get('id')) is int and run['id'] > 0:
                if not any(item['id'] == run['id'] for item in out[key]):
                    out[key].append({k: run.get(k) for k in RUN_FIELDS} | {'status': run.get('status') or status})
    if errors:
        out['queue_error'] = '; '.join(dict.fromkeys(errors))
    return out


def cancellation_candidates(get, project):
    """Snapshot IDs before cancellation so newly arriving runs are not swept up."""
    ids = set()
    for status in QUEUE_STATUSES:
        for page in range(1, 11):
            data, error = get(f'repos/{project}/actions/runs?status={status}&per_page=100&page={page}')
            if error or not isinstance(data, dict) or not isinstance(data.get('workflow_runs'), list):
                raise ValueError(error or 'Queue enumeration failed')
            runs = data['workflow_runs']
            ids.update(r['id'] for r in runs if isinstance(r, dict) and type(r.get('id')) is int and r['id'] > 0)
            if len(runs) < 100:
                break
        else:
            # GitHub's filtered list is limited to 1,000 results.
            raise ValueError('Queue exceeds safe enumeration limit; use GitHub directly')
    return sorted(ids)


def cancel_workflow(api, project, run_id, active=False):
    if type(run_id) is not int or run_id <= 0:
        raise ValueError('Invalid workflow run ID')
    endpoint = f'repos/{project}/actions/runs/{run_id}'
    data, error = api(endpoint)
    if error or not isinstance(data, dict):
        return 'failed', error or 'Could not verify workflow state'
    allowed = ('in_progress',) if active else QUEUE_STATUSES
    if data.get('status') not in allowed:
        return 'skipped', 'Run changed status; not cancelled'
    _, error = api(endpoint + '/cancel', 'POST')
    return ('failed', error) if error else ('requested', 'Cancellation requested')


def pause_path():
    return Path.home() / '.local/share/ci-host-locks/pause-builds'


def gh_data(config, cache, gh):
    if not gh:
        return {}
    url = urlsplit(str(config.get('gitHubUrl', '')))
    scope = url.path.strip('/').split('/')
    if url.hostname != 'github.com' or len(scope) not in (1, 2) or not all(
            re.fullmatch(r'[A-Za-z0-9_.-]+', p) for p in scope):
        return {'github': 'Unavailable', 'github_error': 'Repository or organization scope is unknown'}
    base = 'repos/' + '/'.join(scope) if len(scope) == 2 else 'orgs/' + scope[0]
    rid = str(config.get('agentId', ''))
    name = config.get('agentName')

    def get(endpoint):
        if endpoint not in cache:
            cache[endpoint] = github_api(gh, endpoint)
        return cache[endpoint]

    runner, error = (get(f'{base}/actions/runners/{rid}') if rid.isdigit()
                     else (None, 'Local runner ID is unavailable'))
    # If the recorded ID is absent or stale, try matching the unique registered
    # runner name. Do not mistake another runner for this one.
    if not isinstance(runner, dict) and isinstance(name, str) and name and (
            not rid.isdigit() or (error and error.startswith('HTTP 404'))):
        page, list_error = get(f'{base}/actions/runners?per_page=100')
        if isinstance(page, dict):
            matches = [r for r in page.get('runners', []) if isinstance(r, dict)
                       and r.get('name') == name]
            if len(matches) == 1:
                runner, error = matches[0], None
            else:
                error = 'Runner name not uniquely found in the first 100 registered runners'
        elif list_error:
            error = list_error
    out = {'github': 'Unavailable'}
    if isinstance(runner, dict) and runner.get('status') in ('online', 'offline'):
        out['github'] = ('Active' if runner.get('busy') else 'Idle') if runner['status'] == 'online' else 'Offline'
        out['runner_verified'] = (rid.isdigit() and str(runner.get('id')) == rid
                                  and runner.get('name') == name and type(runner.get('busy')) is bool)
        labels = runner.get('labels')
        out['runner_labels'] = [item['name'] for item in labels if isinstance(item, dict)
                                and isinstance(item.get('name'), str)] if isinstance(labels, list) else []
    else:
        out['github_error'] = error or 'Unexpected runner API response'
    # Queue permissions differ from runner administration permissions. Fetch
    # independently, even if runner lookup fails or the local ID is missing.
    if len(scope) == 2:
        result = workflow_queue(get, '/'.join(scope))
        out.update(result)
    return out


def github_poll(gh, runners, stop):
    """Poll independent repository scopes concurrently, sharing requests per scope."""
    groups = {}
    for runner in runners:
        groups.setdefault(runner.get('scope'), []).append(runner)
    limited = threading.Event()

    def scan(group):
        cache, results = {}, {}
        for runner in group:
            if stop.is_set() or limited.is_set():
                break
            try:
                data = gh_data({'gitHubUrl': runner['scope'], 'agentId': runner.get('runner_id'),
                                'agentName': runner['name']}, cache, gh)
                results[runner['id']] = {**data, 'github_updated': time.time()}
                if any('rate limit' in str(data.get(key, '')).lower()
                       for key in ('github_error', 'queue_error')):
                    limited.set()
            except Exception:
                results[runner['id']] = {'github': 'Unavailable', 'github_error': 'Unexpected GitHub polling error',
                                         'github_updated': time.time()}
        return cache, results

    cache, results = {}, {}
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix='github-poll') as pool:
        for group_cache, group_results in pool.map(scan, groups.values()):
            cache.update(group_cache)
            results.update(group_results)
    return cache, results, limited.is_set()


def github_poll_delay(poll_seconds, requests, elapsed):
    """Budget the complete start-to-start cycle, not an extra sleep after scanning."""
    interval = max(poll_seconds, (requests * 3600 + 2999) // 3000)
    return max(0, interval - elapsed)


def config_value(config, key, default=None):
    """Runner settings have appeared with different JSON key capitalization."""
    if not isinstance(config, dict):
        return default
    return next((v for k, v in config.items() if k.casefold() == key.casefold()
                 and v is not None and v != ''), default)


def project_identity(root, info, config, projects=None):
    """Prefer registered URLs; fall back to the standard service label.

    A service label encodes owner-repo with a hyphen. It is not reversible
    when the owner or repository contains hyphens, so only construct an API
    URL when the split is unambiguous. A label alone is still useful for display.
    """
    # An explicit path mapping is authoritative for dedicated repository runners.
    for path, repository in (projects or {}).items():
        if Path(path).expanduser().resolve() == root.resolve():
            return 'https://github.com/' + repository, repository, True
    raw = config_value(config, 'githubUrl', '')
    if isinstance(raw, str):
        try:
            url = urlsplit(raw)
            parts = url.path.strip('/').split('/')
            if (url.scheme in ('https', 'http') and url.hostname == 'github.com'
                    and len(parts) in (1, 2)
                    and all(re.fullmatch(r'[A-Za-z0-9_.-]+', p) for p in parts)):
                scope = 'https://github.com/' + '/'.join(parts)
                return scope, '/'.join(parts) if len(parts) == 2 else parts[0] + ' (organization)', len(parts) == 2
        except ValueError:
            pass
    label = info.get('label') or ''
    if not label:
        try:
            label = (root / '.service').read_text().strip()
        except OSError:
            pass
    label = Path(label).name
    if label.startswith('actions.runner.'):
        tail = label.removeprefix('actions.runner.').removesuffix('.service').removesuffix('.plist')
        agent = config_value(config, 'agentName', '')
        registration = ''
        if isinstance(agent, str) and agent and tail.casefold().endswith('.' + agent.casefold()):
            registration = tail[:-(len(agent) + 1)]
        elif '.' in tail:
            # Standard labels have a scope followed by the runner name.
            # A dotted runner/repository makes this ambiguous without agentName;
            # only accept a simple owner-repo label and one suffix component.
            candidate, suffix = tail.split('.', 1)
            if candidate.count('-') == 1 and '.' not in suffix and suffix:
                registration = candidate
        if registration and re.fullmatch(r'[A-Za-z0-9_.-]+', registration):
            if registration.count('-') == 1:
                owner, repo = registration.split('-', 1)
                if owner and repo:
                    return 'https://github.com/' + owner + '/' + repo, owner + '/' + repo, True
            return 'Unknown', registration + ' (service)', False
    return 'Unknown', 'Unknown project', False


def annotate_jobs(active, history, project, repository_scoped):
    # Organization runners can execute jobs from multiple repositories; the
    # listener completion log alone does not establish the actual repository.
    name = project if repository_scoped else 'Unknown project'
    if active is not None:
        active = {**active, 'project': name}
    return active, [{**j, 'project': name} for j in history]


def runner_display_name(name, host, project, repository_scoped):
    """Qualify a bare hostname for dedicated runners without changing identity."""
    if repository_scoped and isinstance(name, str) and isinstance(host, str):
        short_host = host.split('.', 1)[0]
        if name.casefold() == short_host.casefold() and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', project):
            return name + '-' + project.split('/', 1)[1]
    return name


def active_progress(root, config, active, rows):
    """Read only a live guard belonging to this runner's current job."""
    if not active or rows is None:
        return None
    try:
        work = config_value(config, 'workFolder', '_work')
        if not isinstance(work, str):
            return None
        path = root / work / '_temp' / 'runner-monitor-progress.json'
        if path.is_symlink() or path.stat().st_size > 8192:
            return None
        data = read_json(path)
        if not isinstance(data, dict):
            return None
        pid = data.get('pid')
        started = data.get('started')
        if (type(pid) is not int or pid not in rows or 'ci_guard.py' not in rows[pid][3]
                or type(started) not in (int, float) or not active['started'] - 2 <= started <= time.time() + 2):
            return None
        phase, kind, percent = data.get('phase'), data.get('kind'), data.get('percent')
        if not isinstance(phase, str) or len(phase) > 100 or kind not in ('tests', 'phases', 'count', 'unknown'):
            return None
        if percent is not None and (type(percent) is not int or not 0 <= percent <= 100):
            return None
        out = {'phase': phase, 'kind': kind, 'percent': percent}
        for key in ('completed', 'total'):
            v = data.get(key)
            if type(v) is int and 0 <= v <= 1000000:
                out[key] = v
        return out
    except (OSError, ValueError, TypeError, KeyError):
        return None


def local_snapshot(args):
    rows = process_table()
    host = socket.gethostname()
    runners = []
    for root, info in sorted(discover(args.root).items(), key=lambda x: str(x[0])):
        config = read_json(root / '.runner')
        listener, worker, cpu, ram, count = ((False, False, None, None, None) if rows is None else
                                            runner_processes(root, info, rows))
        active, history = events(root, info)
        projects = getattr(args, 'projects', {})
        scope, project, repository_scoped = project_identity(root, info, config, projects)
        explicit_project = any(Path(p).expanduser().resolve() == root for p in projects)
        active, history = annotate_jobs(active, history, project, repository_scoped)
        status = 'Unknown' if rows is None else 'Active' if worker else 'Listening' if listener else 'Stopped'
        name = config_value(config, 'agentName', root.name)
        runners.append({
            'id': runner_id(host, str(root)), 'host': host, 'local': True, 'cores': os.cpu_count() or 1,
            'name': name, 'display_name': runner_display_name(name, host, project, repository_scoped),
            'scope': scope,
            'project': project, 'repository_scoped': repository_scoped, 'explicit_project': explicit_project,
            'runner_id': config_value(config, 'agentId'), 'path': str(root),
            'service': info.get('label') or 'Manual / unregistered service',
            'status': status, 'cpu': cpu if rows is not None else None,
            'process_error': rows is None,
            'ram': ram if rows is not None else None, 'processes': count,
            'job': active if worker else None, 'history': history,
            'progress': active_progress(root, config, active, rows) if worker else None,
            'manageable': bool(args.manage and platform.system() == 'Darwin' and
                               info.get('plist') == str(HOME / 'Library/LaunchAgents' /
                                                        (str(info.get('label')) + '.plist')))
        })
    return {'runners': runners, 'updated': time.time(), 'host': host, 'cores': os.cpu_count() or 1,
            'message': ('Monitoring unavailable: process check failed. Retrying automatically; see service-error.log.'
                        if rows is None else '' if runners else
                        'No local runners found. Use --root to specify an installation or its parent.')}


def save_workers(value, path=None, cores=None):
    limit = max_workers(cores)
    if type(value) is not int or not 1 <= value <= limit:
        raise ValueError(f'Workers must be an integer between 1 and {limit}')
    # Selecting the automatic maximum clears a previously saved lower override.
    save_policy(path or POLICY_FILE, {'workers_override': value if value < limit else None})
    return value


class Monitor:
    def __init__(self, args):
        self.args = args
        self.gh = (shutil.which('gh') or ('/opt/homebrew/bin/gh' if Path('/opt/homebrew/bin/gh').is_file() else None)) if args.github else None
        self.snapshot = {'runners': [], 'updated': None, 'message': 'Collecting runner information…'}
        self.local = []
        self.remotes = {}
        self.api = {}
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.control_lock = threading.Lock()
        self.queue_lock = threading.Lock()
        self.queue_operation = {'running': False, 'message': ''}
        self.api_wake = threading.Event()
        self.local_wake = threading.Event()
        self.metrics = {}
        self.history = History(args.state / 'history.sqlite3')
        self.storage = Storage(args.state / 'storage.sqlite3', POLICY_FILE, self.storage_idle, self.control_lock)
        self.auto = AutoRunners(args.state / 'auto-runners.json')

    def local_loop(self):
        while not self.stop.is_set():
            self.local_wake.clear()
            try:
                local = local_snapshot(self.args)
                if time.time() - self.metrics.get('updated', 0) >= 15:
                    self.metrics = host_metrics([r['path'] for r in local['runners']])
                with self.lock:
                    self.local = local['runners']
                    runners = [dict(r) for r in self.local]
                    hosts = []
                    for alias, remote in self.remotes.items():
                        hosts.append({'alias': alias, 'status': remote['status'], 'updated': remote.get('updated')})
                        runners.extend(dict(r) for r in remote['runners'])
                    for r in runners:
                        r.update(self.api.get(r['id'], {}))
                    automation = self.auto.public(runners, bool(self.args.manage and self.gh and platform.system() == 'Darwin'))
                    for r in runners:
                        if r['id'] in automation['runners']:
                            r['automation'] = automation['runners'][r['id']]
                    self.snapshot = {**local, 'runners': runners, 'hosts': hosts,
                                     'automation': automation,
                                     'github_enabled': bool(self.gh), 'github_requested': self.args.github,
                                     'host_metrics': self.metrics,
                                     'storage_policy': settings(POLICY_FILE),
                                     'queue_policy': {'paused': pause_path().is_file(),
                                                      'manageable': bool(self.args.manage and self.gh),
                                                      'operation': dict(self.queue_operation)},
                                     'ci_policy': {'workers': worker_count(POLICY_FILE),
                                                   'max_workers': max_workers(),
                                                   'manageable': self.args.manage}}
                notices = self.history.record(runners)
                if self.args.notify and platform.system() == 'Darwin':
                    for notice in notices:
                        notify_mac(notice)
            except Exception as exc:
                with self.lock:
                    self.snapshot = {**self.snapshot, 'message': 'Collection error: ' + type(exc).__name__}
            self.local_wake.wait(self.args.interval)

    def storage_idle(self, runner):
        # An online listener may accept work between an API check and deletion.
        # Out-of-job cleanup therefore requires a persistently disabled service.
        # Online runners clean their own caches under the workflow guard.
        if not runner.get('local') or not runner.get('manageable'):
            return False
        root = Path(runner['path'])
        info = discover(self.args.root).get(root)
        if not info or info.get('system'):
            return False
        rows = process_table()
        if rows is None or any(runner_processes(root, info, rows)[:2]):
            return False
        label = info.get('label', '')
        if not re.fullmatch(r'actions\.runner\.[A-Za-z0-9_.-]+', label):
            return False
        disabled = command('/bin/launchctl', 'print-disabled', 'gui/' + str(os.getuid()))
        return bool(disabled and re.search(r'"' + re.escape(label) + r'"\s*=>\s*(?:true|disabled)\b', disabled))

    def storage_loop(self):
        last = 0
        while not self.stop.is_set():
            try:
                with self.lock:
                    runners = [{**r, **self.api.get(r['id'], {})} for r in self.local]
                if runners and (time.monotonic() - last >= 300 or self.storage.pending):
                    self.storage.tick(runners, self.args.manage)
                    last = time.monotonic()
            except Exception as exc:
                with self.storage.lock:
                    self.storage.snapshot = {**self.storage.snapshot,
                                             'message': 'Storage maintenance error: ' + type(exc).__name__}
                last = time.monotonic()
            self.stop.wait(5)

    def storage_action(self, data):
        if not self.args.manage:
            raise ValueError('Storage management is disabled; enable --manage')
        if data.get('action') == 'cleanup':
            self.storage.request()
            return {'message': 'Idle cleanup queued; results appear in Storage'}
        if data.get('action') == 'settings':
            updates = data.get('settings')
            if not isinstance(updates, dict) or set(updates) != set(DEFAULTS):
                raise ValueError('Provide all supported storage settings')
            save_policy(POLICY_FILE, updates)
            return {'message': 'Storage settings saved; future builds use the new minimum'}
        raise ValueError('Unknown storage action')

    def remote_loop(self, alias):
        while not self.stop.is_set():
            try:
                data = remote_snapshot(alias)
                runners = []
                for r in data['runners']:
                    # Never accept remote management capabilities.
                    r = dict(r)
                    r.update(id=runner_id(alias, str(r['path'])), host=alias, local=False, manageable=False)
                    runners.append(r)
                with self.lock:
                    self.remotes[alias] = {'runners': runners, 'status': 'Reachable', 'updated': time.time()}
            except Exception:
                with self.lock:
                    previous = self.remotes.get(alias, {})
                    runners = [{**r, 'status': 'Unknown', 'cpu': None, 'ram': None, 'job': None}
                               for r in previous.get('runners', [])]
                    self.remotes[alias] = {'runners': runners, 'status': 'Unreachable',
                                           'updated': previous.get('updated')}
            self.stop.wait(max(10, self.args.interval))

    def api_loop(self):
        while not self.stop.is_set():
            started = time.monotonic()
            self.api_wake.clear()
            with self.lock:
                runners = list(self.local) + [r for remote in self.remotes.values() for r in remote['runners']]
            cache, new, rate_limited = github_poll(self.gh, runners, self.stop)
            with self.lock:
                self.api = new
            self.local_wake.set()
            if not rate_limited and self.args.manage and platform.system() == 'Darwin' and not self.stop.is_set():
                if self.control_lock.acquire(blocking=False):
                    try:
                        with self.lock:
                            local = [{**r, **new.get(r['id'], {})} for r in self.local]
                            metrics = dict(self.metrics)
                            updated = self.snapshot.get('updated') or 0
                        if time.time() - updated <= 60:
                            def get(endpoint):
                                if endpoint not in cache:
                                    cache[endpoint] = github_api(self.gh, endpoint)
                                return cache[endpoint]
                            self.auto.tick(local, metrics, get, self.auto_control, pause_path().is_file())
                    except Exception as exc:
                        self.auto.error = 'Automatic management suspended: ' + type(exc).__name__
                    finally:
                        self.control_lock.release()
                        self.local_wake.set()
            # Leave budget for job-detail lookups, other GitHub clients and retries.
            # Count cached requests, including job lookups, with a conservative 3k/h ceiling.
            delay = self.auto.policy['poll_seconds'] if self.auto.policy['enabled'] else 60
            delay = github_poll_delay(delay, len(cache), time.monotonic() - started)
            if rate_limited or any('rate limit' in str(error or '').lower() for _, error in cache.values()):
                self.auto.reasons.update({r['id']: 'GitHub API rate limit; backing off' for r in runners})
                self.stop.wait(300)
            else:
                self.api_wake.wait(delay)

    def auto_action(self, data):
        if not self.args.manage or not self.gh or platform.system() != 'Darwin':
            raise ValueError('Automatic management requires macOS, GitHub integration and management')
        if not self.control_lock.acquire(blocking=False):
            raise ValueError('Another service or cleanup operation is in progress; retry shortly')
        try:
            with self.lock:
                runners = list(self.local)
            return self.auto.configure(data, runners)
        finally:
            self.control_lock.release()
            self.local_wake.set()
            self.api_wake.set()

    def auto_control(self, runner, action):
        # Called only under the same lock as manual management and storage cleanup.
        if self.stop.is_set():
            raise ValueError('Monitor stopping')
        root = Path(runner['path'])
        info = discover(self.args.root).get(root)
        if not info or info.get('system') or info.get('plist') != str(HOME / 'Library/LaunchAgents' / (str(info.get('label')) + '.plist')):
            raise ValueError('Runner service changed')
        config = read_json(root / '.runner')
        _, project, scoped = project_identity(root, info, config, self.args.projects)
        rid = str(config_value(config, 'agentId', ''))
        if not scoped or project != runner['project'] or rid != str(runner['runner_id']) or not rid.isdigit():
            raise ValueError('Runner registration changed')
        if action == 'stop':
            queue = workflow_queue(lambda endpoint: github_api(self.gh, endpoint), project)
            if queue.get('queue_error') or queue.get('queued') != 0 or queue.get('active_count') != 0:
                raise ValueError('Workflow pending, active or unverified; not stopping')
        else:
            with self.lock:
                metrics = dict(self.metrics)
            block = resource_block(metrics, self.auto.policy, time.time(), pause_path().is_file())
            if block:
                raise ValueError(block)
            data, error = github_api(self.gh, f'repos/{project}/actions/runners/{rid}')
            if error or not isinstance(data, dict) or str(data.get('id')) != rid or data.get('name') != config_value(config, 'agentName') or data.get('status') != 'offline' or data.get('busy') is not False:
                raise ValueError('GitHub registration or offline state changed')
        return self._control_one(root, info, action)

    def manual_auto_override(self, root, action):
        if hasattr(self, 'auto'):
            self.auto.manual_action(runner_id(socket.gethostname(), str(root)), action)

    def queue_projects(self):
        # Only repository-scoped, locally registered projects may be mutated.
        with self.lock:
            return {r['project'] for r in self.local if r.get('local') and r.get('repository_scoped')
                    and isinstance(r.get('project'), str)
                    and re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', r['project'])
                    and r['project'].split('/')[0] not in ('.', '..')
                    and r['project'].split('/')[1] not in ('.', '..')}

    def queue_action(self, data):
        if not self.args.manage or not self.gh:
            raise ValueError('Enable management and GitHub integration first')
        action = data.get('action')
        if action not in ('clear_all', 'clear_project', 'cancel_queued', 'cancel_active', 'pause', 'resume'):
            raise ValueError('Unknown queue operation')
        if action in ('pause', 'resume'):
            path = pause_path()
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if action == 'pause':
                path.touch(mode=0o600, exist_ok=True)
            else:
                path.unlink(missing_ok=True)
            return {'message': 'Guarded builds paused; running builds continue' if action == 'pause'
                    else 'Guarded builds resumed', 'paused': path.is_file()}
        projects = self.queue_projects()
        project = data.get('project')
        if action != 'clear_all' and (not isinstance(project, str) or project not in projects):
            raise ValueError('Project is not a locally registered repository')
        if action == 'clear_all' and not projects:
            raise ValueError('No local repository queues found')
        run_id = data.get('run_id')
        if action in ('cancel_queued', 'cancel_active') and (type(run_id) is not int or run_id <= 0):
            raise ValueError('Invalid workflow run ID')
        if data.get('confirmed') is not True:
            raise ValueError('Explicit cancellation confirmation required')
        if not self.queue_lock.acquire(blocking=False):
            raise ValueError('Another queue cancellation is running')
        targets = sorted(projects) if action == 'clear_all' else [project]
        self.queue_operation = {'running': True, 'message': 'Preparing cancellation…',
                                'requested': 0, 'skipped': 0, 'failed': 0}
        def work():
            totals = {'requested': 0, 'skipped': 0, 'failed': 0}
            failures = []
            def api(endpoint, method=None):
                return github_api(self.gh, endpoint, method) if method else github_api(self.gh, endpoint)
            try:
                for target in targets:
                    if self.stop.is_set():
                        break
                    try:
                        ids = cancellation_candidates(api, target) if action.startswith('clear_') else [run_id]
                        for identifier in ids:
                            if self.stop.is_set():
                                break
                            result, message = cancel_workflow(api, target, identifier, action == 'cancel_active')
                            totals[result] += 1
                            if result == 'failed' and len(failures) < 10:
                                failures.append(f'{target} #{identifier}: {message}')
                            self.queue_operation = {'running': True, **totals,
                                                    'message': f'Processing {target}…'}
                    except (ValueError, OSError, RuntimeError) as exc:
                        totals['failed'] += 1
                        if len(failures) < 10:
                            failures.append(f'{target}: {exc}')
            finally:
                self.queue_operation = {'running': False, **totals,
                    'message': ('Cancellation requested: {requested}; skipped: {skipped}; failed: {failed}'
                                .format(**totals)) + (' — ' + '; '.join(failures) if failures else '')}
                self.api_wake.set()
                self.queue_lock.release()
        try:
            threading.Thread(target=work, daemon=True).start()
        except Exception:
            self.queue_lock.release()
            raise
        return {'message': 'Cancellation operation started; see Queue for results'}

    def set_workers(self, value):
        if not self.args.manage:
            raise ValueError('CI management is disabled; enable --manage')
        return save_workers(value)

    def _control_one(self, root, info, action):
        rows = process_table()
        if rows is None:
            raise ValueError('Local runner process state unavailable')
        listener, worker, *_ = runner_processes(root, info, rows)
        if worker:
            raise ValueError('Active job; skipped')
        if action == 'start' and listener:
            return 'Already running'
        if action in ('stop', 'restart') and listener:
            # Query GitHub immediately instead of relying on cached idle state.
            config = read_json(root / '.runner')
            scope, project, scoped = project_identity(root, info, config, self.args.projects)
            rid = str(config_value(config, 'agentId', ''))
            if not self.gh or not scoped or not rid.isdigit():
                raise ValueError('Cannot verify GitHub idle state; skipped')
            data, error = github_api(self.gh, f'repos/{project}/actions/runners/{rid}')
            if error or not isinstance(data, dict) or data.get('status') != 'online' or data.get('busy') is not False:
                raise ValueError('GitHub reports busy or unknown state; skipped')
            rows = process_table()
            if rows is None or runner_processes(root, info, rows)[1]:
                raise ValueError('Active job or unknown state; skipped')
        return manage_agent(info, action, False)

    def control(self, key, action):
        if action == 'sleep':
            return self.auto_action({'action': 'sleep', 'id': key})['message']
        if not self.args.manage or platform.system() != 'Darwin':
            raise ValueError('Runner management is disabled')
        if action not in ('start', 'stop', 'restart'):
            raise ValueError('Invalid operation')
        if not self.control_lock.acquire(blocking=False):
            raise ValueError('Another service or cleanup operation is in progress')
        try:
            discovered = discover(self.args.root)
            if key == 'all':
                if action not in ('start', 'stop'):
                    raise ValueError('Bulk operation supports start and stop only')
                results = []
                for root, info in sorted(discovered.items(), key=lambda item: str(item[0])):
                    if info.get('system') or not info.get('label') or info.get('plist') != str(HOME / 'Library/LaunchAgents' / (info['label'] + '.plist')):
                        continue
                    config = read_json(root / '.runner')
                    _, project, _ = project_identity(root, info, config, self.args.projects)
                    try:
                        result = self._control_one(root, info, action)
                        self.manual_auto_override(root, action)
                    except (ValueError, RuntimeError, OSError) as exc:
                        result = 'Skipped/failed: ' + str(exc)
                    results.append(project + ': ' + result)
                return '; '.join(results) if results else 'No manageable local runner services'
            for root, info in discovered.items():
                if runner_id(socket.gethostname(), str(root)) == key:
                    result = self._control_one(root, info, action)
                    self.manual_auto_override(root, action)
                    return result
            raise ValueError('Unknown local runner')
        finally:
            self.control_lock.release()
            # A partial or failed operation may also have changed service state.
            self.local_wake.set()
            self.api_wake.set()


HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Actions Runner Monitor</title><style>
:root{color-scheme:dark;--bg:#10151c;--panel:#181f29;--line:#303b49;--text:#e7edf5;--muted:#99a8bb;--blue:#70aafa;--green:#49d59a;--yellow:#f2c36a;--red:#ff8585}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:13px -apple-system,BlinkMacSystemFont,system-ui,sans-serif}main{max-width:1600px;margin:auto;padding:18px 22px}header{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px}h1{font-size:24px;margin:0 0 4px;letter-spacing:-.6px}h2{font-size:15px;margin:0;overflow-wrap:anywhere}h3{font-size:12px;color:var(--muted);margin:12px 0 6px}.muted,small{color:var(--muted)}small{font-size:11px}.summary{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));gap:8px;margin:10px 0}.tile{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:9px 12px}.big{font-size:23px;font-weight:650;font-variant-numeric:tabular-nums;margin-top:3px}.top,.line{display:flex;justify-content:space-between;gap:8px;align-items:center}.status{font-size:11px;font-weight:650;white-space:nowrap}.status:before{content:"";display:inline-block;width:6px;height:6px;border-radius:50%;background:currentColor;margin-right:5px;vertical-align:1px}.Active,.Succeeded{color:var(--green)}.Listening,.Idle,.Sleeping,.Disabled{color:var(--blue)}.Stopped,.Offline,.Failed{color:var(--red)}.Unknown,.Canceled,.Cancelled,.Unavailable{color:var(--yellow)}.scope,.path{overflow-wrap:anywhere}.path{font-size:11px;color:var(--muted);margin-top:3px}.foot{margin-top:18px;color:var(--muted);font-size:11px;line-height:1.55}a{color:var(--blue)}.warning{color:var(--yellow);margin:6px 0;overflow-wrap:anywhere}.warning:empty,.notice:empty{display:none}button,input,select{background:var(--panel);border:1px solid var(--line);border-radius:6px;color:var(--text);padding:6px 9px;font:inherit}button{cursor:pointer}button:hover:not(:disabled){border-color:var(--blue)}button:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible,a:focus-visible{outline:2px solid var(--blue);outline-offset:2px}button:disabled{opacity:.45;cursor:not-allowed}.panel{background:var(--panel);border:1px solid var(--line);border-radius:9px;overflow:hidden}.table-toolbar{padding:10px 12px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}.filters{display:flex;gap:7px;align-items:center;flex-wrap:wrap}.filters input{width:185px}.table-wrap{overflow:auto}.runner-table{width:100%;border-collapse:collapse;min-width:890px;font-variant-numeric:tabular-nums}.runner-table th{text-align:left;color:var(--muted);font-size:11px;font-weight:600;background:var(--bg);padding:8px 10px;white-space:nowrap}.runner-table td{padding:7px 10px;border-top:1px solid var(--line);vertical-align:middle}.runner-table tr.active-row{background:rgba(73,213,154,.045)}.runner-table tr.problem-row{background:rgba(255,133,133,.045)}.runner-table tr:hover{background:rgba(112,170,250,.055)}.runner-table .number{text-align:right;white-space:nowrap}.runner-table .runner-name{font-weight:650;color:var(--text);white-space:nowrap}.runner-table .secondary{font-size:11px;color:var(--muted);display:block;margin-top:2px}.runner-table .job-cell{max-width:210px;overflow-wrap:anywhere}.runner-table .detail-toggle{font-size:11px;padding:4px 8px;white-space:nowrap}.runner-table .detail-toggle[aria-expanded=true]{border-color:var(--blue);color:var(--blue)}.runner-table .last-result{white-space:nowrap}.runner-table .empty{padding:18px;text-align:center;color:var(--muted)}.detail-panel{border-top:1px solid var(--line);padding:12px;background:var(--bg)}.detail-panel[hidden]{display:none}.detail-head{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px}.detail-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px}.detail-grid section{min-width:0}.detail-info{overflow-wrap:anywhere;font-size:12px}.history{max-height:190px;overflow:auto;margin-top:4px}.entry{display:grid;grid-template-columns:1fr auto;gap:3px 8px;padding:5px 0;border-bottom:1px solid var(--line);overflow-wrap:anywhere}.entry small{grid-column:1/-1}.entry:last-child{border:0}.detail-grid h3{margin-top:3px}.details-text{font-size:12px;margin:4px 0}.overview{display:grid;grid-template-columns:minmax(0,3fr) minmax(220px,1fr);gap:8px;margin:10px 0}.overview .extension{margin:0;padding:10px 12px}.overview .extension h2{margin:0 0 7px}.overview .controls{margin-top:5px}.overview p{margin:5px 0}.host-metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px 10px}.host-metric{min-width:0}.host-metric strong{display:block;font-size:15px;margin-top:2px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.host-metric small{display:block}.host-metric.disk{grid-column:span 2}.ext-tabs{display:flex;gap:6px;flex-wrap:wrap;margin:13px 0 8px}.ext-tabs button[aria-pressed=true]{background:var(--panel);border-color:var(--blue);color:var(--blue)}.ext-tabs button{background:transparent}.extension[hidden],.ext-tabs [hidden]{display:none!important}.extension{margin:0 0 8px}.subtle{font-size:11px;color:var(--muted)}@media(max-width:900px){main{padding:12px}.summary{grid-template-columns:repeat(3,minmax(0,1fr))}.overview{grid-template-columns:1fr}.host-metrics{grid-template-columns:repeat(4,minmax(0,1fr))}}@media(max-width:520px){.summary{grid-template-columns:repeat(2,minmax(0,1fr))}.host-metrics{grid-template-columns:repeat(2,minmax(0,1fr))}.filters input{width:150px}.big{font-size:20px}}
.job-progress{margin-top:4px;min-width:90px;max-width:210px}.job-progress progress{width:100%;height:6px;display:block;accent-color:var(--green)}.job-progress .secondary{font-size:10px;line-height:1.3}.job-progress progress:indeterminate{accent-color:var(--blue)}
.mobile-runners{display:none}
@media(max-width:600px){
main{padding:12px max(12px,env(safe-area-inset-right)) max(18px,env(safe-area-inset-bottom)) max(12px,env(safe-area-inset-left))}
body{font-size:14px}h1{font-size:22px}header{margin-bottom:10px;gap:8px}header>div:last-child{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
button,input,select{min-height:44px;font-size:16px}button{font-size:14px}
.summary{grid-template-columns:repeat(3,minmax(0,1fr));gap:6px}.tile{padding:8px;min-width:0}.tile .muted{font-size:11px;line-height:1.3}.big{font-size:20px;overflow-wrap:anywhere}
.overview{grid-template-columns:1fr}.overview .extension{min-width:0}.host-metrics{grid-template-columns:repeat(2,minmax(0,1fr))}
.table-toolbar{align-items:stretch;padding:12px}.filters{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));width:100%}.filters input{grid-column:1/-1;width:100%}.filters select{width:100%;min-width:0}
.runner-table{display:none}.mobile-runners{display:grid;gap:8px;padding:0 10px 10px}.mobile-card{background:var(--bg);border:1px solid var(--line);border-radius:9px;padding:12px;min-width:0}.mobile-card.active-row{border-left:3px solid var(--green)}.mobile-card.problem-row{border-left:3px solid var(--red)}.mobile-card h3{color:var(--text);font-size:16px;margin:0;overflow-wrap:anywhere}.mobile-card .secondary{display:block;color:var(--muted);font-size:12px;overflow-wrap:anywhere}.mobile-status{display:flex;flex-wrap:wrap;gap:6px 12px;margin:8px 0}.mobile-status .status{white-space:normal}.mobile-job{margin:8px 0;overflow-wrap:anywhere}.mobile-card .job-progress{max-width:none}.mobile-card progress{height:8px}.mobile-metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin:10px 0}.mobile-metrics strong{display:block;font-size:16px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.mobile-actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.mobile-actions>button{flex:1;min-width:100px}.mobile-actions .detail-toggle{font-size:14px}.detail-panel{padding:10px}.detail-grid{grid-template-columns:minmax(0,1fr)}.ext-tabs{display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}.ext-tabs button{white-space:normal;overflow-wrap:anywhere}.extension{min-width:0}.extension .line{flex-wrap:wrap}.guard-header .guard-detail{flex-basis:100%}
}
</style></head><body><main><header><div><h1>Actions Runner Monitor</h1><div class="muted" id="host">Local runner dashboard</div></div><div><button id="pause">Pause refresh</button> <small id="updated">Connecting…</small></div></header>
<section id="summary" class="summary" aria-label="Runner totals"></section>
<section id="overview" class="overview" aria-label="Host resources and CI settings"></section>
<div id="message" class="warning" role="status"></div>
<section class="panel" aria-label="Runners"><div class="table-toolbar"><div><h2>Runners <small id="runner-count"></small></h2></div><div class="filters"><button id="start-all" type="button">Start all</button><button id="stop-all" type="button">Stop all</button><button id="sleep-all" type="button" disabled>Sleep all</button><input id="runner-search" type="search" placeholder="Find a runner…" aria-label="Find a runner"><select id="runner-filter" aria-label="Filter runners"><option value="all">All statuses</option><option value="active">Active</option><option value="idle">Listening</option><option value="sleeping">Sleeping</option><option value="attention">Needs attention</option></select><select id="runner-sort" aria-label="Sort runners"><option value="attention">Active / issues first</option><option value="name">Project A–Z</option><option value="cpu">Highest CPU</option><option value="ram">Highest memory</option></select></div></div>
<div class="table-wrap"><table class="runner-table"><thead><tr><th scope="col">Project / runner</th><th scope="col">Local</th><th scope="col">GitHub</th><th scope="col">Current job</th><th scope="col" class="number">CPU %</th><th scope="col" class="number">RSS MB</th><th scope="col" class="number">Queued</th><th scope="col">Last result</th><th scope="col">Service</th><th scope="col">Details</th></tr></thead><tbody id="runners"><tr><td colspan="10" class="empty">Connecting…</td></tr></tbody></table></div><div id="mobile-runners" class="mobile-runners" aria-label="Runner cards"></div><div id="runner-detail" class="detail-panel" hidden></div></section>
<nav id="extension-tabs" class="ext-tabs" aria-label="Additional monitoring views"></nav><section id="extensions"></section>
<div class="foot">CPU is summed process CPU (% of one core); RSS may include shared pages. Queues are repository-wide workflow counts, not runner assignments. History is locally observed, not all GitHub runs. Listening does not guarantee GitHub connectivity. Localhost management · optional read-only LAN access.</div></main><script>
const $=id=>document.getElementById(id);const node=(tag,text,cls)=>{let e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e};const add=(p,tag,t,c)=>{let e=node(tag,t,c);p.append(e);return e};const fmt=n=>n==null?'—':Number(n).toLocaleString();const clock=t=>t?new Date(t*1000).toLocaleString():'—';const duration=s=>{if(s==null)return '—';s=Math.max(0,Math.floor(s));return (Math.floor(s/3600)?Math.floor(s/3600)+'h ':'')+Math.floor(s%3600/60)+'m '+s%60+'s'};
let paused=false,lastData=null,selectedRunner=null;
$('pause').onclick=()=>{paused=!paused;$('pause').textContent=paused?'Resume refresh':'Pause refresh';if(!paused)refresh()};
const recent=r=>(r.history||[])[0];
function startAge(start,now){
    const hour=3600,day=24*hour,week=7*day;
    const age=Math.max(0,Math.floor(now-start));
    if(age<hour)return duration(age);
    if(age<2*hour)return Math.floor(age/hour)+'h '+Math.floor(age%hour/60)+'m';
    if(age<48*hour)return Math.floor(age/hour)+'h';
    if(age<week)return Math.floor(age/day)+'d '+Math.floor(age%day/hour)+'h';
    if(age<4*week)return Math.floor(age/week)+'w '+Math.floor(age%week/day)+'d';
    // Use calendar months in UTC, clamping anniversaries to the last day
    // of shorter months (e.g. January 31 -> February 28 or 29).
    const began=new Date(start*1000),end=new Date(now*1000);
    const anniversary=n=>{
        const date=new Date(began),originalDay=date.getUTCDate();
        date.setUTCDate(1);
        date.setUTCMonth(date.getUTCMonth()+n);
        const monthEnd=new Date(date);
        monthEnd.setUTCMonth(monthEnd.getUTCMonth()+1,0);
        date.setUTCDate(Math.min(originalDay,monthEnd.getUTCDate()));
        return date.getTime()/1000;
    };
    let months=(end.getUTCFullYear()-began.getUTCFullYear())*12+end.getUTCMonth()-began.getUTCMonth();
    if(anniversary(months)>now)months--;
    if(months>=13)return 'more than 1 year';
    // Honor the 28-day display cutoff even before the first calendar anniversary.
    if(months<1)return '1mo 0w';
    return months+'mo '+Math.floor((now-anniversary(months))/week)+'w';
}
function lastResultTiming(j,now=Date.now()/1000){
    if(!Number.isFinite(j.duration)||j.duration<0)return 'Duration and start time unavailable';
    const elapsed='in '+duration(j.duration);
    if(!Number.isFinite(j.finished)||j.finished<=0)return elapsed+', start time unavailable';
    return elapsed+', '+startAge(j.finished-j.duration,now)+' ago';
}
const attention=r=>(!r.automation?.sleeping&&(!['Active','Listening'].includes(r.status)||['Offline','Unavailable'].includes(r.github)))||!!r.github_error||!!r.queue_error||recent(r)?.result==='Failed';
const localState=r=>r.process_error?'Monitoring unavailable':r.automation?.sleeping?(r.automation.mode==='disabled'?'Disabled':'Sleeping'):(r.status||'Unknown');
const priority=r=>r.status==='Active'?0:attention(r)?1:2;
const titleFor=r=>r.project||r.scope||r.display_name||r.name||'Unknown project';
function filteredRunners(data){
    const q=$('runner-search').value.trim().toLowerCase(),filter=$('runner-filter').value,sort=$('runner-sort').value;
    return (data.runners||[]).filter(r=>{
        if(q&&![r.project,r.scope,r.name,r.display_name,r.host,r.job?.name].some(x=>String(x||'').toLowerCase().includes(q)))return false;
        return filter==='all'||filter==='active'&&r.status==='Active'||filter==='idle'&&r.status==='Listening'||filter==='sleeping'&&localState(r)==='Sleeping'||filter==='attention'&&attention(r);
    }).sort((a,b)=>{
        const alpha=titleFor(a).localeCompare(titleFor(b))||String(a.name).localeCompare(String(b.name));
        if(sort==='name')return alpha;
        if(sort==='cpu'||sort==='ram')return (b[sort]??-1)-(a[sort]??-1)||alpha;
        return priority(a)-priority(b)||alpha;
    });
}
function renderDetails(data,visible){
    const panel=$('runner-detail'),r=(data.runners||[]).find(x=>x.id===selectedRunner);
    const scroll=panel.querySelector('.history')?.scrollTop||0;
    panel.replaceChildren();panel.hidden=!r||!visible.some(x=>x.id===selectedRunner);
    if(panel.hidden)return;
    panel.dataset.runnerId=r.id;
    const head=add(panel,'div',undefined,'detail-head');add(head,'h2',(r.display_name||r.name)+' · Details');
    const close=add(head,'button','Close');close.dataset.focusKey='close';close.onclick=()=>{selectedRunner=null;redraw();document.querySelector('[data-focus-key="'+r.id+'"]')?.focus()};
    const grid=add(panel,'div',undefined,'detail-grid');
    const info=add(grid,'section',undefined,'detail-info');add(info,'h3','Runner information');
    for(const [label,v] of [['Repository',titleFor(r)],['Host',r.host],['Registered name',r.name],['Runner ID',r.runner_id],['Installation',r.path],['Service',r.service],['Processes',r.processes],['GitHub updated',clock(r.github_updated)]]){const line=add(info,'div',undefined,'details-text');add(line,'small',label+': ');add(line,'span',v??'—')}
    if(r.github_error)add(info,'div',r.github_error,'warning');if(r.queue_error)add(info,'div','Queue: '+r.queue_error,'warning');
    const jobs=add(grid,'section');add(jobs,'h3','Current job');
    add(jobs,'div',r.process_error?'Monitoring unavailable · current job cannot be checked':r.job?r.job.name:r.status==='Active'?'Active worker · name unavailable':'No active worker');
    if(r.job)add(jobs,'div',(r.job.project||'Unknown project')+' · '+duration(Date.now()/1000-r.job.started)+' elapsed','path');showProgress(jobs,r);
    add(jobs,'h3','Management');if(!r.manageable)add(jobs,'div','Management unavailable','muted');else if(window.runnerControls)window.runnerControls(jobs,r,false,data.automation);
    const history=add(grid,'section');add(history,'h3','Recent completed jobs');const list=add(history,'div',undefined,'history');
    if(!(r.history||[]).length)add(list,'div','No observed completions yet.','muted');
    for(const j of r.history||[]){const e=add(list,'div',undefined,'entry');add(e,'strong',j.name);add(e,'span',j.result,j.result);add(e,'small',(j.project||titleFor(r))+' · '+clock(j.finished)+' · '+duration(j.duration))}
    list.scrollTop=scroll;
}
function render(d){
    const rs=d.runners||[];lastData=d;
    $('host').textContent=(d.host||'Mac')+' · '+(d.cores||'—')+' logical cores · '+(d.github_enabled?'GitHub API enabled':'Local monitoring');
    $('updated').textContent='Updated '+clock(d.updated);
    $('message').textContent=d.message||(d.github_requested&&!d.github_enabled?'GitHub CLI not found. Local monitoring remains available.':'');
    const sum=$('summary');sum.replaceChildren();const scopes=new Map();
    for(const r of rs)if(r.scope&&r.queued!==undefined&&(!scopes.has(r.scope)||(r.github_updated||0)>(scopes.get(r.scope).github_updated||0)))scopes.set(r.scope,r);
    const queued=scopes.size&&[...scopes.values()].every(r=>Number.isFinite(r.queued))?[...scopes.values()].reduce((a,r)=>a+r.queued,0):'—';
    for(const [label,v,cls] of [['Runners',rs.length,''],['Active',rs.filter(x=>x.status==='Active').length,'Active'],['Listening',rs.filter(x=>x.status==='Listening').length,'Listening'],['Needs attention',rs.filter(attention).length,'Unknown'],['Queued workflows',queued,''],['Runner RSS',rs.length&&rs.every(x=>x.ram!=null)?fmt(rs.reduce((a,x)=>a+x.ram,0))+' MB':'—','']]){const e=add(sum,'div',undefined,'tile');add(e,'div',label,'muted');add(e,'div',v,'big '+cls)}
    renderTable(d);
}
function showProgress(parent,r){
    if(r.status!=='Active')return;
    const p=r.progress,box=add(parent,'div',undefined,'job-progress');
    const bar=add(box,'progress');bar.max=100;
    const measured=p&&Number.isInteger(p.percent)&&p.percent>=0&&p.percent<=100;
    if(measured)bar.value=p.percent;
    const label=measured?p.percent+'% '+(p.kind==='tests'?'tests':'phases')+' · '+p.phase:
        p?.kind==='count'?(p.completed??0)+' tests completed · total unknown':p?.phase||'Progress not reported';
    bar.setAttribute('aria-label',label);
    add(box,'span',label,'secondary');
}
function renderMobile(rs,automation){
    const parent=$('mobile-runners');parent.replaceChildren();
    if(!rs.length){add(parent,'p','No runners match the current filters.','muted');return}
    for(const r of rs){
        const card=add(parent,'article',undefined,'mobile-card '+(r.status==='Active'?'active-row':attention(r)?'problem-row':''));
        add(card,'h3',titleFor(r));add(card,'span',r.display_name||r.name,'secondary');if(r.automation)add(card,'span',r.automation.mode.replaceAll('_',' ')+' · '+(r.automation.sleep_requested?'Sleep requested · ':'')+r.automation.reason,'secondary');
        const states=add(card,'div',undefined,'mobile-status');
        add(states,'span','Local: '+localState(r),'status '+localState(r));
        add(states,'span','GitHub: '+(r.github||'—'),r.github?'status '+r.github:'muted');
        if(r.github_error||r.queue_error)add(card,'p',[r.github_error,r.queue_error].filter(Boolean).join(' · '),'warning');
        if(r.job||r.status==='Active'){const job=add(card,'div',undefined,'mobile-job');add(job,'strong',r.job?.name||'Active worker');if(r.job)add(job,'span',duration(Date.now()/1000-r.job.started),'secondary');showProgress(job,r)}
        const metrics=add(card,'div',undefined,'mobile-metrics');
        for(const [label,value] of [['CPU %',fmt(r.cpu)],['RSS MB',fmt(r.ram)],['Queued',fmt(r.queued)]]){const metric=add(metrics,'div');add(metric,'small',label);add(metric,'strong',value)}
        const j=recent(r);if(j){const last=add(card,'div',undefined,'mobile-status');add(last,'span','Last: '+j.result,'status '+j.result);add(last,'small',lastResultTiming(j));last.title=j.name+' · '+clock(j.finished)}
        const actions=add(card,'div',undefined,'mobile-actions');
        if(r.manageable&&window.runnerControls)window.runnerControls(actions,r,true,automation);
        const b=add(actions,'button',selectedRunner===r.id?'Hide details':'View details','detail-toggle');
        b.dataset.focusKey='mobile-'+r.id;b.setAttribute('aria-expanded',String(selectedRunner===r.id));b.setAttribute('aria-controls','runner-detail');b.setAttribute('aria-label',(selectedRunner===r.id?'Hide':'View')+' details for '+titleFor(r));
        b.onclick=()=>{selectedRunner=selectedRunner===r.id?null:r.id;redraw();if(selectedRunner)$('runner-detail').scrollIntoView({block:'nearest'})};
    }
}
function renderTable(d){
    const active=document.activeElement,focusKey=active?.dataset?.focusKey;
    const rs=filteredRunners(d),parent=$('runners');$('runner-count').textContent=rs.length+' / '+(d.runners||[]).length;
    parent.replaceChildren();
    const managed=(d.runners||[]).filter(r=>r.local&&r.manageable);
    $('start-all').disabled=!managed.some(r=>r.status==='Stopped')||!!window.runnerControlPending?.();
    $('stop-all').disabled=!managed.some(r=>r.status==='Listening'&&r.github==='Idle')||!!window.runnerControlPending?.();
    $('sleep-all').disabled=!d.automation?.manageable||!d.automation?.policy?.enabled||!!d.automation?.error||
        !managed.some(r=>r.automation&&!r.automation.sleep_requested&&!(r.automation.sleeping&&r.automation.mode==='on_demand'))||
        !!window.runnerControlPending?.();
    for(const r of rs){
        const tr=add(parent,'tr',undefined,r.status==='Active'?'active-row':attention(r)?'problem-row':'');
        const project=add(tr,'td');add(project,'span',titleFor(r),'runner-name');add(project,'span',r.display_name||r.name,'secondary');if(r.automation){const note=r.automation.mode.replaceAll('_',' ')+' · '+(r.automation.sleep_requested?'Sleep requested · ':'')+r.automation.reason;const label=add(project,'span',note,'secondary automation-note');label.title=note}
        add(add(tr,'td'),'span',localState(r),'status '+localState(r));
        const gh=add(tr,'td');add(gh,'span',r.github||'—',r.github?'status '+r.github:'muted');if(r.github_error||r.queue_error)gh.title=[r.github_error,r.queue_error].filter(Boolean).join('\n');
        const job=add(tr,'td',undefined,'job-cell');add(job,'span',r.job?.name||(r.status==='Active'?'Active worker':'—'));if(r.job)add(job,'span',duration(Date.now()/1000-r.job.started),'secondary');showProgress(job,r);
        add(tr,'td',r.cpu==null?'—':fmt(r.cpu),'number');add(tr,'td',fmt(r.ram),'number');add(tr,'td',fmt(r.queued),'number');
        const j=recent(r),last=add(tr,'td',undefined,'last-result');add(last,'span',j?.result||'—',j?.result?'status '+j.result:'muted');if(j){add(last,'span',lastResultTiming(j),'secondary');last.title=j.name+' · '+clock(j.finished)}
        const controls=add(tr,'td');if(r.manageable&&window.runnerControls)window.runnerControls(controls,r,true,d.automation);else add(controls,'span','—','muted');
        const b=add(add(tr,'td'),'button',selectedRunner===r.id?'Hide':'View','detail-toggle');b.dataset.focusKey=r.id;b.setAttribute('aria-expanded',String(selectedRunner===r.id));b.setAttribute('aria-controls','runner-detail');b.setAttribute('aria-label',(selectedRunner===r.id?'Hide':'View')+' details for '+titleFor(r));b.onclick=()=>{selectedRunner=selectedRunner===r.id?null:r.id;redraw();if(selectedRunner)$('runner-detail').scrollIntoView({block:'nearest'})};
    }
    if(!rs.length){const cell=add(add(parent,'tr'),'td','No runners match the current filters.','empty');cell.colSpan=10}
    renderMobile(rs,d.automation);
    renderDetails(d,rs);
    if(focusKey){const target=[...document.querySelectorAll('[data-focus-key]')].find(e=>e.dataset.focusKey===focusKey);if(target&&!target.disabled)target.focus({preventScroll:true})}
}
function redraw(){if(lastData)renderTable(lastData)}
$('start-all').onclick=()=>window.runnerBulkControl?.('start');$('stop-all').onclick=()=>window.runnerBulkControl?.('stop');$('sleep-all').onclick=()=>window.runnerBulkControl?.('sleep');
for(const id of ['runner-search','runner-filter','runner-sort'])$(id).addEventListener(id==='runner-search'?'input':'change',redraw);
let statusRequest=null;
async function refresh(force=false){
    if(paused&&!force)return;
    if(statusRequest){
        if(!force)return;
        await statusRequest;
        return refresh(true);
    }
    statusRequest=(async()=>{
        try{
            const r=await fetch('/api/status',{cache:'no-store'});
            if(!r.ok)throw Error('HTTP '+r.status);
            const data=await r.json();render(data);window.runnerExtras?.(data);
        }catch(e){$('message').textContent='Monitor connection unavailable: '+e.message}
    })();
    try{await statusRequest}finally{statusRequest=null}
}
window.refreshRunnerStatus=async()=>{
    await refresh(true);
    // launchctl may return before the listener exits/starts or the collector
    // publishes its woken snapshot. Verify again even if refresh is paused.
    await new Promise(resolve=>setTimeout(resolve,1000));
    await refresh(true);
};
window.addEventListener('DOMContentLoaded',()=>{refresh();setInterval(()=>refresh(),2000)});
</script><script src="/dashboard.js"></script></body></html>'''


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=CONFIG_DIR / 'config.json')
    parser.add_argument('--root', type=lambda s: Path(s).expanduser(), action='append', default=[])
    parser.add_argument('--remote', action='append', default=[], help='SSH alias (repeatable)')
    parser.set_defaults(projects={})
    parser.add_argument('--state', type=Path, default=STATE_DIR)
    parser.add_argument('--port', type=int, default=8768)
    parser.add_argument('--lan', action=argparse.BooleanOptionalAction, default=False,
                        help='Allow read-only dashboard access from private IPv4 networks')
    parser.add_argument('--summary-port', type=int, default=8769, help='Read-only loopback metrics port; 0 disables')
    parser.add_argument('--interval', type=float, default=3)
    parser.add_argument('--github', action='store_true', default=False)
    parser.add_argument('--manage', action='store_true', default=False)
    parser.add_argument('--notify', action='store_true', default=False)
    parser.add_argument('--no-browser', action='store_true', default=False)
    parser.add_argument('--snapshot', action='store_true', help='Print a single local read-only snapshot and exit')
    # Apply config as defaults; explicit CLI values take precedence.
    import sys
    incoming = sys.argv[1:] if argv is None else argv
    preliminary, _ = parser.parse_known_args(incoming)
    if preliminary.config.expanduser().exists():
        try:
            conf = json.loads(preliminary.config.expanduser().read_text())
            if not isinstance(conf, dict):
                raise ValueError('expected an object')
            for key in ('github', 'manage', 'notify', 'no_browser', 'lan'):
                if key in conf and not isinstance(conf[key], bool):
                    raise ValueError(key + ' must be boolean')
            for key in ('root', 'remote'):
                if key in conf and (not isinstance(conf[key], list) or not all(isinstance(v, str) for v in conf[key])):
                    raise ValueError(key + ' must be a list of strings')
            projects = conf.get('projects', {})
            if not isinstance(projects, dict) or not all(
                    isinstance(p, str) and p and isinstance(v, str) and
                    re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', v)
                    for p, v in projects.items()):
                raise ValueError('projects must map runner paths to owner/repository')
            parser.set_defaults(projects=projects)
            parser.set_defaults(**{key: value for key, value in conf.items()
                                   if key in ('root', 'remote', 'github', 'manage', 'notify', 'no_browser',
                                              'port', 'summary_port', 'interval', 'lan')})
        except (OSError, ValueError) as exc:
            parser.error('Invalid config: ' + str(exc))
    args = parser.parse_args(incoming)
    args.root = list(dict.fromkeys(Path(p).expanduser() for p in [*args.root, *args.projects]))
    args.remote = list(dict.fromkeys(args.remote))
    if (not isinstance(args.interval, (int, float)) or not 1 <= args.interval <= 3600 or
            not isinstance(args.port, int) or not 1 <= args.port <= 65535 or
            not isinstance(args.summary_port, int) or not 0 <= args.summary_port <= 65535 or
            args.port == args.summary_port):
        parser.error('Invalid interval or ports')
    if any(not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.@-]{0,127}', alias) for alias in args.remote):
        parser.error('Remote must be an SSH alias or user@hostname')
    return args


# Restrict network viewing to RFC 1918 IPv4 clients. Do not trust proxy headers.
LAN_NETWORKS = tuple(ipaddress.ip_network(net) for net in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


def private_ipv4(value):
    try:
        address = ipaddress.IPv4Address(value)
        return any(address in network for network in LAN_NETWORKS)
    except (ipaddress.AddressValueError, TypeError):
        return False


def access_mode(peer, destination, host, port, lan=False, hostname=None):
    """Reject unexpected Host headers, including DNS rebinding attempts."""
    if peer == '127.0.0.1' and destination == '127.0.0.1' and host in (
            f'127.0.0.1:{port}', f'localhost:{port}'):
        return 'local'
    if not lan or not private_ipv4(destination) or not (private_ipv4(peer) or peer == '127.0.0.1'):
        return None
    hostname = (hostname or socket.gethostname()).rstrip('.').lower()
    short = hostname.split('.')[0]
    allowed = {f'{destination}:{port}', f'{hostname}:{port}', f'{short}.local:{port}'}
    return 'lan' if isinstance(host, str) and host.lower() in allowed else None


def read_only_snapshot(snapshot):
    # Never mutate the shared snapshot or issue a management capability to LAN clients.
    return {**snapshot, 'access_mode': 'lan',
            'runners': [{**runner, 'manageable': False} for runner in snapshot.get('runners', [])],
            'ci_policy': {**snapshot.get('ci_policy', {}), 'manageable': False},
            'queue_policy': {**snapshot.get('queue_policy', {}), 'manageable': False},
            'automation': {**snapshot.get('automation', {}), 'manageable': False}}


def make_handler(monitor, port, token, metrics_only=False, lan=False):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def mode(self):
            if len(self.headers.get_all('Host', [])) != 1:
                return None
            return access_mode(self.client_address[0], self.connection.getsockname()[0],
                               self.headers.get('Host'), port, lan and not metrics_only)

        def respond(self, data, code=200, content_type='application/json'):
            body = data if isinstance(data, bytes) else json.dumps(data, allow_nan=False).encode()
            self.send_response(code)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Content-Security-Policy', "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            # The dedicated metrics listener exposes only anonymous aggregate counts.
            mode = self.mode()
            if not metrics_only and mode is None:
                self.send_error(403)
                return
            path = urlsplit(self.path)
            if path.path == '/api/summary':
                self.respond(summary(monitor.snapshot))
            elif metrics_only:
                self.send_error(404)
            elif path.path == '/':
                page = HTML.replace('<head>', '<head><meta name="control-token" content="' +
                                    (token if mode == 'local' else '') + '">', 1)
                if mode == 'lan':
                    page = page.replace('<div id="message"', '<p class="warning">Local network view — read only. Open localhost on the Mac to manage runners.</p><div id="message"', 1)
                self.respond(page.encode(), content_type='text/html; charset=utf-8')
            elif path.path == '/dashboard.js':
                self.respond(Path(__file__).with_name('dashboard.js').read_bytes(), content_type='text/javascript; charset=utf-8')
            elif path.path == '/api/control-session':
                # Same-origin JavaScript must explicitly request renewal. Never
                # reveal a token on LAN, metrics, or unexpected origins.
                origin = self.headers.get('Origin')
                if (mode != 'local' or self.headers.get('X-Runner-Session') != 'refresh'
                        or origin not in (None, f'http://127.0.0.1:{port}', f'http://localhost:{port}')):
                    self.respond({'message': 'Management is available only from the localhost dashboard'}, 403)
                else:
                    self.respond({'token': token})
            elif path.path == '/api/status':
                snapshot = monitor.snapshot
                # The marker can change from Terminal or another dashboard between polls.
                if 'queue_policy' in snapshot:
                    snapshot = {**snapshot, 'queue_policy': {**snapshot['queue_policy'], 'paused': pause_path().is_file()}}
                self.respond(read_only_snapshot(snapshot) if mode == 'lan' else snapshot)
            elif path.path == '/api/storage':
                self.respond(monitor.storage.get())
            elif path.path == '/api/history':
                requested = parse_qs(path.query).get('hours', ['24'])
                hours = next((h for h in HISTORY_RANGES if requested == [str(h)]), 24)
                self.respond(monitor.history.report(hours))
            else:
                self.send_error(404)

        def do_POST(self):
            if metrics_only or self.mode() != 'local' or self.path not in ('/api/control', '/api/ci-policy', '/api/storage', '/api/queue', '/api/automation'):
                self.respond({'message': 'Management is available only from the localhost dashboard'}, 403)
                return
            origin = self.headers.get('Origin')
            if origin not in (f'http://127.0.0.1:{port}', f'http://localhost:{port}'):
                self.respond({'message': 'Management request rejected: unexpected origin. Open the localhost dashboard.'}, 403)
                return
            if not secrets.compare_digest(self.headers.get('X-Runner-Control', '').encode(), token.encode()):
                # Distinguish a rejected (not executed) POST from an uncertain
                # network failure so the dashboard can safely retry just once.
                self.respond({'code': 'session_expired',
                              'message': 'Management session expired; renew the localhost session and retry'}, 403)
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 2048:
                    raise ValueError('Invalid body length')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError('Invalid body')
                if self.path == '/api/automation':
                    self.respond(monitor.auto_action(data))
                elif self.path == '/api/queue':
                    self.respond(monitor.queue_action(data))
                elif self.path == '/api/storage':
                    self.respond(monitor.storage_action(data))
                elif self.path == '/api/ci-policy':
                    workers = monitor.set_workers(data.get('workers'))
                    self.respond({'workers': workers, 'message': 'Applies to the next guarded build'})
                else:
                    result = monitor.control(data.get('id'), data.get('action'))
                    self.respond({'message': result})
            except (ValueError, RuntimeError, OSError) as exc:
                self.respond({'message': str(exc)}, 409)

        def log_message(self, *_args):
            pass

    return Handler


def main():
    args = parse_args()
    os.umask(0o077)
    if args.snapshot:
        args.manage = False
        print(json.dumps(local_snapshot(args), allow_nan=False))
        return
    monitor = Monitor(args)
    token = secrets.token_urlsafe(32)
    servers = []
    try:
        server = ThreadingHTTPServer(('0.0.0.0' if args.lan else '127.0.0.1', args.port),
                                     make_handler(monitor, args.port, token, lan=args.lan))
        servers.append(server)
        if args.summary_port:
            metrics = ThreadingHTTPServer(('127.0.0.1', args.summary_port),
                                          make_handler(monitor, args.summary_port, token, True))
            servers.append(metrics)
        threading.Thread(target=monitor.local_loop, daemon=True).start()
        threading.Thread(target=monitor.storage_loop, daemon=True).start()
        for alias in args.remote:
            threading.Thread(target=monitor.remote_loop, args=(alias,), daemon=True).start()
        if monitor.gh:
            threading.Thread(target=monitor.api_loop, daemon=True).start()
        for extra in servers[1:]:
            threading.Thread(target=extra.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{args.port}/'
        print(f'Runner monitor: {url}', flush=True)
        if args.lan:
            print(f'LAN read-only dashboard: http://{socket.gethostname().split(".")[0]}.local:{args.port}/', flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        monitor.stop.set()
        monitor.local_wake.set()
        monitor.api_wake.set()
        for extra in servers[1:]:
            extra.shutdown()
        for listener in servers:
            listener.server_close()


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    main()
