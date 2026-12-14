#!/usr/bin/env python3
"""Register dedicated private-repository runners on an Apple Silicon Mac."""
import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

GIB = 1024**3
NAME = r"[A-Za-z0-9_.-]+"

def cmd(*args, capture=False, cwd=None):
    p = subprocess.run(args, cwd=cwd, check=True, text=True,
                       stdout=subprocess.PIPE if capture else None)
    return p.stdout.strip() if capture else None

def repository_name(value, owner):
    repo = value if "/" in value else owner + "/" + value
    if not re.fullmatch(NAME + "/" + NAME, repo) or any(p in (".", "..") for p in repo.split("/")):
        raise ValueError("Invalid repository name")
    return repo

def validate_volume(base):
    if base.parts[:2] == ("/", "Volumes") and (
            len(base.parts) < 3 or not Path(*base.parts[:3]).is_mount()):
        raise ValueError("External volume is not mounted")

def require_space(base, minimum):
    for volume in (Path.home(), base):
        if shutil.disk_usage(volume).free < minimum * GIB:
            raise ValueError(f"Insufficient storage at {volume}; need {minimum} GiB")

def install_one(repo, base, package, prefix):
    name = repo.split("/")[1]
    directory = base / name
    if directory.is_symlink():
        raise ValueError(f"Refusing symbolic-link runner directory: {directory}")
    if (directory / ".runner").is_file():
        settings = json.loads((directory / ".runner").read_text(encoding="utf-8-sig"))
        fields = {k.casefold(): v for k, v in settings.items()}
        registered = str(fields.get("githuburl", "")).rstrip("/")
        if registered.casefold() != ("https://github.com/" + repo).casefold():
            raise ValueError(f"Existing runner at {directory} does not identify {repo}; inspect manually")
        print(f"Already registered: {repo}; leaving its service untouched.", flush=True)
        return directory
    if directory.exists() and any(directory.iterdir()):
        raise ValueError(f"Nonempty unregistered directory: {directory}; inspect before retrying")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cmd("/usr/bin/tar", "-xzf", str(package), "-C", str(directory))
    token = cmd("gh", "api", "--method", "POST",
                f"repos/{repo}/actions/runners/registration-token", "--jq", ".token", capture=True)
    if not token or token == "null":
        raise RuntimeError("GitHub did not return a registration token")
    try:
        cmd("./config.sh", "--url", "https://github.com/" + repo, "--token", token,
            "--name", prefix + "-" + name, "--labels", name, "--work", "_work",
            "--unattended", cwd=directory)
    except subprocess.CalledProcessError:
        raise RuntimeError("Runner registration failed; inspect the directory before retrying") from None
    finally:
        del token
    cmd("./svc.sh", "install", cwd=directory)
    cmd("./svc.sh", "start", cwd=directory)
    cmd("./svc.sh", "status", cwd=directory)
    return directory

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repositories", nargs="+")
    parser.add_argument("--owner", default="mrjrask")
    parser.add_argument("--base", type=Path, default=Path.home() / "github-runners")
    parser.add_argument("--prefix", default=platform.node().split(".")[0])
    parser.add_argument("--min-free-gib", type=int, default=25)
    parser.add_argument("--configure-monitor", action="store_true")
    args = parser.parse_args(argv)
    try:
        if platform.system() != "Darwin" or platform.machine() != "arm64" or os.getuid() == 0:
            raise ValueError("Run as a normal user on an Apple Silicon Mac")
        if args.min_free_gib < 10 or not re.fullmatch(NAME, args.prefix):
            raise ValueError("Minimum free space must be at least 10 GiB; invalid runner prefix")
        repos = list(dict.fromkeys(repository_name(r, args.owner) for r in args.repositories))
        if len({r.split("/")[1].casefold() for r in repos}) != len(repos):
            raise ValueError("Repository names must be unique in the installation directory")
        base = args.base.expanduser().absolute()
        validate_volume(base)
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        base = base.resolve()
        validate_volume(base)
        cmd("gh", "auth", "status", "--hostname", "github.com")
        for repo in repos:
            metadata = json.loads(cmd("gh", "api", f"repos/{repo}", capture=True))
            if not metadata.get("private") or not metadata.get("permissions", {}).get("admin"):
                raise ValueError(f"{repo} must be private and accessible with admin permissions")
        require_space(base, args.min_free_gib)
        mappings = []
        with tempfile.TemporaryDirectory(prefix="runner-download-", dir=base) as temp:
            cmd("gh", "release", "download", "--repo", "actions/runner",
                "--pattern", "actions-runner-osx-arm64-*.tar.gz", "--dir", temp)
            packages = list(Path(temp).glob("actions-runner-osx-arm64-*.tar.gz"))
            if len(packages) != 1:
                raise RuntimeError("Expected one official Apple Silicon runner archive")
            for repo in repos:
                require_space(base, args.min_free_gib)
                directory = install_one(repo, base, packages[0], args.prefix)
                mappings.extend(["--project", f"{directory}={repo}"])
        if args.configure_monitor:
            cmd(sys.executable, str(Path(__file__).with_name("install.py")), "install", "--github", *mappings)
        print("Runner setup complete. Check GitHub and the dashboard for online status.")
        return 0
    except subprocess.CalledProcessError:
        print("A setup command failed; inspect preceding output. Existing registrations were not removed.", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1

if __name__ == "__main__":
    sys.exit(main())
