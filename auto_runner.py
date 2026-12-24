"""Conservative lifecycle policy for existing repository-scoped macOS runners."""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import time
from pathlib import Path

MODES = ('manual', 'on_demand', 'always_on', 'disabled')
DEFAULTS = {'enabled': False, 'poll_seconds': 60, 'idle_minutes': 5,
            'max_running': 2, 'headroom_gib': 8, 'memory_pressure': True}
HEARTBEAT_SECONDS = 7 * 86400
HOLD_SECONDS = 3600
MAX_AGE = 180


def validated(updates):
    if not isinstance(updates, dict) or set(updates) != set(DEFAULTS):
        raise ValueError('Provide all automatic runner settings')
    for key in ('enabled', 'memory_pressure'):
        if type(updates[key]) is not bool:
            raise ValueError('Invalid setting: ' + key)
    for key, low, high in (('poll_seconds', 30, 300), ('idle_minutes', 1, 60),
                           ('max_running', 1, 100), ('headroom_gib', 0, 128)):
        if type(updates[key]) is not int or not low <= updates[key] <= high:
            raise ValueError(f'{key} must be between {low} and {high}')
    return dict(updates)


def eligible(r):
    return bool(r.get('local') and r.get('manageable') and r.get('repository_scoped'))


def matching_demand(get, r):
    """Return oldest eligible queued job timestamp, None for no demand.

    Unknown or truncated data raises rather than being mistaken for empty.
    """
    if r.get('queue_error') or r.get('queued') is None or r.get('active_count') is None:
        raise ValueError('Workflow queue unavailable')
    runs = {j['id']: j for j in [*r.get('queue_runs', []), *r.get('active_runs', [])]}
    if len(r.get('queue_runs', [])) < r['queued'] or len(r.get('active_runs', [])) < r['active_count']:
        raise ValueError('Workflow list incomplete')
    if len(runs) > 20:
        raise ValueError('Too many workflows for automatic job scan; use manual Start')
    labels = r.get('runner_labels')
    if not isinstance(labels, list) or not labels:
        raise ValueError('Registered runner labels unavailable')
    available = {s.casefold() for s in labels if isinstance(s, str)}
    oldest = None
    for run_id, run in runs.items():
        page, error = get(f"repos/{r['project']}/actions/runs/{run_id}/jobs?per_page=100")
        if error or not isinstance(page, dict) or not isinstance(page.get('jobs'), list):
            raise ValueError('Workflow jobs unavailable')
        jobs = page['jobs']
        if type(page.get('total_count')) is not int or page['total_count'] > len(jobs):
            raise ValueError('Workflow job list incomplete')
        for job in jobs:
            if not isinstance(job, dict) or job.get('status') != 'queued':
                continue
            required = job.get('labels')
            if not isinstance(required, list) or not required or not all(isinstance(x, str) for x in required):
                continue
            required = {x.casefold() for x in required}
            if not required <= available:
                continue
            try:
                stamp = dt.datetime.fromisoformat(str(job.get('created_at') or run.get('created_at')).replace('Z', '+00:00')).timestamp()
            except (TypeError, ValueError, OverflowError):
                stamp = 0
            oldest = stamp if oldest is None else min(oldest, stamp)
    return oldest


def resource_block(metrics, policy, now, paused=False):
    if paused:
        return 'Guarded builds paused'
    if now - metrics.get('updated', 0) > 60:
        return 'Host telemetry stale'
    if metrics.get('thermal_state') in ('Serious', 'Critical'):
        return 'Thermal pressure'
    if policy['memory_pressure']:
        pressure = metrics.get('memory_pressure_level')
        indicator = metrics.get('memory_free_percent')
        if pressure in (2, 4) or (indicator is not None and indicator < 20):
            return 'Memory pressure'
        if pressure not in (1, 2, 4) and indicator is None:
            return 'Memory pressure unavailable'
    total, used = metrics.get('memory_total_gib'), metrics.get('memory_used_gib')
    if policy['headroom_gib'] and (total is None or used is None):
        return 'Memory estimate unavailable'
    if policy['headroom_gib'] and total - used < policy['headroom_gib']:
        return 'Preferred memory headroom not met'
    return None


