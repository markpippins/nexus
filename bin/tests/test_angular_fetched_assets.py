"""Gate the fetched-asset build guard's own suite in `make bintests`.

The guard lives at angular/tools/check-fetched-assets.mjs and its tests are
Node's built-in runner (no dependencies). run_bin_tests.py only discovers
bin/tests/test_*.py, so without this bridge the guard's tests would be ungated
-- the exact "silently not run" failure mode that runner exists to prevent.

Why it matters for the guard, not just for tidiness: the check fails builds on
a *missing* file, so a false positive here breaks every Angular build. Its
matching rules (comments, interpolated URLs, stylesheet-relative URLs,
angular.json outputPath shapes) are the whole product, and a wrong rule is
only visible if the tests run.
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
import unittest

import sys
_GUARD_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(_GUARD_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_GUARD_REPO_ROOT))

from host_tool_guard import missing_tools  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parent.parent.parent
TOOLS = REPO / "angular" / "tools"
SUITE = TOOLS / "check-fetched-assets.test.mjs"
GUARD = TOOLS / "check-fetched-assets.mjs"


def _committed(pattern: str) -> list[pathlib.Path]:
    """Repo paths matching `pattern` that THIS repository commits.

    `angular/*` mixes committed apps with submodules (data-explorer-ui) and
    gitignored scratch copies (application-host). A filesystem glob sees all
    three on a developer machine and only the committed one in CI, so this guard
    has to ask git what the commit actually contains.
    """
    proc = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", pattern],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git ls-files failed for {pattern}: {proc.stderr.strip()}")
    return [REPO / entry for entry in proc.stdout.split("\0") if entry]


class FetchedAssetGuardTests(unittest.TestCase):
    def test_guard_and_suite_are_committed(self):
        self.assertTrue(GUARD.is_file(), f"missing guard: {GUARD}")
        self.assertTrue(SUITE.is_file(), f"missing guard suite: {SUITE}")

    def test_node_suite_passes(self):
        if missing_tools("node"):
            self.fail("node is required to run the fetched-asset guard suite")
        node = "node"
        # Pin the reporter: node --test silently uses TAP rather than spec when
        # stdout is a pipe (as it is under CI), and a summary parser that only
        # knows one format reads the other as "zero tests" - which is how this
        # guard first reported a green suite as a failure.
        proc = subprocess.run(
            [node, "--test", "--test-reporter=spec", str(SUITE)],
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

    def test_angular_cli_builds_run_the_guard(self):
        """The guard is only a build-time check if the build invokes it."""
        cli_projects = sorted({path.parent for path in _committed("angular/*/angular.json")})
        self.assertGreater(len(cli_projects), 0, "no committed Angular CLI projects found")
        self.assertGreater(len(cli_projects), 0, "no Angular CLI projects found")
        for project in cli_projects:
            package = json.loads((project / "package.json").read_text())
            build = package.get("scripts", {}).get("build", "")
            self.assertIn(
                "check-fetched-assets.mjs",
                build,
                f"{project.relative_to(REPO)} build does not run the fetched-asset guard",
            )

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
