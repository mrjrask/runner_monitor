"""Conservative local runner storage inventory and idle maintenance."""
from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from ci_guard import CACHE_PATHS, GIB, clean

DEFAULTS = {"auto_cleanup": True, "idle_minutes": 10, "low_free_gib": 25,
            "min_free_gib": 10, "log_retention_days": 14}
POLICY_LOCK = threading.Lock()
LOCK_PATH = Path.home() / ".local/share/ci-host-locks/ci-build.lock"


def read_policy(path):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def settings(path):
    raw = read_policy(path)
    values = dict(DEFAULTS)
    for key, value in DEFAULTS.items():
        candidate = raw.get(key, value)
        if type(candidate) is type(value):
            values[key] = candidate
    try:
        validate(values)
    except ValueError:
        return dict(DEFAULTS)
    return values


def validate(values):
    if type(values["auto_cleanup"]) is not bool:
        raise ValueError("auto_cleanup must be boolean")
    for key, low, high in (("idle_minutes", 5, 1440), ("low_free_gib", 10, 10000),
                           ("min_free_gib", 10, 10000), ("log_retention_days", 1, 365)):
        if type(values[key]) is not int or not low <= values[key] <= high:
            raise ValueError(f"{key} must be an integer from {low} to {high}")
    if values["low_free_gib"] < values["min_free_gib"]:
        raise ValueError("Warning threshold must be at least the build minimum")


def save_policy(path, updates):
    with POLICY_LOCK:
        data = read_policy(path)
        data.update(updates)
        validate({**DEFAULTS, **{k: data[k] for k in DEFAULTS if k in data}})
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(prefix=".ci-policy-", dir=path.parent)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(data, handle)
                handle.write("\n")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return data


def safe_path(root, relative):
    path = root / relative
    try:
        return path if path.resolve() == path and path.is_relative_to(root) else None
    except (OSError, RuntimeError):
        return None


def git_value(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                            text=True, timeout=8)
    return result.stdout.strip() if result.returncode == 0 else ""


def verified_checkout(runner):
    """Only a dedicated registered runner's expected, Git-verified checkout."""
    if not runner.get("local") or not runner.get("repository_scoped"):
        return None
    project = runner.get("project", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", project):
        return None
    name = project.split("/")[1]
    if name in (".", ".."):
        return None
    try:
        root = Path(runner["path"]).resolve(strict=True)
        marker = safe_path(root, ".runner")
        if marker is None or not marker.is_file():
            return None
        config = {k.casefold(): v for k, v in json.loads(marker.read_text(encoding="utf-8-sig")).items()}
        if str(config.get("githuburl", "")).rstrip("/").casefold() != ("https://github.com/" + project).casefold():
            return None
        work = config.get("workfolder", "_work")
        if not isinstance(work, str) or Path(work).is_absolute() or ".." in Path(work).parts:
            return None
        checkout = safe_path(root, Path(work) / name / name)
        if checkout is None or not checkout.is_dir() or not (checkout / ".git").is_dir():
            return None
        if Path(git_value(checkout, "rev-parse", "--show-toplevel")).resolve() != checkout:
            return None
        origin = git_value(checkout, "config", "--get", "remote.origin.url")
        # GitHub Actions normally checks out with HTTPS. Accept standard SSH too.
        origin = re.sub(r"^git@github\.com:", "https://github.com/", origin)
        url = urlsplit(origin)
        if url.hostname != "github.com" or url.path.strip("/").removesuffix(".git").casefold() != project.casefold():
            return None
        # Refuse old/foreign workspaces that do not participate in the shared guard.
        guard = safe_path(checkout, ".github/scripts/ci_guard.py")
        if guard is None or not guard.is_file() or not git_value(checkout, "ls-files", "--", ".github/scripts/ci_guard.py"):
            return None
        return checkout
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return None


def disk_bytes(path):
    if path is None:
        return None
    if not path.exists():
        return 0
    try:
        result = subprocess.run(["du", "-skx", str(path)], capture_output=True,
                                text=True, timeout=45)
        if result.returncode:
            return None
        return int(result.stdout.split()[0]) * 1024
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return None


def cache_bytes(checkout):
    if checkout is None:
        return None
    values = [disk_bytes(safe_path(checkout, relative)) for relative in CACHE_PATHS]
    return sum(values) if all(v is not None for v in values) else None


def diagnostic_logs(root, retention, now=None):
    """Old runner-owned diagnostic logs only; preserve newest of each kind."""
    directory = safe_path(root, "_diag")
    if directory is None or not directory.is_dir():
        return []
    now = time.time() if now is None else now
    groups = {"Runner": [], "Worker": []}
    for path in directory.iterdir():
        match = re.fullmatch(r"(Runner|Worker)_[A-Za-z0-9_.-]+\.log", path.name)
        if not match:
            continue
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                groups[match[1]].append((info.st_mtime, path, info.st_blocks * 512))
        except OSError:
            continue
    return [(p, size) for rows in groups.values()
            for stamp, p, size in sorted(rows, reverse=True)[1:]
            if stamp < now - retention * 86400]


def guard_statistics(path=None):
    path = path or LOCK_PATH.parent / "cleanup.sqlite3"
    if not path.is_file():
        return 0, []
    try:
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2) as db:
            total = db.execute("SELECT COALESCE(SUM(recovered),0) FROM cleanup_totals").fetchone()[0]
            events = [{"stamp": s, "project": p, "recovered_bytes": b, "result": r, "source": "CI"}
                      for s, p, b, r in db.execute(
                          "SELECT stamp,project,recovered,result FROM cleanup_events ORDER BY id DESC LIMIT 30")]
        return total, events
    except (OSError, sqlite3.Error):
        return 0, []



