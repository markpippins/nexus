#!/usr/bin/env python3
"""Hermetic tests for bin/mongo-backup-drift.py.

The check answers one question: are the files under
~/.local/lib/nexus/mongo-backup/ the same bytes as a git ref? Production runs
that copy, not the checkout, so a merge alone leaves old logic live. Measured
2026-12-12: the copy was from 2026-11-11 and still had the fail-open coverage
gate after the fail-closed fix had merged.

Each test builds a throwaway git repo (the "ref") and a throwaway install dir,
so nothing reads the real checkout or the real ~/.local copy.

Run:
  python3 -m pytest bin/tests/test_mongo_backup_drift.py -q
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

_GUARD_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(_GUARD_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_GUARD_REPO_ROOT))

from host_tool_guard import skip_unless_host_tools  # noqa: E402

pytestmark = skip_unless_host_tools(
    "git", doing="these tests build a throwaway repository for the check to read"
)

REPO = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = REPO / "bin" / "mongo-backup-drift.py"

SCRIPT_BODY = "#!/usr/bin/env bash\nlog() { echo \"$*\"; }\n"
GUARD_BODY = "#!/usr/bin/env bash\ndrive_guard_require_dir() { :; }\n"


class Drift(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mongodrift-")
        self.root = pathlib.Path(self.tmp.name)
        self.repo = self.root / "repo"
        (self.repo / "bin" / "lib").mkdir(parents=True)
        (self.repo / "bin" / "mongo-backup.sh").write_text(SCRIPT_BODY)
        (self.repo / "bin" / "lib" / "drive-guard.sh").write_text(GUARD_BODY)
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.email=t@example.com", "-c", "user.name=t",
                 "commit", "-q", "-m", "fixture")

        # A second commit so a moved ref is distinguishable from HEAD.
        (self.repo / "README").write_text("later\n")
        self.git("add", "-A")
        self.git("-c", "user.email=t@example.com", "-c", "user.name=t",
                 "commit", "-q", "-m", "later")
        self.head = self.git("rev-parse", "HEAD").strip()

        self.libdir = self.root / "installed"
        (self.libdir / "lib").mkdir(parents=True)
        self.install(SCRIPT_BODY, GUARD_BODY)

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        out = subprocess.run(["git", "-C", str(self.repo), *args],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def install(self, script: str, guard: str):
        (self.libdir / "mongo-backup.sh").write_text(script)
        (self.libdir / "lib" / "drive-guard.sh").write_text(guard)

    def run_check(self, *extra, ref="HEAD"):
        args = [sys.executable, str(SCRIPT), "--repo", str(self.repo),
                "--libdir", str(self.libdir), "--ref", ref, *extra]
        return subprocess.run(args, capture_output=True, text=True, timeout=60)

    # -- agreement ---------------------------------------------------------
    def test_matching_copies_report_no_drift(self):
        r = self.run_check()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("no drift", r.stdout)
        self.assertIn("current  mongo-backup.sh", r.stdout)
        self.assertIn("current  lib/drive-guard.sh", r.stdout)

    def test_both_installed_files_are_checked(self):
        r = self.run_check("--json")
        files = [f["file"] for f in json.loads(r.stdout)["files"]]
        self.assertEqual(files, ["mongo-backup.sh", "lib/drive-guard.sh"],
                         "the installer writes two files; both must be compared")

    # -- drift -------------------------------------------------------------
    def test_changed_installed_script_is_reported(self):
        self.install(SCRIPT_BODY + "WARNING=skipped\n", GUARD_BODY)
        r = self.run_check()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("DRIFT", r.stdout)
        self.assertIn("mongo-backup.sh", r.stdout)
        self.assertIn("bin/install-mongo-backup.sh", r.stdout,
                      "the report must name the fix")

    def test_changed_installed_lib_is_reported(self):
        self.install(SCRIPT_BODY, GUARD_BODY + "extra() { :; }\n")
        r = self.run_check("--json")
        self.assertEqual(r.returncode, 1)
        data = json.loads(r.stdout)
        by_file = {f["file"]: f["status"] for f in data["files"]}
        self.assertEqual(by_file, {"mongo-backup.sh": "current",
                                   "lib/drive-guard.sh": "drift"})

    def test_first_differing_line_is_reported(self):
        self.install(SCRIPT_BODY.replace("log()", "log2()"), GUARD_BODY)
        r = self.run_check("--json")
        entry = json.loads(r.stdout)["files"][0]
        self.assertEqual(entry["first_diff_line"], 2)

    def test_extra_trailing_line_counts_as_drift(self):
        # A stale copy that is otherwise identical still must not pass: the
        # old fail-open gate was one such block.
        self.install(SCRIPT_BODY, GUARD_BODY)
        (self.libdir / "mongo-backup.sh").write_text(SCRIPT_BODY + "old_gate\n")
        r = self.run_check()
        self.assertEqual(r.returncode, 1)
        self.assertIn("DRIFT", r.stdout)

    # -- missing install ---------------------------------------------------
    def test_missing_installed_script_is_reported(self):
        (self.libdir / "mongo-backup.sh").unlink()
        r = self.run_check()
        self.assertEqual(r.returncode, 1)
        self.assertIn("MISSING", r.stdout)
        self.assertIn("not installed", r.stdout)

    def test_missing_install_dir_is_reported(self):
        args = [sys.executable, str(SCRIPT), "--repo", str(self.repo),
                "--libdir", str(self.root / "absent"), "--ref", "HEAD", "--json"]
        r = subprocess.run(args, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        data = json.loads(r.stdout)
        self.assertEqual(data["status"], "drift")
        self.assertEqual([f["status"] for f in data["files"]],
                         ["missing", "missing"])

    # -- tooling failure ---------------------------------------------------
    def test_unknown_ref_is_a_tooling_failure_not_drift(self):
        r = self.run_check(ref="no-such-ref")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("FAIL", r.stderr)

    def test_json_carries_the_compared_commit(self):
        r = self.run_check("--json")
        data = json.loads(r.stdout)
        self.assertEqual(data["status"], "current")
        self.assertEqual(data["commit"], self.head)
        self.assertIn("commit_date", data)


if __name__ == "__main__":
    unittest.main()