class AutoRunners:
    """Persistent settings and bounded action history; called under control_lock."""
    def __init__(self, path):
        self.path = Path(path)
        self.policy = dict(DEFAULTS)
        self.modes = {}
        self.last_online = {}
        self.holds = {}
        self.sleep_requested = set()
        self.events = []
        self.idle_since = {}
        self.last_rss = {}
        self.reasons = {}
        self.last_action = {}
        self.error = ''
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text())
                self.policy = validated(raw['policy'])
                self.modes = {k: v for k, v in raw['modes'].items() if v in MODES}
                self.last_online = {k: v for k, v in raw.get('last_online', {}).items() if type(v) in (int, float)}
                self.holds = {k: v for k, v in raw.get('holds', {}).items() if type(v) in (int, float)}
                self.sleep_requested = {k for k in raw.get('sleep_requested', []) if isinstance(k, str) and self.modes.get(k) == 'on_demand'}
                self.events = raw.get('events', [])[-100:]
                self.last_rss = raw.get('last_rss', {})
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                self.policy = dict(DEFAULTS)
                self.error = 'Invalid automatic runner state; automation disabled until settings are saved'

    def save(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.auto-runners-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump({'policy': self.policy, 'modes': self.modes, 'last_online': self.last_online,
                           'holds': self.holds, 'sleep_requested': sorted(self.sleep_requested),
                           'events': self.events[-100:], 'last_rss': self.last_rss}, f, allow_nan=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def configure(self, data, runners):
        if data.get('action') == 'settings':
            self.policy = validated(data.get('settings'))
            self.error = ''
            self.idle_since.clear()
        elif data.get('action') in ('mode', 'sleep'):
            sleep = data['action'] == 'sleep'
            if sleep and (not self.policy['enabled'] or self.error):
                raise ValueError('Enable automatic management before requesting Sleep')
            mode, key = ('on_demand' if sleep else data.get('mode')), data.get('id')
            if mode not in MODES:
                raise ValueError('Invalid runner mode')
            keys = [r['id'] for r in runners if eligible(r) and (key == 'all' or key == r['id'])]
            if not keys:
                raise ValueError('No eligible repository runner')
            for key in keys:
                self.modes[key] = mode
                self.holds.pop(key, None)
                self.idle_since.pop(key, None)
                if sleep:
                    self.sleep_requested.add(key)
                    self.reasons[key] = 'Sleep requested; waiting for safe idle state'
                else:
                    self.sleep_requested.discard(key)
        else:
            raise ValueError('Unknown automatic runner operation')
        try:
            self.save()
        except OSError:
            self.policy['enabled'] = False
            self.error = 'Could not persist automatic runner settings; automation disabled'
            raise
        if data.get('action') == 'sleep':
            return {'message': f'Sleep requested for {len(keys)} runner(s); active and queued jobs continue. Automatic wake-up remains enabled.'}
        return {'message': 'Automatic runner settings saved'}

    def manual_action(self, key, action, now=None):
        if key not in self.modes:
            return
        now = time.time() if now is None else now
        if action == 'stop':
            self.modes[key] = 'disabled'
            self.holds.pop(key, None)
        elif action in ('start', 'restart'):
            if self.modes[key] == 'disabled':
                self.modes[key] = 'manual'
            if self.modes[key] == 'on_demand':
                self.holds[key] = now + HOLD_SECONDS
        self.idle_since.pop(key, None)
        self.sleep_requested.discard(key)
        self.save()

    def public(self, runners, manageable, now=None):
        now = time.time() if now is None else now
        rows = {}
        for r in runners:
            if eligible(r):
                key = r['id']
                mode = self.modes.get(key, 'manual')
                # launchctl can stop the service before GitHub's poll reports Offline.
                # Only a successful scheduler stop (not a failed request or unrelated
                # manual shutdown) can bridge that lag, and a live worker always wins.
                last_success = next((event for event in reversed(self.events)
                                     if event.get('result') == 'Requested' and
                                     (event.get('runner') == key or
                                      ('runner' not in event and event.get('project') == r.get('project')))), None)
                intentional_stop = bool(last_success and last_success.get('action') == 'stop')
                sleeping = (self.policy['enabled'] and not self.error and mode in ('on_demand', 'disabled')
                            and r.get('status') == 'Stopped' and not r.get('github_error')
                            and (r.get('github') == 'Offline' or
                                 (intentional_stop and r.get('github') == 'Idle' and r.get('runner_verified'))))
                rows[key] = {'mode': mode, 'reason': self.reasons.get(key, ''),
                             'hold_until': self.holds.get(key), 'idle_since': self.idle_since.get(key),
                             'sleep_requested': key in self.sleep_requested,
                             'sleeping': sleeping,
                             'last_idle_rss': self.last_rss.get(key)}
        return {'policy': dict(self.policy), 'runners': rows, 'manageable': manageable,
                'error': self.error, 'events': list(reversed(self.events[-30:]))}

    def tick(self, runners, metrics, get, perform, paused=False, now=None):
        now = time.time() if now is None else now
        if not self.policy['enabled'] or self.error:
            return
        candidates = []
        running = sum(r.get('status') != 'Stopped' for r in runners if r.get('local'))
        dirty = False
        for r in runners:
            if not eligible(r):
                continue
            key = r['id']
            mode = self.modes.get(key, 'manual')
            if mode == 'manual':
                continue
            status, github = r.get('status'), r.get('github')
            self.reasons[key] = ''
            if now - r.get('github_updated', 0) > MAX_AGE or not r.get('runner_verified'):
                self.reasons[key] = 'Registration or GitHub status unavailable'
                self.idle_since.pop(key, None)
                continue
            if github in ('Idle', 'Active'):
                if now - self.last_online.get(key, 0) >= 3600:
                    self.last_online[key] = now
                    dirty = True
            if status == 'Listening' and github == 'Idle' and isinstance(r.get('ram'), (int, float)):
                if self.last_rss.get(key) != r['ram']:
                    self.last_rss[key] = r['ram']
                    dirty = True
            if status == 'Active' or github == 'Active':
                self.idle_since.pop(key, None)
                self.reasons[key] = 'Job active'
                continue
            if r.get('queue_error') or r.get('queued') is None or r.get('active_count') is None:
                self.reasons[key] = 'Workflow queue unavailable'
                self.idle_since.pop(key, None)
                continue
            if status == 'Listening' and github == 'Idle':
                if mode == 'always_on' or self.holds.get(key, 0) > now:
                    self.idle_since.pop(key, None)
                    self.reasons[key] = 'Always on' if mode == 'always_on' else 'Manual start hold'
                elif r['queued'] or r['active_count']:
                    self.idle_since.pop(key, None)
                    self.reasons[key] = 'Workflow still pending or active'
                else:
                    since = self.idle_since.setdefault(key, now)
                    self.reasons[key] = 'Idle cooldown'
                    requested = key in self.sleep_requested
                    if requested or now - since >= self.policy['idle_minutes'] * 60:
                        self._action(r, 'stop', 'Manual sleep requested' if requested else 'Idle cooldown complete', perform, now)
                        dirty = True
                        # Count slot as occupied until next observed snapshot.
                continue
            self.idle_since.pop(key, None)
            if status != 'Stopped' or github != 'Offline':
                self.reasons[key] = 'Waiting for confirmed runner state'
                continue
            if key in self.sleep_requested:
                self.sleep_requested.discard(key)
                dirty = True
            if mode == 'disabled':
                self.reasons[key] = 'Disabled by user'
                continue
            try:
                demand = matching_demand(get, r)
            except ValueError as exc:
                self.reasons[key] = str(exc)
                continue
            heartbeat = now - self.last_online.get(key, 0) >= HEARTBEAT_SECONDS
            if demand is not None:
                candidates.append((0, demand, key, r, 'Matching queued job'))
            elif mode == 'always_on':
                candidates.append((1, 0, key, r, 'Always on'))
            elif heartbeat:
                candidates.append((2, self.last_online.get(key, 0), key, r, 'Registration heartbeat'))
            else:
                self.reasons[key] = 'Sleeping; no matching queued job'
        block = resource_block(metrics, self.policy, now, paused)
        # Start at most one per complete poll; let telemetry settle before another.
        started = False
        for _, _, key, r, reason in sorted(candidates):
            if block or running >= self.policy['max_running'] or started:
                self.reasons[key] = block or 'Runner capacity limit'
                continue
            if self._action(r, 'start', reason, perform, now):
                started = True
                running += 1
            dirty = True
        if dirty:
            self.save()

    def _action(self, r, action, reason, perform, now):
        key = r['id']
        if now - self.last_action.get(key, 0) < 120:
            self.reasons[key] = 'Waiting for service verification / retry'
            return False
        self.last_action[key] = now
        try:
            perform(r, action)
            result = 'Requested'
            self.idle_since.pop(key, None)
        except (ValueError, RuntimeError, OSError) as exc:
            result = 'Skipped/failed: ' + str(exc)
        self.reasons[key] = action.title() + ': ' + result
        self.events.append({'stamp': now, 'runner': key, 'project': r.get('project'), 'action': action,
                            'reason': reason, 'result': result})
        self.events = self.events[-100:]
        return result == 'Requested'