class Storage:
    def __init__(self, database, policy, idle_check, control_lock=None):
        self.database = database
        self.policy = policy
        self.idle_check = idle_check
        self.control_lock = control_lock or threading.Lock()
        self.lock = threading.Lock()
        self.snapshot = {"runners": [], "history": [], "recovered_bytes": 0,
                         "message": "Collecting storage inventory", "updated": None}
        self.pending = False
        self.idle_since = {}
        self.last_auto = 0
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS storage_samples(
                    stamp INTEGER PRIMARY KEY, free_bytes INTEGER, cache_bytes INTEGER);
                CREATE TABLE IF NOT EXISTS cleanup_events(
                    id INTEGER PRIMARY KEY, stamp INTEGER, project TEXT,
                    recovered INTEGER, result TEXT);
            """)

    def connect(self):
        return sqlite3.connect(self.database, timeout=10)

    def request(self):
        with self.lock:
            if self.pending:
                raise ValueError("Cleanup already requested")
            self.pending = True
            self.snapshot = {**self.snapshot, "message": "Idle-runner cleanup requested"}

    def get(self):
        with self.lock:
            return {**self.snapshot, "policy": settings(self.policy)}

    def record(self, project, recovered, result):
        with self.connect() as db:
            db.execute("INSERT INTO cleanup_events(stamp,project,recovered,result) VALUES(?,?,?,?)",
                       (int(time.time()), project, recovered, result))

    def cleanup_idle(self, runners, policy, manual):
        # Cooperate with all guarded CI builds. Never stop or restart a runner.
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "r+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "Cleanup deferred: a guarded build holds the shared slot"
            count = 0
            for runner in runners:
                rid = runner["id"]
                if not runner.get("manageable") or (not manual and time.time() - self.idle_since.get(rid, time.time()) < policy["idle_minutes"] * 60):
                    continue
                checkout = verified_checkout(runner)
                if checkout is None or not self.idle_check(runner):
                    continue
                root = Path(runner["path"]).resolve()
                before = cache_bytes(checkout)
                # Recheck after potentially slow sizing; fail closed if busy.
                if not self.idle_check(runner):
                    continue
                complete = clean(checkout)
                after = cache_bytes(checkout)
                recovered = max(0, before - after) if before is not None and after is not None else 0
                removed = 0
                if self.idle_check(runner):
                    for path, size in diagnostic_logs(root, policy["log_retention_days"]):
                        if not self.idle_check(runner):
                            break
                        try:
                            if path.resolve() == path and stat.S_ISREG(path.lstat().st_mode):
                                path.unlink()
                                removed += size
                        except OSError:
                            complete = False
                self.record(runner["project"], recovered + removed,
                            "Complete" if complete else "Deferred")
                count += 1
            return f"Idle cleanup checked {count} eligible runner(s); online/active/unverified runners skipped; online builds clean in CI"

    def tick(self, runners, manageable):
        import shutil
        policy = settings(self.policy)
        now = time.time()
        for runner in runners:
            rid = runner["id"]
            if runner.get("status") == "Stopped" and runner.get("manageable"):
                self.idle_since.setdefault(rid, now)
            else:
                self.idle_since.pop(rid, None)
        with self.lock:
            manual = self.pending
            self.pending = False
        message = self.snapshot.get("message", "")
        if manageable and (manual or policy["auto_cleanup"] and now - self.last_auto >= 1800 and any(now - stamp >= policy["idle_minutes"] * 60 for stamp in self.idle_since.values())):
            if self.control_lock.acquire(blocking=False):
                try:
                    message = self.cleanup_idle(runners, policy, manual)
                    self.last_auto = now
                finally:
                    self.control_lock.release()
            else:
                message = 'Cleanup deferred: service control in progress'
        rows = []
        for runner in runners:
            if not runner.get("local"):
                continue
            root = Path(runner["path"]).resolve()
            checkout = verified_checkout(runner)
            rows.append({"id": runner["id"], "project": runner.get("project"),
                         "total_bytes": disk_bytes(root),
                         "workspace_bytes": disk_bytes(checkout),
                         "cache_bytes": cache_bytes(checkout),
                         "log_bytes": disk_bytes(safe_path(root, "_diag")),
                         "eligible": checkout is not None})
        free = shutil.disk_usage(Path.home()).free
        values = [row["cache_bytes"] for row in rows]
        caches = sum(values) if all(v is not None for v in values) else None
        stamp = int(now // 300 * 300)
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO storage_samples VALUES(?,?,?)", (stamp, free, caches))
            db.execute("DELETE FROM storage_samples WHERE stamp < ?", (now - 8 * 86400,))
            history = [{"stamp": s, "free_bytes": f, "cache_bytes": c} for s, f, c in db.execute(
                "SELECT stamp,free_bytes,cache_bytes FROM storage_samples ORDER BY stamp")]
            recovered = db.execute("SELECT COALESCE(SUM(recovered),0) FROM cleanup_events").fetchone()[0]
            events = [{"stamp": s, "project": p, "recovered_bytes": b, "result": r}
                      for s, p, b, r in db.execute(
                          "SELECT stamp,project,recovered,result FROM cleanup_events ORDER BY id DESC LIMIT 30")]
        ci_recovered, ci_events = guard_statistics()
        events = sorted([{**e, "source": "Idle maintenance"} for e in events] + ci_events,
                        key=lambda e: e["stamp"], reverse=True)[:30]
        with self.lock:
            self.snapshot = {"runners": rows, "history": history, "recovered_bytes": recovered + ci_recovered,
                             "ci_recovered_bytes": ci_recovered, "idle_recovered_bytes": recovered,
                             "events": events, "message": message, "updated": time.time(),
                             "free_bytes": free, "low_storage": free < policy["low_free_gib"] * GIB}
