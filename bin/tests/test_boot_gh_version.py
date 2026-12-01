#!/usr/bin/env python3
"""Boot-shim tests for the gh capability gate (GH1–GH5).

gh < 2.82.1 fetches `projectCards` in the GraphQL lookup that precedes every
`pr edit`. GitHub answers NOT_FOUND for that field, the PR node comes back
null, and the command exits 1 without writing title or body — while printing a
single line that reads like a deprecation notice. Piped into `tail`/`grep`, the
session sees the pipeline's exit 0 and believes the edit landed. #1101 lost a
title and a body update exactly that way.

Pinned invariants:

  GH1  gh older than 2.82.1        -> degraded, names the version and the failure
  GH2  gh >= 2.82.1                -> ok
  GH3  gh absent                   -> skipped (boot survives)
  GH4  unparseable `gh --version`  -> degraded, never raises
  GH5  wired into run() after preflight
"""

import contextlib
import importlib.util
import inspect
import io
import os
import stat
import tempfile
import unittest
from unittest import mock

_SELF_DIR = os.path.dirname(os.path.abspath(__file__))

_spec = importlib.util.spec_from_file_location(
    "freebuff_boot", os.path.join(_SELF_DIR, "..", "freebuff-boot.py"))
freebuff_boot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(freebuff_boot)

Boot = freebuff_boot.Boot


def _boot():
    return Boot(role="analyst", model="freebuff/buffy", channel="interactive",
                ttl=900, budget=10, lease_policy="auto", update_pointer=False,
                limit=20, dry_run=True, strict=False)


def _fake_gh(bindir: str, output: str) -> str:
    path = os.path.join(bindir, "gh")
    # printf is a shell builtin: the tests scrub PATH down to the fake bin dir,
    # so external tools like cat would not resolve.
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("#!/bin/sh\nprintf '%s\\n' \"" + output.replace('"', '\\"') + "\"\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _run_tooling(bindir: str) -> dict:
    boot = _boot()
    with mock.patch.dict(os.environ, {"PATH": bindir}, clear=False):
        with contextlib.redirect_stdout(io.StringIO()):
            boot.tooling()
    assert len(boot.steps) == 1, boot.steps
    return boot.steps[0]


class GhVersionGateTest(unittest.TestCase):
    def test_old_gh_is_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            _fake_gh(d, "gh version 2.46.0 (2025-01-13 Debian 2.46.0-3)")
            step = _run_tooling(d)
        self.assertEqual(step["step"], "tooling-gh")
        self.assertEqual(step["status"], "degraded")
        self.assertIn("2.46.0", step["detail"])
        self.assertIn("2.82.1", step["detail"])
        self.assertIn("projectCards", step["detail"])

    def test_current_gh_is_ok(self):
        with tempfile.TemporaryDirectory() as d:
            _fake_gh(d, "gh version 2.106.0 (2026-11-25)")
            step = _run_tooling(d)
        self.assertEqual(step["status"], "ok")
        self.assertIn("2.106.0", step["detail"])

    def test_boundary_version_is_ok(self):
        with tempfile.TemporaryDirectory() as d:
            _fake_gh(d, "gh version 2.82.1 (2026-01-01)")
            step = _run_tooling(d)
        self.assertEqual(step["status"], "ok")

    def test_missing_gh_is_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            step = _run_tooling(d)
        self.assertEqual(step["status"], "skipped")
        self.assertIn("not installed", step["detail"])

    def test_unparseable_output_degrades_without_raising(self):
        with tempfile.TemporaryDirectory() as d:
            _fake_gh(d, "command not found: gh")
            step = _run_tooling(d)
        self.assertEqual(step["status"], "degraded")
        self.assertIn("unparseable", step["detail"])

    def test_wired_into_run(self):
        src = inspect.getsource(Boot.run)
        self.assertIn("self.tooling()", src)
        # after pre-flight, before the lease, so the session learns it before
        # it tries to publish anything
        self.assertLess(src.index("self.preflight()"), src.index("self.tooling()"))
        self.assertLess(src.index("self.tooling()"), src.index("self.lease()"))


if __name__ == "__main__":
    unittest.main()
