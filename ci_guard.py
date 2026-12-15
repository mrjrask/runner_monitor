#!/usr/bin/env python3
"""Serialize cooperative CI workloads on one user account and clean only CI caches."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sqlite3
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

GIB = 1024 ** 3
# Explicit allowlist. git clean never removes tracked files.
CACHE_PATHS = (".build", "RiptideKit/.build", "Packages/IronlineKit/.build",
               "build/ios", "build/check-derived-data", "build/ci-derived-data")


def workspace():
    if os.environ.get("GITHUB_ACTIONS") != "true" or not os.environ.get("GITHUB_WORKSPACE"):
        raise ValueError("This command must run in a GitHub Actions checkout")
    root = Path(os.environ["GITHUB_WORKSPACE"]).resolve(strict=True)
    actual = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--show-toplevel"],
                                     text=True).strip()
    if Path(actual).resolve() != root or Path.cwd().resolve() != root:
        raise ValueError("Must run from the checkout root")
    return root


def clean(root, attempts=4):
    """Best-effort scoped cleanup; retry transient Xcode writers.

    A cleanup failure is visible as a warning, not a replacement for the
    build's exit code. The subsequent storage preflight remains mandatory.
    """
    complete = True
    for relative in CACHE_PATHS:
        path = root / relative
        for attempt in range(attempts):
            # Check on every retry; never traverse a symlink or a missing path.
            try:
                if path.resolve() != path or not path.exists():
                    break
                result = subprocess.run(
                    ["git", "-C", str(root), "clean", "-fdX", "--", relative],
                    capture_output=True, text=True, timeout=120)
                if result.returncode == 0:
                    print(f"CI cache cleanup: {relative}: complete", flush=True)
                    break
                reason = f"git clean exit {result.returncode}"
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
                reason = type(exc).__name__
            if attempt + 1 < attempts:
                print(f"CI cache cleanup: {relative}: {reason}; retrying", flush=True)
                time.sleep(2 ** attempt)
            else:
                print(f"::warning::CI cache cleanup deferred for {relative}: {reason}; "
                      "the next guarded build will retry", flush=True)
                complete = False
    return complete


def allocated_cache_bytes(root):
    """Estimate allocated bytes in the same allowlisted directories as clean()."""
    total = 0
    try:
        for relative in CACHE_PATHS:
            path = root / relative
            if path.resolve() != path or not path.exists():
                continue
            result = subprocess.run(["du", "-skx", str(path)], capture_output=True,
                                    text=True, timeout=45)
            if result.returncode:
                return None
            total += int(result.stdout.split()[0]) * 1024
        return total
    except (OSError, ValueError, IndexError, RuntimeError, subprocess.TimeoutExpired):
        return None


def record_cleanup(directory, project, recovered, result):
    """Keep bounded event history and a persistent aggregate outside the checkout."""
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with sqlite3.connect(directory / "cleanup.sqlite3", timeout=5) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS cleanup_events(
                id INTEGER PRIMARY KEY, stamp INTEGER, project TEXT,
                recovered INTEGER, result TEXT);
            CREATE TABLE IF NOT EXISTS cleanup_totals(
                project TEXT PRIMARY KEY, recovered INTEGER NOT NULL);
        """)
        stamp = int(time.time())
        db.execute("INSERT INTO cleanup_events(stamp,project,recovered,result) VALUES(?,?,?,?)",
                   (stamp, project, recovered, result))
        db.execute("""INSERT INTO cleanup_totals(project,recovered) VALUES(?,?)
                      ON CONFLICT(project) DO UPDATE SET recovered=recovered+excluded.recovered""",
                   (project, recovered or 0))
        db.execute("DELETE FROM cleanup_events WHERE stamp < ?", (stamp - 90 * 86400,))


