#!/usr/bin/env python3
"""Hermetic static & ledger-replay invariants for V246 deploy control plane.

Pins the reconciled Plan #8261681 Slice 1 Part A invariants without requiring
a live PostgreSQL connection:
  - Single transaction (BEGIN; ... COMMIT;) with lock/statement timeouts
  - Transactional-replay safe (no CREATE INDEX CONCURRENTLY; clean through
    bin/check-migration-ledger.py's strip_transaction_control)
  - Zero seed rows into deploy.* tables
  - uq_releases_single_active uses ((true)) WHERE state IN ('approved', 'running')
  - deploy.service_specs carries no host column
  - deploy.receipts has UNIQUE (release_id, host, service, attempt) and
    trg_receipts_append_only (BEFORE UPDATE OR DELETE)
  - deploy.v_fleet_release_status only references terrain.* columns verified
    present in sql/ci-bootstrap/nexus-ci-bootstrap.sql
  - Self-registers ('sql', 'V246__deploy_release_control_plane') in
    resolution.migration_ledger
  - nebula-srv and moleculer/nebula fleet-release.ts remain byte-identical
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
V246_PATH = REPO_ROOT / "sql" / "V246__deploy_release_control_plane.sql"
CHECK_LEDGER_PATH = REPO_ROOT / "bin" / "check-migration-ledger.py"
NEBULA_FLEET = REPO_ROOT / "typescript" / "nebula-srv" / "src" / "fleet-release.ts"
MOLECULER_FLEET = REPO_ROOT / "moleculer" / "nebula" / "src" / "fleet-release.ts"


def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestV246DeployControlPlane(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sql = V246_PATH.read_text(encoding="utf-8")
        cls.ledger_mod = _load_module("check_migration_ledger", CHECK_LEDGER_PATH)

    def test_single_balanced_transaction_with_timeouts(self) -> None:
        stripped_dollars = re.sub(r"\$(\w*)\$.*?\$\1\$", " ", self.sql, flags=re.DOTALL)
        begins = re.findall(r"^\s*BEGIN\s*;\s*$", stripped_dollars, flags=re.MULTILINE | re.IGNORECASE)
        commits = re.findall(r"^\s*COMMIT\s*;\s*$", stripped_dollars, flags=re.MULTILINE | re.IGNORECASE)
        self.assertEqual(len(begins), 1, "V246 must open exactly one top-level BEGIN;")
        self.assertEqual(len(commits), 1, "V246 must close exactly one top-level COMMIT;")
        self.assertIn("SET LOCAL lock_timeout = '5s';", self.sql)
        self.assertIn("SET LOCAL statement_timeout = '60s';", self.sql)

    def test_no_concurrent_index_and_zero_seed_rows(self) -> None:
        uncommented = re.sub(r"--[^\n]*", "", self.sql)
        self.assertNotRegex(uncommented, re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY", re.IGNORECASE))
        self.assertNotRegex(uncommented, re.compile(r"INSERT\s+INTO\s+deploy\.", re.IGNORECASE))

    def test_single_active_release_index_uses_true_not_state(self) -> None:
        self.assertRegex(
            self.sql,
            re.compile(
                r"CREATE\s+UNIQUE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+uq_releases_single_active\s+"
                r"ON\s+deploy\.releases\s+\(\(true\)\)\s+"
                r"WHERE\s+state\s+IN\s+\('approved',\s*'running'\)",
                re.IGNORECASE,
            ),
        )
        self.assertNotIn("ON deploy.releases ((state))", self.sql)

    def test_service_specs_has_no_host_column(self) -> None:
        m = re.search(
            r"CREATE TABLE IF NOT EXISTS deploy\.service_specs\s*\(([\s\S]*?)\);",
            self.sql,
        )
        self.assertIsNotNone(m)
        body = m.group(1)
        col_names = [
            line.strip().split()[0].lower()
            for line in body.splitlines()
            if line.strip() and not line.strip().startswith("--") and not line.strip().upper().startswith("CONSTRAINT")
        ]
        self.assertNotIn("host", col_names)
        self.assertNotIn("hostname", col_names)

    def test_receipts_append_only_and_attempt_key(self) -> None:
        self.assertIn("UNIQUE (release_id, host, service, attempt)", self.sql)
        self.assertIn("trg_receipts_append_only", self.sql)
        self.assertIn("BEFORE UPDATE OR DELETE ON deploy.receipts", self.sql)

    def test_view_uses_only_bootstrap_verified_terrain_columns(self) -> None:
        # sql/ci-bootstrap/nexus-ci-bootstrap.sql does not carry V189's asset_id
        # on terrain.servers / terrain.service_endpoints; keep the view free of it.
        m = re.search(r"CREATE OR REPLACE VIEW deploy\.v_fleet_release_status AS([\s\S]*?);", self.sql)
        self.assertIsNotNone(m)
        view_sql = m.group(1)
        self.assertNotIn("asset_id", view_sql)
        self.assertIn("ts.active_flag IS TRUE", view_sql)
        self.assertIn("terrain.service_endpoints", view_sql)
        for status in ("'current'", "'unverified'", "'merged_not_approved'", "'drifted'"):
            self.assertIn(status, view_sql)

    def test_ledger_checker_discovery_and_replay_strip(self) -> None:
        files = self.ledger_mod.migration_files(REPO_ROOT / "sql", min_version=235)
        self.assertIn(V246_PATH, files)
        replayed = self.ledger_mod.strip_transaction_control(self.sql)
        self.assertNotRegex(replayed, re.compile(r"^\s*BEGIN\s*;\s*$", re.MULTILINE))
        self.assertNotRegex(replayed, re.compile(r"^\s*COMMIT\s*;\s*$", re.MULTILINE))
        # Dollar-quoted function BEGIN must remain intact after stripping.
        self.assertIn("RAISE EXCEPTION", replayed)
        self.assertIn("'V246__deploy_release_control_plane'", self.sql)

    def test_nebula_and_moleculer_fleet_module_parity(self) -> None:
        self.assertEqual(
            NEBULA_FLEET.read_text(encoding="utf-8"),
            MOLECULER_FLEET.read_text(encoding="utf-8"),
            "typescript/nebula-srv/src/fleet-release.ts and moleculer/nebula/src/fleet-release.ts must stay byte-identical",
        )


if __name__ == "__main__":
    unittest.main()
