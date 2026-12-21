"""Measure the scanner interval using cgroup v2 counters, without polling.

CPU usage is summed across cores. Pressure is elapsed time with at least
one task stalled. Measurements cover the runner service (including children)
and, when present, Ollama in the same systemd slice. Missing counters stay
absent rather than implying that the service was idle.
"""

import json
from pathlib import Path
import re
import sys
import time


def runner_group():
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            if line.startswith("0::/"):
                relative = Path(line[4:])
                if relative.is_absolute() or ".." in relative.parts:
                    return None
                path = Path("/sys/fs/cgroup") / relative
                if path.name.endswith(".service"):
                    return path
    except (OSError, UnicodeError):
        pass
    return None


def snapshot(group):
    if group is None:
        return {}
    result = {}
    for key, path, pattern in (
        ("runner_cpu", group / "cpu.stat", r"^usage_usec (\d+)"),
        ("ollama_cpu", group.parent / "ollama.service/cpu.stat", r"^usage_usec (\d+)"),
        ("cpu_stall", group / "cpu.pressure", r"^some .*total=(\d+)"),
        ("memory_stall", group / "memory.pressure", r"^some .*total=(\d+)"),
    ):
        try:
            match = re.search(pattern, path.read_text(), re.MULTILINE)
            if match:
                result[key] = int(match[1])
        except (OSError, ValueError):
            continue
    return result


def peak_mhz():
    """Highest reported core frequency at this instant, not a time average."""
    try:
        speeds = Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_cur_freq")
        return max((int(path.read_text()) // 1000 for path in speeds), default=None)
    except (OSError, ValueError):
        return None


SENSORS = re.compile(
    r"INFO\s+Sensor (Python Sensor|JavaScript analysis|TypeScript analysis) "
    r"\[\w+\]( \(done\))?"
)


def profile(lines):
    group = runner_group()
    before = snapshot(group)
    start = time.monotonic()
    for line in lines:
        match = SENSORS.search(line)
        if match and (mhz := peak_mhz()) is not None:
            phase = "end" if match[2] else "start"
            print(f"Sonar CPU peak MHz at {match[1]} {phase}: {mhz}", file=sys.stderr)
        yield line
    elapsed = time.monotonic() - start
    after = snapshot(group)
    seconds = {key: round((after[key] - value) / 1_000_000, 3)
               for key, value in before.items() if after.get(key, -1) >= value}
    seconds["elapsed"] = round(elapsed, 3)
    print("Sonar scan seconds: " + json.dumps(seconds, sort_keys=True), file=sys.stderr)
