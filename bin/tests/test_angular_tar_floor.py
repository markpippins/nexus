"""Gate the Angular tar-floor guard and its CI wiring in `make bintests`.

The guard lives at angular/tools/check-tar-floor.mjs; its tests use Node's
built-in runner (no dependencies). run_bin_tests.py only discovers
bin/tests/test_*.py, so without this bridge its suite would be ungated — the
"silently not run" failure mode that runner exists to prevent.

This bridge also asserts the workflow wiring, because the guard only prevents
rot if CI actually runs it. The unit suite proves the comparison; this file
proves the comparison is invoked, for every committed Angular CLI project, and
before the production build.
"""
from __future__ import annotations

import pathlib
import re
import subprocess
import sys
import unittest

_GUARD_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(_GUARD_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_GUARD_REPO_ROOT))

from host_tool_guard import missing_tools  # noqa: E402

import yaml  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parent.parent.parent
TOOLS = REPO / "angular" / "tools"
GUARD = TOOLS / "check-tar-floor.mjs"
SUITE = TOOLS / "check-tar-floor.test.mjs"
WORKFLOW = REPO / ".github" / "workflows" / "angular-builds.yml"
FLOOR = "8.0.2"


def _committed_cli_projects() -> list[str]:
    """Directory names of committed Angular CLI apps under angular/*."""
    proc = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", "angular/*/angular.json"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git ls-files failed: {proc.stderr.strip()}")
    names = []
    for entry in proc.stdout.split("\0"):
        if not entry:
            continue
        project = REPO / entry
        if not (project.parent / "package.json").is_file():
            raise AssertionError(f"{entry} has no package.json beside it")
        names.append(project.parent.name)
    return sorted(names)


class TarFloorGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = yaml.safe_load(WORKFLOW.read_text())

    def test_guard_and_suite_are_committed(self):
        self.assertTrue(GUARD.is_file(), f"missing guard: {GUARD}")
        self.assertTrue(SUITE.is_file(), f"missing guard suite: {SUITE}")

    def test_floor_is_the_agreed_version(self):
        self.assertRegex(
            GUARD.read_text(),
            rf"DEFAULT_FLOOR = ['\"]{re.escape(FLOOR)}['\"]",
            f"guard floor is not {FLOOR}",
        )

    def test_node_suite_passes(self):
        if missing_tools("node"):
            self.fail("node is required to run the tar-floor guard suite")
        proc = subprocess.run(
            ["node", "--test", "--test-reporter=spec", str(SUITE)],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        counts = self._summary(output)
        self.assertGreater(counts.get("pass", 0), 0, f"suite reported no passing tests:\n{output}")
        self.assertEqual(counts.get("fail", 0), 0, f"suite reported failures:\n{output}")

    def test_workflow_runs_the_guard_on_pull_requests(self):
        # `on` parses as the boolean True key in YAML 1.1.
        triggers = self.workflow.get(True) or self.workflow.get("on")
        self.assertIsInstance(triggers, dict, "workflow has no trigger block")
        pull_request = triggers.get("pull_request")
        self.assertIsNotNone(pull_request, "workflow does not run on pull requests")
        if isinstance(pull_request, dict):
            branches = pull_request.get("branches")
            self.assertTrue(
                branches is None or branches == ["**"],
                f"pull_request base filter skips stacked PRs: {branches}",
            )
        self.assertIn("workflow_dispatch", triggers)

    def test_matrix_covers_every_committed_ui(self):
        projects = _committed_cli_projects()
        self.assertGreater(len(projects), 0, "no committed Angular CLI projects found")
        useful = [
            job
            for job in self.workflow["jobs"].values()
            if (job.get("strategy") or {}).get("matrix", {}).get("ui")
        ]
        self.assertEqual(len(useful), 1, "expected exactly one matrix job over the UIs")
        matrix = useful[0]["strategy"]["matrix"]["ui"]
        self.assertEqual(sorted(matrix), projects, "matrix and committed Angular UIs differ")

    def test_each_matrix_job_installs_checks_then_builds(self):
        job = next(
            job
            for job in self.workflow["jobs"].values()
            if (job.get("strategy") or {}).get("matrix", {}).get("ui")
        )
        self.assertIn("timeout-minutes", job, "job has no timeout")
        self.assertEqual(
            (job.get("defaults") or {}).get("run", {}).get("working-directory"),
            "angular/${{ matrix.ui }}",
            "steps do not run in the UI directory",
        )
        runs = [str(step.get("run", "")) for step in job["steps"]]
        joined = "\n".join(runs)
        self.assertIn("npm install", joined, "workflow never installs dependencies")
        guard_at = next((i for i, run in enumerate(runs) if "check-tar-floor.mjs" in run), None)
        build_at = next((i for i, run in enumerate(runs) if "npm run build" in run), None)
        self.assertIsNotNone(guard_at, "workflow never runs check-tar-floor.mjs")
        self.assertIsNotNone(build_at, "workflow never runs the production build")
        self.assertLess(guard_at, build_at, "the tar floor should fail before the build runs")

    def test_workflow_declares_read_only_permissions(self):
        self.assertEqual(self.workflow.get("permissions"), {"contents": "read"})

    @staticmethod
    def _summary(output: str) -> dict[str, int]:
        """Read `ℹ pass 20` (spec) and `# pass 20` (TAP) summaries alike."""
        counts: dict[str, int] = {}
        for line in output.splitlines():
            match = re.match(r"^[\s#\u2139]*\b(tests|pass|fail)\b\s+(\d+)\s*$", line)
            if match:
                label, value = match.group(1), int(match.group(2))
                counts[label] = counts.get(label, 0) + value
        return counts


if __name__ == "__main__":
    unittest.main()
