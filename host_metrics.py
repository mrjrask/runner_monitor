"""Read-only host telemetry; no root privileges; optional sensor utility."""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path

GIB = 1024 ** 3


def output(*args, timeout=5):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return result.stdout if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def number(pattern, text):
    match = re.search(pattern, text)
    return float(match[1]) if match else None


def disk_metrics(paths):
    results = []
    seen = set()
    for path in paths:
        try:
            path = Path(path).expanduser().resolve(strict=True)
            device = path.stat().st_dev
            if device in seen:
                continue
            seen.add(device)
            usage = shutil.disk_usage(path)
            results.append({"path": str(path), "total_gib": round(usage.total / GIB, 1),
                            "free_gib": round(usage.free / GIB, 1)})
        except OSError:
            continue
    return results


THERMAL_STATES = {"0": "Nominal", "1": "Fair", "2": "Serious", "3": "Critical"}


def mac_thermal_state():
    # Public Foundation API, queried using the built-in JXA bridge.
    state = output("/usr/bin/osascript", "-l", "JavaScript", "-e",
                   'ObjC.import("Foundation"); $.NSProcessInfo.processInfo.thermalState',
                   timeout=4).strip()
    return THERMAL_STATES.get(state)


def mac_temperature():
    # macmon supports Apple Silicon and reads sensors without sudo. The
    # LaunchAgent PATH includes both Homebrew locations (ARM and Intel).
    macmon = shutil.which("macmon")
    if macmon:
        sample = output(macmon, "pipe", "-s", "1", "-i", "500", timeout=5)
        for line in sample.splitlines():
            try:
                temp = json.loads(line)["temp"]["cpu_temp_avg"]
            except (ValueError, TypeError, KeyError):
                continue
            if type(temp) in (int, float) and 0 < temp < 150:
                return round(temp, 1), "macmon (CPU sensor average)"
    # Preserve compatibility with the previously supported utility.
    sensor = shutil.which("osx-cpu-temp")
    temp = number(r"^\s*([\d.]+)\s*°?C", output(sensor)) if sensor else None
    if temp is not None and 0 < temp < 150:
        return round(temp, 1), "osx-cpu-temp"
    return None, None


def mac_metrics():
    total = number(r"^(\d+)", output("/usr/sbin/sysctl", "-n", "hw.memsize"))
    boot = number(r"sec\s*=\s*(\d+)", output("/usr/sbin/sysctl", "-n", "kern.boottime"))
    top = output("/usr/bin/top", "-l", "2", "-s", "1", "-n", "0", timeout=6)
    idle = re.findall(r"CPU usage:.*?([\d.]+)% idle", top)
    vm = output("/usr/bin/vm_stat")
    size = number(r"page size of (\d+) bytes", vm)
    pages = [number(r"^" + label + r":\s+(\d+)", line)
             for label in ("Pages active", "Pages wired down", "Pages occupied by compressor")
             for line in vm.splitlines() if line.startswith(label + ":")]
    used = sum(pages) * size if size and len(pages) == 3 and None not in pages else None
    pressure = output("/usr/bin/memory_pressure", "-Q")
    pressure_level = number(r"^(\d+)", output("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"))
    thermal = output("/usr/bin/pmset", "-g", "therm")
    speed = number(r"CPU_Speed_Limit\s*=\s*(\d+)", thermal)
    if speed is not None and not 0 <= speed <= 100:
        speed = None
    temp, temp_source = mac_temperature()
    state = mac_thermal_state()
    return {"cpu_percent": round(100 - float(idle[-1]), 1) if idle else None,
            "memory_total_gib": round(total / GIB, 1) if total else None,
            "memory_used_gib": round(used / GIB, 1) if used is not None else None,
            "memory_free_percent": number(r"System-wide memory free percentage:\s*(\d+)%", pressure),
            "memory_pressure_level": pressure_level if pressure_level in (1, 2, 4) else None,
            "temperature_c": temp, "temperature_source": temp_source,
            "thermal_state": state, "thermal_speed_limit_percent": speed,
            "uptime_seconds": max(0, int(time.time() - boot)) if boot else None}


def linux_metrics():
    try:
        mem = Path("/proc/meminfo").read_text()
        total = number(r"MemTotal:\s*(\d+)", mem)
        available = number(r"MemAvailable:\s*(\d+)", mem)
    except OSError:
        total = available = None
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        uptime = None
    def counters():
        fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:9]
        values = list(map(int, fields))
        return sum(values), values[3] + values[4]
    try:
        before, idle_before = counters()
        time.sleep(0.25)
        after, idle_after = counters()
        cpu = round(100 * (1 - (idle_after - idle_before) / (after - before)), 1) if after > before else None
    except (OSError, ValueError, IndexError):
        cpu = None
    temp = None
    for zone in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
        try:
            if not re.search(r"cpu|soc|package", (zone / "type").read_text(), re.I):
                continue
            value = float((zone / "temp").read_text()) / 1000
            if 0 < value < 150:
                temp = max(temp or value, value)
        except (OSError, ValueError):
            continue
    return {"cpu_percent": cpu, "memory_total_gib": round(total / 1024**2, 1) if total else None,
            "memory_used_gib": round((total - available) / 1024**2, 1) if total and available is not None else None,
            "memory_free_percent": round(100 * available / total, 1) if total and available is not None else None,
            "temperature_c": temp, "thermal_speed_limit_percent": None, "uptime_seconds": uptime}


def host_metrics(paths=()):
    system = platform.system()
    metrics = mac_metrics() if system == "Darwin" else linux_metrics() if system == "Linux" else {}
    metrics.update(disks=disk_metrics([Path.home(), *paths]), updated=time.time(), platform=system)
    return metrics
