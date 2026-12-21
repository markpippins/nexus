"""Stream scanner output and fail CI on incomplete analysis, even on exit 0.

The SonarQube 9.9 JS bridge can die mid-sensor while the scanner still uploads
a report. A partial report must never set the shared new-coverage threshold.
"""

import re
import sys


def check(lines):
    # The Python sensor runs several passes. Pair each announced count with
    # its own completion before the next pass or sensor, including 0/0.
    required = {
        "Python Sensor [python]",
        "JavaScript analysis [javascript]",
        "TypeScript analysis [javascript]",
    }
    sensor = None
    expected = None
    success = False
    for line in lines:
        match = re.match(r"^(?:\d\d:\d\d:\d\d\.\d+\s+)?(INFO|WARN|ERROR)\s+(.+)", line)
        if not match:
            continue
        level, message = match.groups()
        if level == "ERROR":
            return "scanner logged an error"
        # SonarJS counts files with no matching TS project as completed,
        # e.g. "Skipped 88 file(s) ..." followed by a green 475/475.
        if re.match(r"Skipped [1-9]\d* file(?:s|\(s\))? because .*not part of any tsconfig", message, re.I):
            return "TypeScript files skipped — check sonar.typescript.tsconfigPaths"
        if message.startswith("Sensor "):
            if expected is not None:
                return "sensor ended without its file count"
            sensor = message.removeprefix("Sensor ")
        elif start := re.fullmatch(r"(\d+) source files? to be analyzed", message):
            if expected is not None:
                return "missing file count before next pass"
            expected = int(start[1])
        elif end := re.fullmatch(r"(\d+)/(\d+) source files? have been analyzed", message):
            if int(end[1]) != expected or int(end[2]) != expected:
                return "analyzed file count disagrees with announced total"
            if expected:
                required.discard(sensor)
            expected = None
        elif message == "EXECUTION SUCCESS":
            success = True
    if expected is not None or required or not success:
        return "incomplete scanner output or missing Python/JavaScript/TypeScript sources"
    return None


def stream():
    for line in sys.stdin:
        sys.stdout.write(line)
        yield line.rstrip()


if __name__ == "__main__":
    output = stream()
    if "--profile" in sys.argv:
        from sonar_scan_profile import profile
        output = profile(output)
    error = check(output)
    if error:
        # Keep draining so the original scanner diagnostics reach the job log.
        for _ in output:
            pass
        print(f"::error::Sonar analysis rejected — {error}")
        sys.exit(1)