def measured_clean(root, lock_dir):
    project = os.environ.get("GITHUB_REPOSITORY", "")
    checkout = os.environ.get("GITHUB_WORKSPACE", "")
    if (os.environ.get("GITHUB_ACTIONS") != "true" or not checkout
            or Path(checkout).resolve() != root
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", project)):
        return clean(root)
    before = allocated_cache_bytes(root)
    complete = clean(root)
    after = allocated_cache_bytes(root)
    recovered = max(0, before - after) if before is not None and after is not None else None
    if recovered is not None:
        print(f"CI cache cleanup recovered approximately {recovered / GIB:.3f} GiB", flush=True)
    try:
        record_cleanup(lock_dir, project, recovered, "Complete" if complete else "Deferred")
    except (OSError, sqlite3.Error):
        print("::warning::Could not record CI cleanup statistics", flush=True)
    return complete


def require_space(root, minimum):
    # Simulator and temporary data can remain on the internal volume even when
    # the checkout is external. Check all relevant volumes.
    for path in dict.fromkeys((root, Path.home(), Path(os.environ.get("RUNNER_TEMP", str(root))))):
        free = shutil.disk_usage(path).free / GIB
        print(f"CI free space: {path}: {free:.1f} GiB", flush=True)
        if free < minimum:
            raise RuntimeError(f"At least {minimum} GiB free required on {path}")


def worker_count(path=None, cores=None):
    cores = max(1, cores or os.cpu_count() or 1)
    default = min(4, cores)
    try:
        data = json.loads((path or Path.home() / ".config/runner-monitor/ci-policy.json").read_text())
        value = data.get("workers")
        return min(value, cores) if type(value) is int and value >= 1 else default
    except (OSError, ValueError, AttributeError):
        return default


def configured_minimum(path=None):
    try:
        data = json.loads((path or Path.home() / ".config/runner-monitor/ci-policy.json").read_text())
        value = data.get("min_free_gib")
        if type(value) is int and 10 <= value <= 10000:
            return value
    except (OSError, ValueError, AttributeError):
        pass
    return 10


class Progress:
    """Small atomic status file, scoped to the active runner's temporary folder."""
    def __init__(self):
        temp = os.environ.get("RUNNER_TEMP")
        self.path = Path(temp) / "runner-monitor-progress.json" if temp and os.environ.get("GITHUB_ACTIONS") == "true" else None
        self.started = time.time()
        self.last = None
        self.phase = "Preparing"
        self.percent = None
        self.kind = "unknown"
        self.completed = None
        self.total = None
        self.test_cases = set()

    def update(self, phase, percent=None, kind="unknown", completed=None, total=None):
        self.phase, self.percent, self.kind = phase, percent, kind
        self.completed, self.total = completed, total
        if self.path is None:
            return
        state = {"pid": os.getpid(), "started": self.started, "phase": phase,
                 "percent": percent, "kind": kind, "completed": completed, "total": total}
        if state == self.last:
            return
        temp = self.path.with_name(self.path.name + "." + str(os.getpid()) + ".tmp")
        try:
            with temp.open("w", encoding="utf-8") as handle:
                json.dump(state, handle)
            temp.replace(self.path)
            self.last = state
        except OSError:
            pass

    def line(self, raw):
        line = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", raw).strip()
        # Explicit checkpoint counts are phases, not equal-duration estimates.
        marker = re.fullmatch(r"CI_PROGRESS (\d+)/(\d+) ([A-Za-z0-9 /+_.()-]{1,80})", line)
        if marker:
            done, total = map(int, marker.group(1, 2))
            if 0 <= done <= total <= 100 and total > 0:
                self.test_cases.clear()
                self.update(marker[3], round(100 * done / total), "phases", done, total)
            return
        # pytest's standard terminal reporter prints actual suite progress.
        if re.search(r"^[.\w /\\:\[\]\-]+.*\[\s*(\d{1,3})%\]\s*$", line):
            match = re.search(r"\[\s*(\d{1,3})%\]\s*$", line)
            if match and 0 <= int(match[1]) <= 100:
                self.update("pytest tests", int(match[1]), "tests")
                return
        # XCTest reports each completed case, but often no total until the
        # final summary. Show the observed count without inventing a percent.
        case = re.search(r"Test Case '(.+?)' (?:passed|failed|skipped)\b", line)
        if case:
            self.test_cases.add(case[1])
            self.update("XCTest cases", None, "count", len(self.test_cases))
            return
        # XCTest/Swift final suite totals cannot be used as a live denominator.
        # Keep phase information separate from test percentages.

    def close(self):
        if self.path is not None:
            try:
                state = json.loads(self.path.read_text())
                if state.get("pid") == os.getpid():
                    self.path.unlink()
            except (OSError, ValueError, AttributeError):
                pass


def run_locked(root, command, minimum, wait, cleanup=True, lock_dir=None):
    lock_dir = lock_dir or Path.home() / ".local/share/ci-host-locks"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = lock_dir / "ci-build.lock"
    # Never unlink a lock file; the kernel releases the lock when its holders exit.
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+") as lock:
        deadline = time.monotonic() + wait
        progress = Progress()
        progress.update("Waiting for shared build slot")
        print("Waiting for shared CI build slot...", flush=True)
        while True:
            # Pause is cooperative: a build already holding the slot finishes.
            # Do not consume the guard's lock-wait budget while explicitly paused.
            if (lock_dir / "pause-builds").is_file():
                progress.update("Queue paused")
                before = time.monotonic()
                time.sleep(2)
                deadline += time.monotonic() - before
                continue
            progress.update("Waiting for shared build slot")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if (lock_dir / "pause-builds").is_file():
                    fcntl.flock(lock, fcntl.LOCK_UN)
                    continue
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    progress.close()
                    raise RuntimeError("Timed out waiting for shared CI build slot")
                time.sleep(2)
        print("Shared CI build slot acquired", flush=True)
        child = None
        previous = {}
        def interrupted(signum, _frame):
            if child is not None and child.poll() is None:
                try:
                    os.killpg(child.pid, signum)
                except ProcessLookupError:
                    pass
            raise SystemExit(128 + signum)
        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, interrupted)
            progress.update("Preparing build and checking storage")
            if cleanup:
                measured_clean(root, lock_dir)
            require_space(root, max(minimum, configured_minimum()))
            # Child inherits the lock so abrupt termination of this wrapper
            # alone cannot permit a competing build while the child runs.
            workers = worker_count()
            print(f"CI parallelism: {workers} workers (not a hard CPU affinity limit)", flush=True)
            env = {**os.environ, "CI_BUILD_WORKERS": str(workers),
                   "PYTEST_XDIST_AUTO_NUM_WORKERS": str(workers)}
            progress.update("Running checks")
            # Forward output unchanged; parse only recognized progress markers.
            # Use unbuffered Python output where possible.
            env["PYTHONUNBUFFERED"] = "1"
            if progress.path is None:
                child = subprocess.Popen(command, cwd=root, env=env, start_new_session=True, pass_fds=(lock.fileno(),))
            else:
                child = subprocess.Popen(command, cwd=root, env=env, start_new_session=True,
                                         pass_fds=(lock.fileno(),), stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1)
                with child.stdout:
                    for line in child.stdout:
                        print(line, end="", flush=True)
                        progress.line(line)
            return child.wait()
        finally:
            if child is not None and child.poll() is None:
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
            try:
                if cleanup:
                    progress.update("Cleaning build caches")
                    measured_clean(root, lock_dir)
                    try:
                        print(f"CI free space after cleanup: {shutil.disk_usage(root).free / GIB:.1f} GiB",
                              flush=True)
                    except OSError:
                        print("::warning::Could not measure post-cleanup disk space", flush=True)
            finally:
                progress.close()
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
                # Closing the file releases our descriptor; don't explicitly
                # unlock if a surviving child still owns an inherited descriptor.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-free-gib", type=int, default=10)
    parser.add_argument("--wait-seconds", type=int, default=1800)
    parser.add_argument("--no-clean", action="store_true")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command or args.min_free_gib < 1 or args.wait_seconds < 1:
        parser.error("Provide a command and positive storage/wait limits")
    try:
        return run_locked(workspace(), command, args.min_free_gib, args.wait_seconds, not args.no_clean)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
