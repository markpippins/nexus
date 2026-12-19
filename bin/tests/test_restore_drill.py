#!/usr/bin/env python3
"""Hermetic tests for bin/restore-drill.py.

No database, ssh, or backup archive: every subprocess call goes through an
injected fake runner. Pins the repeatable contract:

  * latest nexus__YYYYMMDD_HHMMSS.dump is selected from the remote listing;
  * a local --backup path works without ssh;
  * V240 objects, view probe, and rolled-back sweep probe are checked;
  * run py check-migration-ledger.py against the scratch database;
  * the scratch database is always dropped, including on failures;
  * an existing database or production name is never reused or dropped.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

_SELF = Path(__file__).resolve()
_REPO = _SELF.parents[2]
_TOOL = _REPO / "bin" / "restore-drill.py"

_spec = importlib.util.spec_from_file_location("restore_drill", _TOOL)
restore_drill = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = restore_drill
_spec.loader.exec_module(restore_drill)


class FakeRunner:
    def __init__(self, **overrides):
        self.calls = []
        self.overrides = overrides
        self._counts = list(overrides.get("counts", []))
        self._ls = overrides.get(
            "ls_out",
            "nexus__20261218_033417.dump\nnexus__20261219_033826.dump\n"
            "nexus__20261217_034027.dump\n",
        )

    def _proc(self, cmd, rc=0, out="", err=""):
        return __import__("subprocess").CompletedProcess(cmd, rc, out, err)

    def __call__(self, cmd, *, env=None, timeout=None, stdout=None):
        self.calls.append(list(cmd))
        name = cmd[0]
        if name == "ssh":
            remote = cmd[-1]
            if "ls -1 nexus__*.dump" in remote:
                rc = self.overrides.get("ls_rc", 0)
                return self._proc(cmd, rc, "" if rc else self._ls, "" if not rc else "ssh: no dir")
            if remote.startswith("cat "):
                rc = self.overrides.get("cat_rc", 0)
                if rc:
                    return self._proc(cmd, rc, "", "ssh cat failed")
                if stdout is not None:
                    stdout.write(b"FAKEDUMP")
                    return self._proc(cmd, 0)
                return self._proc(cmd, 0, "FAKEDUMP")
            raise AssertionError(f"unexpected ssh command: {cmd}")
        if name == "pg_restore":
            if "--list" in cmd:
                rc = self.overrides.get("list_rc", 0)
                return self._proc(cmd, rc, "", "" if not rc else "bad archive")
            rc = self.overrides.get("restore_rc", 0)
            return self._proc(cmd, rc, "", "" if not rc else "restore failed")
        if name == "psql":
            sql = cmd[-1]
            if "FROM pg_database" in sql:
                return self._proc(cmd, 0, self.overrides.get("exists_out", ""))
            if "pg_get_function_identity_arguments" in sql:
                keys = self.overrides.get(
                    "catalog_keys", list(restore_drill.V240_OBJECT_KEYS)
                )
                return self._proc(cmd, 0, "\n".join(keys) + "\n")
            if "work_request_recovery_sweep" in sql:
                rc = self.overrides.get("probe_rc", 0)
                return self._proc(
                    cmd, rc, "" if rc else "1", "" if not rc else "sweep failed"
                )
            if "FROM resolution.work_request_recovery_event;" in sql:
                val = self._counts.pop(0) if self._counts else "17"
                return self._proc(cmd, 0, val + "\n")
            if "FROM resolution.work_request_inflight_status" in sql:
                return self._proc(cmd, 0, self.overrides.get("views_out", "17|14|8") + "\n")
            raise AssertionError(f"unexpected psql sql: {sql}")
        if name == "createdb":
            rc = self.overrides.get("createdb_rc", 0)
            return self._proc(cmd, rc, "", "" if not rc else "createdb failed")
        if name == "dropdb":
            rc = self.overrides.get("dropdb_rc", 0)
            return self._proc(cmd, rc, "", "" if not rc else "dropdb failed")
        if name == sys.executable and "check-migration-ledger.py" in " ".join(cmd):
            rc = self.overrides.get("drift_rc", 0)
            out = self.overrides.get(
                "drift_out",
                "migration ledger check: PASS — 6 ledger row(s) present; "
                "6 migration file(s) replayed with 0 object changes",
            )
            err = self.overrides.get("drift_err", "")
            return self._proc(cmd, rc, out if not rc else "", err if rc else "")
        raise AssertionError(f"unexpected command: {cmd}")

    def has(self, executable: str) -> bool:
        return any(c[0] == executable for c in self.calls)


class RestoreDrillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="restore-drill-test-")
        self.backup = Path(self.tmp.name) / "nexus__20261219_033826.dump"
        self.backup.write_bytes(b"FAKEDUMP")

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, argv, **overrides):
        runner = FakeRunner(**overrides)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = restore_drill.main(argv, runner=runner)
        return rc, runner, out.getvalue(), err.getvalue()

    def base_args(self, *extra):
        return [
            "--backup", str(self.backup),
            "--scratch-db", "restore_drill_test",
            *extra,
        ]

    def test_local_backup_full_pass_creates_restores_checks_and_drops(self):
        rc, runner, out, err = self.run_main(self.base_args())
        self.assertEqual(rc, 0, err)
        self.assertIn("restore-drill: PASS", out)
        self.assertIn("V240 objects OK", out)
        self.assertIn("migration ledger drift check", out)
        self.assertIn("scratch database restore_drill_test dropped", out)
        self.assertFalse(runner.has("ssh"))
        self.assertTrue(runner.has("createdb"))
        self.assertTrue(runner.has("dropdb"))
        drop_i = next(i for i, c in enumerate(runner.calls) if c[0] == "dropdb")
        drift_i = next(
            i for i, c in enumerate(runner.calls)
            if "check-migration-ledger.py" in " ".join(c)
        )
        self.assertLess(drift_i, drop_i)
        self.assertIn("restore_drill_test", runner.calls[drop_i])

    def test_remote_default_selects_latest_backup_and_streams_it(self):
        rc, runner, out, err = self.run_main(
            ["--scratch-db", "restore_drill_test", "--remote-host", "vanadium"]
        )
        self.assertEqual(rc, 0, err)
        ssh_calls = [c for c in runner.calls if c[0] == "ssh"]
        self.assertEqual(len(ssh_calls), 2)
        self.assertIn("ls -1 nexus__*.dump", ssh_calls[0][-1])
        self.assertIn("nexus__20261219_033826.dump", ssh_calls[1][-1])
        self.assertIn("latest backup on vanadium", out)
        self.assertTrue(runner.has("dropdb"))

    def test_missing_v240_object_fails_but_still_runs_drift_and_drops(self):
        keys = [
            k for k in restore_drill.V240_OBJECT_KEYS
            if k != "view|resolution.work_request_registry_health"
        ]
        rc, runner, _, err = self.run_main(self.base_args(), catalog_keys=keys)
        self.assertEqual(rc, 1)
        self.assertIn("view|resolution.work_request_registry_health", err)
        self.assertTrue(
            any("check-migration-ledger.py" in " ".join(c) for c in runner.calls)
        )
        self.assertTrue(runner.has("dropdb"))

    def test_drift_check_failure_fails_and_drops(self):
        rc, runner, _, err = self.run_main(
            self.base_args(),
            drift_rc=1,
            drift_err="MISSING_LEDGER_ROW V235__fixture\nmigration ledger check: FAIL",
        )
        self.assertEqual(rc, 1)
        self.assertIn("MISSING_LEDGER_ROW V235__fixture", err)
        self.assertTrue(runner.has("dropdb"))

    def test_restore_failure_skips_checks_and_drops(self):
        rc, runner, _, err = self.run_main(self.base_args(), restore_rc=1)
        self.assertEqual(rc, 1)
        self.assertIn("pg_restore failed", err)
        self.assertTrue(runner.has("createdb"))
        self.assertTrue(runner.has("dropdb"))
        self.assertFalse(
            any("check-migration-ledger.py" in " ".join(c) for c in runner.calls)
        )

    def test_existing_scratch_database_is_not_reused_or_dropped(self):
        rc, runner, _, err = self.run_main(self.base_args(), exists_out="1\n")
        self.assertEqual(rc, 1)
        self.assertIn("already exists", err)
        self.assertFalse(runner.has("createdb"))
        self.assertFalse(runner.has("dropdb"))
        self.assertFalse(
            any(c[0] == "pg_restore" and "--list" not in c for c in runner.calls)
        )

    def test_invalid_or_production_scratch_name_is_rejected(self):
        for name in ("nexus", "postgres", "Bad-Name", "x" * 64):
            rc, runner, _, err = self.run_main(
                ["--backup", str(self.backup), "--scratch-db", name]
            )
            self.assertEqual(rc, 1, name)
            self.assertIn("invalid scratch database name", err)
            self.assertEqual(runner.calls, [])

    def test_sweep_rollback_count_mismatch_fails_and_drops(self):
        rc, runner, _, err = self.run_main(
            self.base_args(), counts=["17", "18"]
        )
        self.assertEqual(rc, 1)
        self.assertIn("changed recovery_event count after rollback", err)
        self.assertTrue(runner.has("dropdb"))

    def test_sweep_probe_error_fails_and_drops(self):
        rc, runner, _, err = self.run_main(self.base_args(), probe_rc=1)
        self.assertEqual(rc, 1)
        self.assertIn("recovery sweep probe failed", err)
        self.assertTrue(runner.has("dropdb"))

    def test_drop_failure_turns_success_into_failure(self):
        rc, runner, _, err = self.run_main(self.base_args(), dropdb_rc=1)
        self.assertEqual(rc, 1)
        self.assertIn("could not drop scratch database", err)

    def test_helpers_select_latest_and_validate_names(self):
        self.assertEqual(
            restore_drill.select_latest_backup([
                "nexus__20261218_033417.dump",
                "manifest__20261219_033826.txt",
                "nexus__20261219_033826.dump",
                "nexus__garbage.dump",
            ]),
            "nexus__20261219_033826.dump",
        )
        self.assertIsNone(restore_drill.select_latest_backup(["nope"]))
        now = dt.datetime(2026, 12, 19, 21, 7, 11, tzinfo=dt.timezone.utc)
        name = restore_drill.default_scratch_name(now, 1234)
        self.assertEqual(name, "restore_drill_20261219_210711_1234")
        self.assertTrue(restore_drill.valid_scratch_name(name))
        self.assertFalse(restore_drill.valid_scratch_name("nexus"))


if __name__ == "__main__":
    unittest.main()
