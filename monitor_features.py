"""Persistent history, SSH transport and guarded service operations."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit

DAY = 86400


def runner_id(host, path):
    return hashlib.sha256((host + "\0" + path).encode()).hexdigest()[:24]


def run(argv, timeout=12):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def remote_snapshot(alias):
    # Only a configured SSH alias or user@hostname is accepted, never a shell command.
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]{0,127}", alias):
        raise ValueError("Invalid SSH target")
    code, output = run(["/usr/bin/ssh", "-o", "BatchMode=yes",
                        "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5",
                        "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=1",
                        alias, "python3 ~/.local/share/runner-monitor/runner_monitor.py --snapshot"], 20)
    if code:
        raise RuntimeError("SSH snapshot failed")
    data = json.loads(output)
    if not isinstance(data, dict) or not isinstance(data.get("runners"), list):
        raise ValueError("Invalid remote snapshot")
    return data


def repository_project(scope):
    """Return a project only for an actual repository URL."""
    try:
        url = urlsplit(str(scope))
        parts = url.path.strip("/").split("/")
        if (url.scheme in ("https", "http") and url.hostname == "github.com"
                and len(parts) == 2 and all(re.fullmatch(r"[A-Za-z0-9_.-]+", p) for p in parts)):
            return "/".join(parts)
    except ValueError:
        pass
    return "Unknown project"


class History:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS samples(
                    runner TEXT, stamp INTEGER, cpu REAL, ram REAL, active INTEGER,
                    PRIMARY KEY(runner, stamp));
                CREATE TABLE IF NOT EXISTS jobs(
                    runner TEXT, scope TEXT, name TEXT, finished REAL, result TEXT, duration REAL,
                    PRIMARY KEY(runner, name, finished, result));
                CREATE TABLE IF NOT EXISTS states(
                    runner TEXT PRIMARY KEY, state TEXT);
                CREATE TABLE IF NOT EXISTS alerts(
                    id INTEGER PRIMARY KEY, stamp REAL, runner TEXT, message TEXT);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            if "project" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN project TEXT NOT NULL DEFAULT 'Unknown project'")
                # Existing repo URLs are safe to migrate without inferring a
                # repository from a shared organization runner or its name.
                for (scope,) in db.execute("SELECT DISTINCT scope FROM jobs").fetchall():
                    project = repository_project(scope)
                    if project != "Unknown project":
                        db.execute("UPDATE jobs SET project=? WHERE scope=?", (project, scope))

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def record(self, runners, now=None):
        now = time.time() if now is None else now
        bucket = int(now // 30) * 30
        notices = []
        with self.connect() as db:
            for r in runners:
                key = r["id"]
                state = r["status"]
                if r.get("github") == "Offline":
                    state = "Offline"
                if state != "Unknown" and r.get("cpu") is not None:
                    db.execute("INSERT OR IGNORE INTO samples VALUES (?,?,?,?,?)",
                               (key, bucket, r["cpu"], r["ram"], int(r["status"] == "Active")))
                # An explicitly mapped dedicated runner may have earlier rows
                # that were captured before project detection was implemented.
                if r.get("explicit_project") and r.get("repository_scoped"):
                    db.execute("""
                        UPDATE jobs SET project=?, scope=?
                        WHERE runner=? AND project IN ('Unknown project','')
                          AND scope IN ('Unknown','')
                        """, (r["project"], r["scope"], key))
                for j in r.get("history", []):
                    project = j.get("project") or repository_project(r["scope"])
                    db.execute("""
                        INSERT INTO jobs(runner,scope,name,finished,result,duration,project)
                        VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(runner,name,finished,result) DO UPDATE SET
                            scope=CASE WHEN jobs.scope IN ('Unknown','') AND excluded.project != 'Unknown project'
                                THEN excluded.scope ELSE jobs.scope END,
                            project=CASE WHEN jobs.project IN ('Unknown project','') 
                                THEN excluded.project ELSE jobs.project END,
                            duration=COALESCE(jobs.duration, excluded.duration)
                        """, (key, r["scope"], j["name"], j["finished"], j["result"], j.get("duration"), project))
                old = db.execute("SELECT state FROM states WHERE runner=?", (key,)).fetchone()
                if old and old[0] != state:
                    if state in ("Stopped", "Offline", "Unknown") or old[0] in ("Stopped", "Offline", "Unknown"):
                        message = "{} on {}: {} to {}".format(r["name"], r["host"], old[0], state)
                        db.execute("INSERT INTO alerts(stamp,runner,message) VALUES (?,?,?)", (now, key, message))
                        notices.append(message)
                db.execute("INSERT OR REPLACE INTO states VALUES (?,?)", (key, state))
            db.execute("DELETE FROM samples WHERE stamp < ?", (now - 8 * DAY,))
            db.execute("DELETE FROM jobs WHERE finished < ?", (now - 90 * DAY,))
            db.execute("DELETE FROM alerts WHERE stamp < ?", (now - 90 * DAY,))
        return notices

    def report(self, hours=24, now=None):
        now = time.time() if now is None else now
        hours = 168 if hours == 168 else 24
        step = 1800 if hours == 168 else 300
        cutoff = now - hours * 3600
        with self.connect() as db:
            samples = db.execute("""
                SELECT runner, CAST(stamp / ? AS INTEGER) * ?, AVG(cpu), AVG(ram),
                       AVG(active), COUNT(*)
                FROM samples WHERE stamp >= ? GROUP BY runner, 2 ORDER BY 2
                """, (step, step, cutoff)).fetchall()
            jobs = db.execute("""
                SELECT scope, COUNT(*),
                       SUM(CASE WHEN lower(result) IN ('success','succeeded') THEN 1 ELSE 0 END),
                       AVG(duration), COUNT(duration)
                FROM jobs WHERE finished >= ? GROUP BY scope ORDER BY scope
                """, (cutoff,)).fetchall()
            recent_jobs = db.execute("""
                SELECT runner, project, name, finished, result, duration
                FROM jobs WHERE finished >= ? ORDER BY finished DESC LIMIT 200
                """, (cutoff,)).fetchall()
            alerts = db.execute("SELECT id,stamp,message FROM alerts ORDER BY id DESC LIMIT 100").fetchall()
        series = {}
        for key, stamp, cpu, ram, active, count in samples:
            series.setdefault(key, []).append(dict(stamp=stamp, cpu=round(cpu, 1),
                ram=round(ram, 1), active=round(active * 100, 1), count=count))
        return {"hours": hours, "series": series,
                "stats": [{"scope": scope, "completed": count, "success": success,
                           "average_seconds": average, "timed_jobs": timed}
                          for scope, count, success, average, timed in jobs],
                "jobs": [{"runner": runner, "project": project, "name": name,
                          "finished": finished, "result": result, "duration": duration}
                         for runner, project, name, finished, result, duration in recent_jobs],
                "alerts": [{"id": i, "stamp": stamp, "message": msg} for i, stamp, msg in alerts]}


def summary(snapshot):
    runners = snapshot.get("runners", [])
    return {"runners": len(runners), "active": sum(r["status"] == "Active" for r in runners),
            "listening": sum(r["status"] == "Listening" for r in runners),
            "stopped": sum(r["status"] == "Stopped" for r in runners),
            "unknown": sum(r["status"] == "Unknown" for r in runners),
            "offline": sum(r.get("github") == "Offline" for r in runners),
            "updated": snapshot.get("updated")}


def notify_mac(message):
    # Pass message as argv; never interpolate it into executable AppleScript.
    run(["/usr/bin/osascript", "-e", "on run argv",
         "-e", 'display notification (item 1 of argv) with title "Runner Monitor"',
         "-e", "end run", message], 5)


def manage_agent(info, action, busy, home=None, execute=run):
    """Only operate current user's standard Actions LaunchAgents."""
    home = Path.home() if home is None else Path(home)
    if action not in ("start", "stop", "restart"):
        raise ValueError("Invalid operation")
    label = info.get("label", "")
    if not re.fullmatch(r"actions\.runner\.[A-Za-z0-9_.-]+", label):
        raise ValueError("Not a GitHub Actions LaunchAgent")
    plist = home / "Library/LaunchAgents" / (label + ".plist")
    if info.get("system") or info.get("plist") != str(plist) or not plist.is_file() or plist.is_symlink():
        raise ValueError("Only current-user LaunchAgents are manageable")
    if plist.stat().st_uid != os.getuid():
        raise ValueError("LaunchAgent is not owned by current user")
    if action != "start" and busy:
        raise ValueError("Runner is active or its state is unknown; refusing to interrupt it")
    domain = "gui/" + str(os.getuid())
    target = domain + "/" + label
    code, _ = execute(["/bin/launchctl", "print", target])
    loaded = code == 0
    if action == "stop":
        code, _ = execute(["/bin/launchctl", "disable", target])
        if code:
            raise RuntimeError("launchctl disable failed")
    if action in ("stop", "restart") and loaded:
        code, _ = execute(["/bin/launchctl", "bootout", target])
        if code:
            if action == "stop":
                execute(["/bin/launchctl", "enable", target])
            raise RuntimeError("launchctl bootout failed")
        loaded = False
    if action in ("start", "restart"):
        code, _ = execute(["/bin/launchctl", "enable", target])
        if code:
            raise RuntimeError("launchctl enable failed")
        argv = ["/bin/launchctl", "kickstart", target] if loaded else [
            "/bin/launchctl", "bootstrap", domain, str(plist)]
        code, _ = execute(argv)
        if code:
            raise RuntimeError("launchctl start failed")
    return "Request completed; refresh to verify runner state"
