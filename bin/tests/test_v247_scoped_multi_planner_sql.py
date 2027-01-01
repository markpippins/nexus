#!/usr/bin/env python3
"""Hermetic static & ledger-replay invariants for V247 scoped multi-planner DDL.

Pins Track 2 (V247) invariants without requiring a live PostgreSQL connection:
  - Single balanced transaction (BEGIN; ... COMMIT;) with lock/statement timeouts
  - Transactional-replay safe (no CREATE INDEX CONCURRENTLY; clean through
    bin/check-migration-ledger.py's strip_transaction_control)
  - Zero seed rows into tackle.* or nebula.*
  - tackle.role_leases adds scope (NOT NULL DEFAULT 'default' + non-empty CHECK)
    and holder_session_id, replaces ACTIVE unique indexes with
    idx_role_leases_active_per_role_channel_scope ON (role, channel, scope),
    and extends role_leases_channel_check with 'workrequest'
  - nebula.role_inbox_pointers adds scope (NOT NULL DEFAULT 'default') and
    replaces PK with PRIMARY KEY (role, scope)
  - nebula.coordination_checkpoints adds scope (NOT NULL DEFAULT 'default') and
    replaces PK with PRIMARY KEY (role, scope, item_kind)
  - nebula.v_coordination_blackboard pins cp.scope = 'default' to avoid fan-out
    for existing unscoped consumers while preserving the 9-column signature
  - Self-registers ('sql', 'V247__scoped_multi_planner_leases_and_watermarks')
    in resolution.migration_ledger
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
V247_PATH = REPO_ROOT / "sql" / "V247__scoped_multi_planner_leases_and_watermarks.sql"
CHECK_LEDGER_PATH = REPO_ROOT / "bin" / "check-migration-ledger.py"


def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestV247ScopedMultiPlannerSql(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sql = V247_PATH.read_text(encoding="utf-8")
        cls.ledger_mod = _load_module("check_migration_ledger", CHECK_LEDGER_PATH)

    def test_single_balanced_transaction_with_timeouts(self) -> None:
        stripped_dollars = re.sub(r"\$(\w*)\$.*?\$\1\$", " ", self.sql, flags=re.DOTALL)
        begins = re.findall(r"^\s*BEGIN\s*;\s*$", stripped_dollars, flags=re.MULTILINE | re.IGNORECASE)
        commits = re.findall(r"^\s*COMMIT\s*;\s*$", stripped_dollars, flags=re.MULTILINE | re.IGNORECASE)
        self.assertEqual(len(begins), 1, "V247 must open exactly one top-level BEGIN;")
        self.assertEqual(len(commits), 1, "V247 must close exactly one top-level COMMIT;")
        self.assertIn("SET LOCAL lock_timeout = '5s';", self.sql)
        self.assertIn("SET LOCAL statement_timeout = '60s';", self.sql)

    def test_no_concurrent_index_and_zero_seed_rows(self) -> None:
        uncommented = re.sub(r"--[^\n]*", "", self.sql)
        self.assertNotRegex(
            uncommented,
            re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY", re.IGNORECASE),
        )
        self.assertNotRegex(
            uncommented,
            re.compile(r"INSERT\s+INTO\s+(?:tackle|nebula)\.", re.IGNORECASE),
        )

    def test_every_tackle_bootstrap_uses_the_same_scoped_lease_ddl(self) -> None:
        source = (REPO_ROOT / "typescript/tackle-seeds/canonical-shape.ts").read_text()
        vendor = REPO_ROOT / "moleculer/tackle/vendor/tackle-seeds/canonical-shape.ts"
        self.assertEqual(source, vendor.read_text())
        ddl = source.split("export const ROLE_LEASE_STARTUP_SQL = ", 1)[1]
        self.assertIn("ON tackle.role_leases (role, channel, scope) WHERE status = 'ACTIVE'", ddl)
        self.assertIn("ON tackle.role_leases (role, channel) WHERE status = 'ACTIVE'", ddl)
        self.assertIn("i.indisunique AND i.indisvalid AND i.indisready", ddl)
        self.assertLess(ddl.index("RAISE EXCEPTION"), ddl.index("DROP INDEX"))
        for adapter in (
            "typescript/tackle-srv/src/db.ts",
            "typescript/tackle-mcp/src/db.ts",
            "moleculer/tackle/services/db.ts",
        ):
            with self.subTest(adapter=adapter):
                body = (REPO_ROOT / adapter).read_text()
                self.assertEqual(body.count("await exec(ROLE_LEASE_STARTUP_SQL)"), 1)
                self.assertNotIn("idx_role_leases_active_per_role", body)

    def test_role_leases_scope_session_index_and_workrequest_channel(self) -> None:
        self.assertRegex(
            self.sql,
            re.compile(
                r"ALTER\s+TABLE\s+tackle\.role_leases\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+scope\s+text\s+NOT\s+NULL\s+DEFAULT\s+'default'",
                re.IGNORECASE,
            ),
        )
        self.assertRegex(
            self.sql,
            re.compile(
                r"ALTER\s+TABLE\s+tackle\.role_leases\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+holder_session_id\s+text",
                re.IGNORECASE,
            ),
        )
        self.assertIn("CHECK (length(btrim(scope)) > 0)", self.sql)
        self.assertIn("DROP INDEX IF EXISTS tackle.idx_role_leases_active_per_role;", self.sql)
        self.assertIn("DROP INDEX IF EXISTS tackle.idx_role_leases_active_per_role_channel;", self.sql)
        self.assertRegex(
            self.sql,
            re.compile(
                r"CREATE\s+UNIQUE\s+INDEX\s+IF\s+NOT\s+EXISTS\s+idx_role_leases_active_per_role_channel_scope\s+"
                r"ON\s+tackle\.role_leases\s+\(role,\s*channel,\s*scope\)\s+"
                r"WHERE\s+\(status\s*=\s*'ACTIVE'\)",
                re.IGNORECASE,
            ),
        )
        for ch in ("'interactive'", "'opencode'", "'ollama'", "'ui-fleet'", "'workrequest'", "'unknown'"):
            self.assertIn(ch, self.sql)

    def test_inbox_pointers_and_checkpoints_composite_pks(self) -> None:
        self.assertRegex(
            self.sql,
            re.compile(
                r"ALTER\s+TABLE\s+nebula\.role_inbox_pointers\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+scope\s+text\s+NOT\s+NULL\s+DEFAULT\s+'default'",
                re.IGNORECASE,
            ),
        )
        self.assertIn("ADD CONSTRAINT role_inbox_pointers_pkey PRIMARY KEY (role, scope)", self.sql)
        self.assertRegex(
            self.sql,
            re.compile(
                r"ALTER\s+TABLE\s+nebula\.coordination_checkpoints\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+scope\s+text\s+NOT\s+NULL\s+DEFAULT\s+'default'",
                re.IGNORECASE,
            ),
        )
        self.assertIn("ADD CONSTRAINT coordination_checkpoints_pk PRIMARY KEY (role, scope, item_kind)", self.sql)

    def test_blackboard_view_pins_default_scope_without_fanout(self) -> None:
        m = re.search(
            r"CREATE OR REPLACE VIEW nebula\.v_coordination_blackboard AS([\s\S]*?);",
            self.sql,
        )
        self.assertIsNotNone(m)
        view_sql = m.group(1)
        self.assertIn("cp.scope = 'default'", view_sql)
        # Must appear in both the inbox LEFT JOIN and the checkpoint branch.
        self.assertGreaterEqual(view_sql.count("cp.scope = 'default'"), 2)

    def test_ledger_checker_discovery_and_replay_strip(self) -> None:
        files = self.ledger_mod.migration_files(REPO_ROOT / "sql", min_version=235)
        self.assertIn(V247_PATH, files)
        replayed = self.ledger_mod.strip_transaction_control(self.sql)
        self.assertNotRegex(replayed, re.compile(r"^\s*BEGIN\s*;\s*$", re.MULTILINE))
        self.assertNotRegex(replayed, re.compile(r"^\s*COMMIT\s*;\s*$", re.MULTILINE))
        self.assertIn("RAISE EXCEPTION", replayed)
        self.assertIn("'V247__scoped_multi_planner_leases_and_watermarks'", self.sql)


if __name__ == "__main__":
    unittest.main()
