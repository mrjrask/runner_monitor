#!/usr/bin/env python3
"""Serialize cooperative CI workloads on one user account and clean only CI caches."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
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


def run_locked(root, command, minimum, wait, cleanup=True, lock_dir=None):
    lock_dir = lock_dir or Path.home() / ".local/share/ci-host-locks"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = lock_dir / "ci-build.lock"
    # Never unlink a lock file; the kernel releases the lock when its holders exit.
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+") as lock:
        deadline = time.monotonic() + wait
        print("Waiting for shared CI build slot...", flush=True)
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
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
            if cleanup:
                clean(root)
            require_space(root, max(minimum, configured_minimum()))
            # Child inherits the lock so abrupt termination of this wrapper
            # alone cannot permit a competing build while the child runs.
            workers = worker_count()
            print(f"CI parallelism: {workers} workers (not a hard CPU affinity limit)", flush=True)
            env = {**os.environ, "CI_BUILD_WORKERS": str(workers),
                   "PYTEST_XDIST_AUTO_NUM_WORKERS": str(workers)}
            child = subprocess.Popen(command, cwd=root, env=env, start_new_session=True, pass_fds=(lock.fileno(),))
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
                    clean(root)
                    try:
                        print(f"CI free space after cleanup: {shutil.disk_usage(root).free / GIB:.1f} GiB",
                              flush=True)
                    except OSError:
                        print("::warning::Could not measure post-cleanup disk space", flush=True)
            finally:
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
