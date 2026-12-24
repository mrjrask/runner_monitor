#!/usr/bin/env python3
"""Install/uninstall the monitor, never the GitHub runners."""
import argparse
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "com.mrjrask.runner-monitor"
FILES = ("runner_monitor.py", "monitor_features.py", "dashboard.js", "install.py", "install.sh", "uninstall.sh", "ci_guard.py", "host_metrics.py", "register_runners.py", "storage_manager.py", "auto_runner.py")
SOURCE = Path(__file__).resolve().parent


def paths(home):
    return (home / ".local/share/runner-monitor", home / ".config/runner-monitor",
            home / ".local/state/runner-monitor", home / "Library/LaunchAgents" / (LABEL + ".plist"))


def invoke(*args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True)


def unload(plist):
    target = "gui/" + str(os.getuid()) + "/" + LABEL
    if invoke("/bin/launchctl", "print", target, check=False).returncode == 0:
        invoke("/bin/launchctl", "bootout", target)
    if plist.is_file() or plist.is_symlink():
        plist.unlink()


def install(args, home):
    if not args.agent_only and platform.system() != "Darwin":
        raise ValueError("Use --agent-only for Linux SSH monitoring")
    app, config, state, plist = paths(home)
    for directory in (app, config, state):
        if directory.is_symlink():
            raise ValueError("Refusing symbolic-link installation directory: " + str(directory))
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Check all source files before stopping a running monitor.
    for name in FILES:
        if not (SOURCE / name).is_file():
            raise ValueError("Missing source file: " + name)
    config_file = config / "config.json"
    if config_file.is_symlink():
        raise ValueError("Refusing symbolic-link config")
    settings = json.loads(config_file.read_text()) if config_file.is_file() else {}
    if not isinstance(settings, dict):
        raise ValueError("Config must be a JSON object")
    if args.github:
        settings["github"] = True
    if args.manage:
        settings["manage"] = True
    if args.notify:
        settings["notify"] = True
    if args.remote:
        settings["remote"] = list(dict.fromkeys(settings.get("remote", []) + args.remote))
    if args.root:
        settings["root"] = list(dict.fromkeys(settings.get("root", []) + args.root))
    if getattr(args, "project", None):
        projects = settings.get("projects", {})
        if not isinstance(projects, dict):
            raise ValueError("projects must be a mapping")
        for entry in args.project:
            path, separator, project = entry.partition("=")
            if not separator or not path or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", project):
                raise ValueError("--project requires RUNNER_PATH=OWNER/REPOSITORY")
            root = Path(path).expanduser().resolve()
            if not (root / ".runner").is_file():
                raise ValueError("No configured runner at " + str(root))
            projects[str(root)] = project
        settings["projects"] = projects
    if getattr(args, "lan", None) is not None:
        settings["lan"] = args.lan
    if args.port is not None:
        settings["port"] = args.port
    if args.summary_port is not None:
        settings["summary_port"] = args.summary_port
    if not args.agent_only:
        unload(plist)
    for name in FILES:
        src, dest = SOURCE / name, app / name
        if src.resolve() != dest.resolve():
            tmp = app / (name + ".new")
            if tmp.exists() or tmp.is_symlink():
                tmp.unlink()
            shutil.copyfile(src, tmp)
            tmp.chmod(0o700 if name.endswith(".sh") else 0o600)
            tmp.replace(dest)
    config_file.write_text(json.dumps(settings, indent=2) + "\n")
    config_file.chmod(0o600)
    if args.agent_only:
        print("SSH snapshot agent installed at " + str(app))
        return
    plist.parent.mkdir(parents=True, exist_ok=True)
    with plist.open("wb") as fp:
        plistlib.dump({
            "Label": LABEL, "ProgramArguments": [sys.executable, str(app / "runner_monitor.py"), "--no-browser"],
            "WorkingDirectory": str(app), "RunAtLoad": True, "KeepAlive": True,
            "ThrottleInterval": 15,
            "EnvironmentVariables": {"HOME": str(home), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
            "StandardOutPath": str(state / "service.log"), "StandardErrorPath": str(state / "service-error.log")
        }, fp)
    plist.chmod(0o600)
    invoke("/bin/launchctl", "bootstrap", "gui/" + str(os.getuid()), str(plist))
    print("Installed login service. Dashboard: http://127.0.0.1:{}/".format(settings.get("port", 8768)))
    print("Configuration: " + str(config_file))


def uninstall(args, home):
    app, config, state, plist = paths(home)
    if platform.system() == "Darwin":
        unload(plist)
    for name in FILES:
        file = app / name
        if app.is_symlink():
            raise ValueError("Refusing symbolic-link app directory")
        if file.is_file() or file.is_symlink():
            file.unlink()
    cache = app / "__pycache__"
    if cache.is_dir() and not cache.is_symlink():
        shutil.rmtree(cache)
    if app.is_dir() and not any(app.iterdir()):
        app.rmdir()
    if args.purge:
        for directory in (config, state):
            if directory.is_symlink():
                raise ValueError("Refusing symbolic-link data directory")
            if directory.is_dir():
                shutil.rmtree(directory)
    print("Monitor removed. GitHub Actions runners were not changed.")
    if not args.purge:
        print("Configuration and history retained. Use --purge to remove them.")


def main():
    if sys.version_info < (3, 10):
        sys.exit("Python 3.10+ is required")
    if os.getuid() == 0:
        sys.exit("Run as your normal user, not sudo.")
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("install")
    add.add_argument("--agent-only", action="store_true")
    add.add_argument("--github", action="store_true")
    add.add_argument("--manage", action="store_true")
    add.add_argument("--notify", action="store_true")
    add.add_argument("--remote", action="append", default=[])
    add.add_argument("--root", action="append", default=[])
    add.add_argument("--project", action="append", default=[], help="Dedicated runner path=owner/repository; repeatable")
    add.add_argument("--lan", action=argparse.BooleanOptionalAction, default=None,
                     help="Enable read-only dashboard access from private IPv4 networks")
    add.add_argument("--port", type=int)
    add.add_argument("--summary-port", type=int)
    remove = sub.add_parser("uninstall")
    remove.add_argument("--purge", action="store_true")
    args = parser.parse_args()
    try:
        (install if args.command == "install" else uninstall)(args, Path.home())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, "Installation operation failed: " + str(exc) + "\n")


if __name__ == "__main__":
    main()
