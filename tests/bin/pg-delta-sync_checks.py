#!/usr/bin/env python3
"""Hermetic unit tests for bin/pg-delta-sync.py.

No real PostgreSQL or Docker connection is used; PsqlRunner is mocked in-process.
Verifies:
  - Catalog-driven classification into all 5 classes (uuid-append,
    uuid-plus-identity, uuid-mutable, int-sequence, excluded)
  - Omission of GENERATED ALWAYS AS IDENTITY and STORED generated columns
  - Topological FK ordering (parents before children)
  - Bundle SHA-256 integrity verification (accepts valid, refuses tampered)
  - Schema parity gate (refuses mismatch unless --allow-schema-drift)
  - Dry-run vs apply SQL generation (cascade.events omits sequence_number,
    tackle.role_leases expires stale ACTIVE leases, blocks live ACTIVE lease
    conflicts, SCD4 _history closes older open recorded_until_dt, partial
    unique index predicates are disambiguated)
  - Non-PK unique index collision & int-sequence fail-closed blocking

Usage:
    python3 tests/bin/pg-delta-sync_checks.py
    python3 tests/run_all.py bin
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from typing import Any, Dict, List

NEXUS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MOD_PATH = os.path.join(NEXUS_ROOT, "bin", "pg-delta-sync.py")

spec = importlib.util.spec_from_file_location("pg_delta_sync", MOD_PATH)
mod = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(mod)


class FakeRunner:
    """In-memory stub for PsqlRunner."""

    def __init__(
        self,
        catalog: List[Dict[str, Any]],
        fingerprint: Dict[str, Any],
        preflight_by_fqn: Dict[str, Dict[str, Any]],
        applied_rows: List[Dict[str, Any]] | None = None,
    ):
        self.catalog = catalog
        self.fingerprint = fingerprint
        self.preflight_by_fqn = preflight_by_fqn
        self.applied_rows = applied_rows or []
        self.executed_sql: List[str] = []

    def query_json(self, sql: str) -> Any:
        self.executed_sql.append(sql)
        if "FROM pg_class c" in sql and "base_tables" in sql:
            return self.catalog
        if "current_setting('server_version')" in sql:
            return {"server_version": "17.12", "wal_level": "replica", "database": "nexus"}
        if "schema_version|migration_ledger|flyway_schema_history" in sql:
            return []
        for fqn, pf in self.preflight_by_fqn.items():
            sch, tbl = fqn.split(".", 1)
            if f'"{sch}"."{tbl}"' in sql and "would_insert" in sql:
                return dict(pf)
        return []

    def exec_sql(self, sql: str) -> str:
        self.executed_sql.append(sql)
        return json.dumps(self.applied_rows)


def _sample_catalog() -> List[Dict[str, Any]]:
    return [
        {
            "schema": "cascade",
            "table": "events",
            "fqn": "cascade.events",
            "columns": [
                {"name": "event_id", "type": "uuid", "not_null": True, "identity": "", "generated": ""},
                {"name": "event_type", "type": "text", "not_null": True, "identity": "", "generated": ""},
                {"name": "event_timestamp", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
                {"name": "sequence_number", "type": "bigint", "not_null": True, "identity": "a", "generated": ""},
            ],
            "pk_cols": ["event_id"],
            "pk_types": ["uuid"],
            "unique_indexes": [],
            "triggers": [],
            "parent_tables": [],
        },
        {
            "schema": "tackle",
            "table": "role_leases",
            "fqn": "tackle.role_leases",
            "columns": [
                {"name": "id", "type": "uuid", "not_null": True, "identity": "", "generated": ""},
                {"name": "role", "type": "text", "not_null": True, "identity": "", "generated": ""},
                {"name": "channel", "type": "text", "not_null": True, "identity": "", "generated": ""},
                {"name": "status", "type": "text", "not_null": True, "identity": "", "generated": ""},
                {"name": "expires_at", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
                {"name": "updated_at", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
            ],
            "pk_cols": ["id"],
            "pk_types": ["uuid"],
            "unique_indexes": [
                {
                    "name": "idx_role_leases_active_per_role_channel",
                    "partial": True,
                    "predicate": "status = 'ACTIVE'::text",
                    "cols": ["role", "channel"],
                }
            ],
            "triggers": [],
            "parent_tables": [],
        },
        {
            "schema": "nebula",
            "table": "agent_records_history",
            "fqn": "nebula.agent_records_history",
            "columns": [
                {"name": "id", "type": "uuid", "not_null": True, "identity": "", "generated": ""},
                {"name": "title", "type": "text", "not_null": True, "identity": "", "generated": ""},
                {"name": "created_at", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
                {"name": "recorded_on_dt", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
                {"name": "recorded_until_dt", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
            ],
            "pk_cols": ["id", "recorded_on_dt"],
            "pk_types": ["uuid", "timestamp with time zone"],
            "unique_indexes": [],
            "triggers": ["trg_arh_audit_ins"],
            "parent_tables": ["nebula.systems_history"],
        },
        {
            "schema": "nebula",
            "table": "harvests_history",
            "fqn": "nebula.harvests_history",
            "columns": [
                {"name": "id", "type": "uuid", "not_null": True, "identity": "", "generated": ""},
                {"name": "recorded_on_dt", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
                {"name": "recorded_until_dt", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
                {"name": "stats_turns", "type": "integer", "not_null": False, "identity": "", "generated": "s"},
            ],
            "pk_cols": ["id", "recorded_on_dt"],
            "pk_types": ["uuid", "timestamp with time zone"],
            "unique_indexes": [],
            "triggers": [],
            "parent_tables": [],
        },
        {
            "schema": "nebula",
            "table": "blueprints_history",
            "fqn": "nebula.blueprints_history",
            "columns": [
                {"name": "id", "type": "uuid", "not_null": True, "identity": "", "generated": ""},
                {"name": "plan_number", "type": "text", "not_null": False, "identity": "", "generated": ""},
                {"name": "recorded_on_dt", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
                {"name": "recorded_until_dt", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
                {"name": "valid_until", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
            ],
            "pk_cols": ["id"],
            "pk_types": ["uuid"],
            "unique_indexes": [
                {
                    "name": "uq_blueprints_plan_number_active",
                    "partial": True,
                    "predicate": "(plan_number IS NOT NULL) AND (valid_until = '9999-12-31 00:00:00+00'::timestamptz)",
                    "cols": ["plan_number"],
                }
            ],
            "triggers": [],
            "parent_tables": [],
        },
        {
            "schema": "kernel",
            "table": "transition_event",
            "fqn": "kernel.transition_event",
            "columns": [
                {"name": "id", "type": "bigint", "not_null": True, "identity": "", "generated": ""},
                {"name": "created_at", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
            ],
            "pk_cols": ["id"],
            "pk_types": ["bigint"],
            "unique_indexes": [],
            "triggers": [],
            "parent_tables": [],
        },
        {
            "schema": "conduit",
            "table": "bridge_checkpoint",
            "fqn": "conduit.bridge_checkpoint",
            "columns": [
                {"name": "id", "type": "integer", "not_null": True, "identity": "", "generated": ""},
                {"name": "updated_at", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
            ],
            "pk_cols": ["id"],
            "pk_types": ["integer"],
            "unique_indexes": [],
            "triggers": [],
            "parent_tables": [],
        },
        {
            "schema": "execution",
            "table": "receipts",
            "fqn": "execution.receipts",
            "columns": [
                {"name": "id", "type": "uuid", "not_null": True, "identity": "", "generated": ""},
                {"name": "updated_at", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
            ],
            "pk_cols": ["id"],
            "pk_types": ["uuid"],
            "unique_indexes": [],
            "triggers": ["trg_receipts_immutable"],
            "parent_tables": [],
        },
    ]


def _make_bundle(tables: List[Dict[str, Any]], fp_sha: str | None = None) -> Dict[str, Any]:
    fp = {"ledgers": {}, "sha256": fp_sha or mod.canonical_sha256({})}
    payload = {
        "bundle_format": mod.BUNDLE_FORMAT,
        "exported_at": "2026-12-23T15:00:00Z",
        "exported_from_host": "iridium",
        "since": "2026-12-19T07:00:00Z",
        "source": {"server_version": "17.12"},
        "schema_fingerprint": fp,
        "tables": tables,
        "skipped_tables": [],
    }
    return {**payload, "content_sha256": mod.canonical_sha256(payload)}


def run():
    passed = failed = skipped = 0

    def check(name: str, fn):
        nonlocal passed, failed
        try:
            fn()
            print(f"  [PASS] {name}")
            passed += 1
        except Exception as e:
            print(f"  [FAIL] {name}: {e}")
            failed += 1

    cat = {m["fqn"]: m for m in _sample_catalog()}

    def test_classification():
        c_ev = mod.classify_table(cat["cascade.events"])
        assert c_ev["merge_class"] == "uuid-plus-identity", c_ev
        assert "sequence_number" in c_ev["omitted_cols"]
        assert "sequence_number" not in c_ev["writable_cols"]

        c_rl = mod.classify_table(cat["tackle.role_leases"])
        assert c_rl["merge_class"] == "uuid-mutable", c_rl
        assert c_rl["lww_col"] == "updated_at"
        assert all(ts["name"] != "expires_at" for ts in c_rl["write_ts_cols"])

        c_arh = mod.classify_table(cat["nebula.agent_records_history"])
        assert c_arh["merge_class"] == "uuid-append"
        assert c_arh["is_scd4"] is True

        c_hh = mod.classify_table(cat["nebula.harvests_history"])
        assert "stats_turns" in c_hh["omitted_cols"]
        assert "stats_turns" not in c_hh["writable_cols"]

        c_kt = mod.classify_table(cat["kernel.transition_event"])
        assert c_kt["merge_class"] == "int-sequence"

        c_bc = mod.classify_table(cat["conduit.bridge_checkpoint"])
        assert c_bc["merge_class"] == "excluded"

        c_ex = mod.classify_table(cat["execution.receipts"])
        assert c_ex["merge_class"] == "uuid-append"  # immutable trigger overrides updated_at

    def test_toposort():
        items = [
            {"fqn": "nebula.child", "parent_tables": ["nebula.parent"]},
            {"fqn": "nebula.grandchild", "parent_tables": ["nebula.child"]},
            {"fqn": "nebula.parent", "parent_tables": []},
        ]
        ordered = [t["fqn"] for t in mod.toposort_tables(items)]
        assert ordered == ["nebula.parent", "nebula.child", "nebula.grandchild"], ordered

    def test_bundle_checksum():
        b = _make_bundle([])
        ok, _ = mod.verify_bundle_checksum(b)
        assert ok
        b["since"] = "2020-01-01T00:00:00Z"
        ok2, reason = mod.verify_bundle_checksum(b)
        assert not ok2 and "mismatch" in reason

    def test_apply_sql_shapes():
        ev_tbl = {**mod.classify_table(cat["cascade.events"]), "rows": [{"event_id": "11111111-1111-1111-1111-111111111111", "event_type": "role.granted", "event_timestamp": "2026-12-23T15:00:00Z"}]}
        sql_ev = mod.build_table_apply_sql(ev_tbl)
        assert '"sequence_number"' not in sql_ev
        assert "ON CONFLICT (\"event_id\") DO NOTHING" in sql_ev

        rl_tbl = {**mod.classify_table(cat["tackle.role_leases"]), "rows": [{"id": "22222222-2222-2222-2222-222222222222", "role": "architect", "channel": "interactive", "status": "ACTIVE", "expires_at": "2026-12-23T19:00:00Z", "updated_at": "2026-12-23T15:00:00Z"}]}
        sql_rl = mod.build_table_apply_sql(rl_tbl, expire_stale_leases=True)
        assert "SET status = 'EXPIRED'" in sql_rl
        assert "DO UPDATE SET" in sql_rl
        assert "EXCLUDED.\"updated_at\" > \"tackle\".\"role_leases\".\"updated_at\"" in sql_rl

        arh_tbl = {**mod.classify_table(cat["nebula.agent_records_history"]), "rows": [{"id": "33333333-3333-3333-3333-333333333333", "title": "t", "created_at": "2026-12-23T15:00:00Z", "recorded_on_dt": "2026-12-23T15:00:00Z", "recorded_until_dt": "9999-12-31T23:59:59+00:00"}]}
        sql_arh = mod.build_table_apply_sql(arh_tbl)
        assert "SET recorded_until_dt = s.recorded_on_dt" in sql_arh
        assert "ON CONFLICT (\"id\", \"recorded_on_dt\") DO NOTHING" in sql_arh

    def test_partial_unique_preflight_disambiguation():
        bp_tbl = {**mod.classify_table(cat["nebula.blueprints_history"]), "rows": [{"id": "44444444-4444-4444-4444-444444444444", "plan_number": "P-999", "recorded_on_dt": "2026-12-23T15:00:00Z", "recorded_until_dt": "9999-12-31T23:59:59+00:00", "valid_until": "9999-12-31T00:00:00+00:00"}]}
        sql = mod.build_table_preflight_sql(bp_tbl)
        assert "(SELECT * FROM src WHERE (" in sql
        assert '(SELECT * FROM "nebula"."blueprints_history" WHERE (' in sql

    def test_merge_blocks_on_schema_drift():
        ev_tbl = {**mod.classify_table(cat["cascade.events"]), "rows": [{"event_id": "11111111-1111-1111-1111-111111111111"}]}
        bundle = _make_bundle([ev_tbl], fp_sha="deadbeef" * 8)
        runner = FakeRunner(
            catalog=_sample_catalog(),
            fingerprint={"ledgers": {}, "sha256": mod.canonical_sha256({})},
            preflight_by_fqn={"cascade.events": {"incoming": 1, "would_insert": 1, "would_update": 0, "would_skip": 0, "unique_index_checks": []}},
        )
        rc, rep = mod.merge_bundle(runner, bundle, apply=True, allow_schema_drift=False)
        assert rc == 1 and rep["status"] == "blocked"
        assert any("schema fingerprint mismatch" in b for b in rep["blockers"])
        assert not any("BEGIN;" in s for s in runner.executed_sql)

    def test_merge_blocks_on_live_lease_and_unique_collision():
        rl_tbl = {**mod.classify_table(cat["tackle.role_leases"]), "rows": [{"id": "22222222-2222-2222-2222-222222222222"}]}
        bp_tbl = {**mod.classify_table(cat["nebula.blueprints_history"]), "rows": [{"id": "44444444-4444-4444-4444-444444444444"}]}
        bundle = _make_bundle([rl_tbl, bp_tbl])
        runner = FakeRunner(
            catalog=_sample_catalog(),
            fingerprint={"ledgers": {}, "sha256": mod.canonical_sha256({})},
            preflight_by_fqn={
                "tackle.role_leases": {"incoming": 1, "would_insert": 1, "would_update": 0, "would_skip": 0, "active_lease_live_conflicts": 1, "active_lease_stale_conflicts": 0, "unique_index_checks": []},
                "nebula.blueprints_history": {"incoming": 1, "would_insert": 1, "would_update": 0, "would_skip": 0, "unique_index_checks": [{"index": "uq_blueprints_plan_number_active", "conflicts": 1}]},
            },
        )
        rc, rep = mod.merge_bundle(runner, bundle, apply=True)
        assert rc == 1 and rep["status"] == "blocked"
        assert len(rep["blockers"]) == 2

    def test_merge_dry_run_rehearse_and_apply():
        ev_tbl = {**mod.classify_table(cat["cascade.events"]), "rows": [{"event_id": "11111111-1111-1111-1111-111111111111", "event_type": "role.granted", "event_timestamp": "2026-12-23T15:00:00Z"}]}
        bundle = _make_bundle([ev_tbl])
        runner = FakeRunner(
            catalog=_sample_catalog(),
            fingerprint={"ledgers": {}, "sha256": mod.canonical_sha256({})},
            preflight_by_fqn={"cascade.events": {"incoming": 1, "would_insert": 1, "would_update": 0, "would_skip": 0, "unique_index_checks": []}},
            applied_rows=[{"fqn": "cascade.events", "incoming": 1, "inserted": 1, "updated": 0, "skipped": 0}],
        )
        rc_dry, rep_dry = mod.merge_bundle(runner, bundle, apply=False, rehearse=False)
        assert rc_dry == 0 and rep_dry["status"] == "dry-run-ok"
        assert not any("BEGIN;" in s for s in runner.executed_sql)

        rc_reh, rep_reh = mod.merge_bundle(runner, bundle, apply=False, rehearse=True)
        assert rc_reh == 0 and rep_reh["status"] == "rehearse-ok"
        assert any("BEGIN;" in s and "ROLLBACK;" in s and "COMMIT;" not in s for s in runner.executed_sql)
        assert rep_reh["rehearsed"][0]["inserted"] == 1

        rc_app, rep_app = mod.merge_bundle(runner, bundle, apply=True, rehearse=False)
        assert rc_app == 0 and rep_app["status"] == "applied"
        assert any("BEGIN;" in s and "COMMIT;" in s for s in runner.executed_sql)
        assert rep_app["applied"][0]["inserted"] == 1

    def test_non_write_ts_until_excluded():
        rp = {
            "schema": "nebula",
            "table": "runtime_posture",
            "fqn": "nebula.runtime_posture",
            "columns": [
                {"name": "id", "type": "uuid", "not_null": True, "identity": "", "generated": ""},
                {"name": "checked_at", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
                {"name": "recorded_at", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
                {"name": "recorded_until", "type": "timestamp with time zone", "not_null": True, "identity": "", "generated": ""},
            ],
            "pk_cols": ["id"],
            "pk_types": ["uuid"],
            "unique_indexes": [],
            "triggers": [],
            "parent_tables": [],
        }
        c = mod.classify_table(rp)
        ts_names = [t["name"] for t in c["write_ts_cols"]]
        assert "recorded_until" not in ts_names, ts_names
        assert "checked_at" in ts_names and "recorded_at" in ts_names

    check("catalog classification & omitted columns", test_classification)
    check("FK topological sort", test_toposort)
    check("bundle SHA-256 verification", test_bundle_checksum)
    check("apply SQL shapes (identity, role_leases, SCD4)", test_apply_sql_shapes)
    check("partial unique index predicate disambiguation", test_partial_unique_preflight_disambiguation)
    check("merge blocks on schema parity drift", test_merge_blocks_on_schema_drift)
    check("merge blocks on live lease & unique index collisions", test_merge_blocks_on_live_lease_and_unique_collision)
    check("merge dry-run, rehearse (ROLLBACK), and apply (COMMIT)", test_merge_dry_run_rehearse_and_apply)
    check("recorded_until excluded from write timestamps", test_non_write_ts_until_excluded)

    return passed, failed, skipped


if __name__ == "__main__":
    p, f, s = run()
    print(f"\npg-delta-sync_checks: {p} passed, {f} failed, {s} skipped")
    sys.exit(1 if f else 0)
