"""Exercise the actual scanner pipeline without a server or credentials."""

from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest
import os

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/vanadium-sonar.yml"
CLEAN = """12:01:41.439 INFO  Sensor Python Sensor [python]
12:01:41.530 INFO  781 source files to be analyzed
12:01:56.115 INFO  781/781 source files have been analyzed
12:01:56.413 INFO  781 source files to be analyzed
12:02:20.637 INFO  781/781 source files have been analyzed
12:02:24.000 INFO  Sensor IaC [iac]
12:02:24.584 INFO  0 source files to be analyzed
12:02:25.141 INFO  0/0 source files have been analyzed
12:02:26.306 INFO  Sensor JavaScript analysis [javascript]
12:02:28.845 INFO  137 source files to be analyzed
12:02:37.918 INFO  137/137 source files have been analyzed
12:02:37.919 INFO  Sensor TypeScript analysis [javascript]
12:02:37.929 INFO  475 source files to be analyzed
12:04:47.201 INFO  475/475 source files have been analyzed
12:04:47.202 INFO  Sensor TypeScript analysis [javascript] (done) | time=129283ms
12:05:06.684 INFO  ANALYSIS SUCCESSFUL
12:05:07.556 INFO  EXECUTION SUCCESS
"""


class ScanGuardTest(unittest.TestCase):
    def run_pipeline(self, log, status=0, diagnostic=""):
        workflow = WORKFLOW.read_text()
        step = workflow.split("- name: SonarQube scan (vanadium CI)", 1)[1]
        command = step.split("- name: Align new_coverage", 1)[0].split("run: |", 1)[1]
        with tempfile.TemporaryDirectory() as home:
            scanner = Path(home) / "bin/sonar-scanner"
            scanner.parent.mkdir()
            scanner.write_text('#!/bin/bash\ncat\necho "$DIAGNOSTIC" >&2\nexit "$STATUS"\n')
            scanner.chmod(0o700)
            return subprocess.run(
                ["bash", "-e", "-c", textwrap.dedent(command)],
                env=dict(os.environ, HOME=home, STATUS=str(status), DIAGNOSTIC=diagnostic),
                input=log, capture_output=True, text=True, cwd=ROOT, timeout=10,
            )

    def test_complete_sensor_passes_are_streamed(self):
        result = self.run_pipeline(CLEAN)
        self.assertEqual(result.returncode, 0, result)
        self.assertIn(CLEAN, result.stdout)

        self.assertIn('Sonar scan seconds: ', result.stderr)

    def test_project_skips_rejected_even_when_progress_reports_completion(self):
        for message in (
            "INFO  Skipped 88 file(s) because they were not part of any tsconfig.json "
            "(enable debug logs to see the full list)",
            "WARN  Skipped 1 file because it was not part of any tsconfig.json",
        ):
            with self.subTest(message=message):
                log = CLEAN.replace("12:04:47.201", message + "\n12:04:47.201")
                result = self.run_pipeline(log)
                self.assertEqual(result.returncode, 1, result)
                self.assertIn("TypeScript files skipped", result.stdout)
                self.assertIn("EXECUTION SUCCESS", result.stdout)

    def test_unrelated_or_zero_skips_are_permitted(self):
        result = self.run_pipeline(
            "INFO  Skipped 0 file(s) because they were not part of any tsconfig.json\n"
            "INFO  Skipped 7 files because of SCM ignores\n" + CLEAN
        )
        self.assertEqual(result.returncode, 0, result)

    def test_scanner_error_survives_successful_guard(self):
        self.assertEqual(self.run_pipeline(CLEAN, status=17).returncode, 17)

    def test_zero_exit_bridge_failure_on_stderr(self):
        result = self.run_pipeline(
            CLEAN, diagnostic="18:37:49.334 ERROR eslint-bridge Node.js process is unresponsive"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("scanner logged an error", result.stdout)

    def test_partial_or_absent_counts_fail_even_with_success_banner(self):
        for log in (
            CLEAN.replace("475/475", "147/475"),
            CLEAN.replace("475/475", "147/147"),
            CLEAN.replace("475/475 source files have been analyzed", "timed out"),
            CLEAN.replace("TypeScript analysis", "other analysis"),
            CLEAN.replace("475", "0"),
            CLEAN.replace("781/781 source files have been analyzed", "lost", 1),
            CLEAN.replace("EXECUTION SUCCESS", ""),
            "",
        ):
            with self.subTest(log=log):
                result = self.run_pipeline(log)
                self.assertEqual(result.returncode, 1)
                self.assertIn("::error::Sonar analysis rejected", result.stdout)
