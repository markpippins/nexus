#!/usr/bin/env python3
"""Guards for V225 — probe receipts do not drive plan status (plan 8261676).

Pinned promises:

  AC1  A receipt that declares `payload.metadata.probe` true is skipped when the
       live plan status is resolved, so a probe BLOCK issued after a real
       REVIEW_PASS leaves the plan `completed` and produces no drift.
  AC2  A real (non-probe) block still wins and still produces drift — the fix is
       narrow and does not mute the lifecycle.
  AC3  A plan whose only receipt is a probe derives NO status (NULL, no drift),
       so a probe can never invent `blocked`.
  AC4  Probe receipts stay in `resolution.receipt`; nothing is deleted or
       rewritten. The migration contains no in-place `blueprint_status` write.
  AC5  The reconciler keeps one filter point: it reads the view and does not
       query `resolution.receipt` itself.
  AC6  Re-applying V225 is idempotent.

The DB half runs against a throwaway PostgreSQL database, never live.

topology-inventory: ignore-file — this file's SQL fixtures are test data, not
producers, and must not appear in the inventory it guards.

DB tier: bin/tests-ci-manifest.json -> tiers.db
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from host_tool_guard import skip_unless_host_tools  # noqa: E402

pytestmark = skip_unless_host_tools(
    "createdb", "dropdb", "psql", doing="these tests create a throwaway database"
)

V223 = REPO_ROOT / "sql" / "V223__plan_status_live_and_setter.sql"
V224 = REPO_ROOT / "sql" / "V224__plan_status_drift_newer_fact.sql"
V225 = REPO_ROOT / "sql" / "V225__plan_status_ignore_probe_receipts.sql"
RECONCILER = REPO_ROOT / "bin" / "reconcile-blueprint-status.py"

ENV = {
    **os.environ,
    "PGHOST": os.environ.get("PGHOST", "localhost"),
    "PGPORT": os.environ.get("PGPORT", "5432"),
    "PGUSER": os.environ.get("PGUSER", "pguser"),
}
PSQL = ("psql", "-w", "-q", "-v", "ON_ERROR_STOP=1")

# The 8261650 shape: approved, then a probe block issued later.
PLAN_PROBE_AFTER_PASS = "8269101"
# A real block must still block.
PLAN_REAL_BLOCK = "8269102"
# Only a probe ever arrived.
PLAN_PROBE_ONLY = "8269103"
# Probe flag written as a string, in upper case.
PLAN_PROBE_STRING = "8269104"

SKELETON = f"""
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE SCHEMA nebula;
CREATE SCHEMA resolution;

CREATE TABLE nebula.blueprints_history (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    plan_number        text,
    title              text NOT NULL,
    payload            jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    blueprint_status   text NOT NULL DEFAULT 'draft'
        CHECK (blueprint_status IN
            ('draft','pending','approved','work_requested','completed','blocked','archived')),
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    valid_from         timestamptz NOT NULL DEFAULT now(),
    valid_until        timestamptz NOT NULL DEFAULT 'infinity'::timestamptz,
    recorded_on_dt     timestamptz NOT NULL DEFAULT now(),
    recorded_until_dt  timestamptz NOT NULL DEFAULT 'infinity'::timestamptz,
    asset_id           uuid
);
CREATE UNIQUE INDEX uq_blueprints_plan_number_active
    ON nebula.blueprints_history (plan_number)
    WHERE plan_number IS NOT NULL
      AND valid_until IN ('infinity'::timestamptz, '9999-12-31 00:00:00+00'::timestamptz);

CREATE TABLE resolution.receipt (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind        text NOT NULL,
    refs        jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    payload     jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Status versions are six hours old so the receipts below are genuinely newer.
-- V224 treats a status written after the last receipt as a newer fact, not drift.
INSERT INTO nebula.blueprints_history
  (id, plan_number, title, blueprint_status, valid_from, recorded_on_dt)
VALUES
  (gen_random_uuid(), '{PLAN_PROBE_AFTER_PASS}', 'approved then probed', 'completed',
   now() - interval '6 hours', now() - interval '6 hours'),
  (gen_random_uuid(), '{PLAN_REAL_BLOCK}', 'really blocked', 'work_requested',
   now() - interval '6 hours', now() - interval '6 hours'),
  (gen_random_uuid(), '{PLAN_PROBE_ONLY}', 'probe only', 'pending',
   now() - interval '6 hours', now() - interval '6 hours'),
  (gen_random_uuid(), '{PLAN_PROBE_STRING}', 'probe flag as string', 'work_requested',
   now() - interval '6 hours', now() - interval '6 hours');

-- 8261650 shape: real review_pass, then a probe block 13 hours later.
INSERT INTO resolution.receipt (kind, refs, payload, created_at) VALUES
  ('implementation', '{{"plan_id":"{PLAN_PROBE_AFTER_PASS}"}}'::jsonb,
   '{{}}'::jsonb, now() - interval '3 hours'),
  ('review_pass', '{{"plan_id":"{PLAN_PROBE_AFTER_PASS}"}}'::jsonb,
   '{{}}'::jsonb, now() - interval '2 hours'),
  ('block', '{{"plan_id":"{PLAN_PROBE_AFTER_PASS}"}}'::jsonb,
   '{{"metadata":{{"probe":true}},"summary":"Probe — NOT a pipeline state change"}}'::jsonb,
   now() - interval '1 hour');

-- Control: the same ordering without the probe flag must still block.
INSERT INTO resolution.receipt (kind, refs, payload, created_at) VALUES
  ('implementation', '{{"plan_id":"{PLAN_REAL_BLOCK}"}}'::jsonb,
   '{{}}'::jsonb, now() - interval '2 hours'),
  ('block', '{{"plan_id":"{PLAN_REAL_BLOCK}"}}'::jsonb,
   '{{}}'::jsonb, now() - interval '1 hour');

INSERT INTO resolution.receipt (kind, refs, payload, created_at) VALUES
  ('block', '{{"plan_id":"{PLAN_PROBE_ONLY}"}}'::jsonb,
   '{{"metadata":{{"probe":true}}}}'::jsonb, now() - interval '1 hour');

-- Same probe meaning, written as a JSON string in upper case.
INSERT INTO resolution.receipt (kind, refs, payload, created_at) VALUES
  ('implementation', '{{"plan_id":"{PLAN_PROBE_STRING}"}}'::jsonb,
   '{{}}'::jsonb, now() - interval '2 hours'),
  ('block', '{{"plan_id":"{PLAN_PROBE_STRING}"}}'::jsonb,
   '{{"metadata":{{"probe":"TRUE"}}}}'::jsonb, now() - interval '1 hour');
"""


def psql(db: str, sql: str) -> str:
    result = subprocess.run(
        [*PSQL, "-d", db, "-A", "-t", "-F", "\t", "-c", sql],
        env=ENV,
        capture_output=True,
        text=True,
        timeout=90,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, f"psql failed: {result.stderr}"
    return result.stdout.strip()


def apply_script(db: str, path: Path) -> None:
    result = subprocess.run(
        [*PSQL, "-d", db, "-f", str(path)],
        env=ENV,
        capture_output=True,
        text=True,
        timeout=90,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, f"apply {path.name} failed: {result.stderr}"


def new_db() -> str:
    db = f"v225_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", db], env=ENV, capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert created.returncode == 0, f"cannot create throwaway DB {db}: {created.stderr}"
    return db


def drop_db(db: str) -> None:
    subprocess.run(
        ["dropdb", "-w", db], env=ENV, capture_output=True,
        stdin=subprocess.DEVNULL,
    )


@pytest.fixture(scope="module")
def db():
    database = new_db()
    try:
        psql(database, SKELETON)
        apply_script(database, V223)
        apply_script(database, V224)
        apply_script(database, V225)
        # Idempotent: a second apply must succeed unchanged.
        apply_script(database, V225)
        yield database
    finally:
        drop_db(database)


def status_row(db: str, plan_number: str) -> tuple[str, str, str]:
    out = psql(
        db,
        f"""
        SELECT cached_status, coalesce(receipt_status, 'NULL'), coalesce(receipt_kind, 'NULL')
          FROM nebula.v_plan_status_live
         WHERE plan_number = '{plan_number}'
        """,
    )
    cached, derived, kind = out.split("\t")
    return cached, derived, kind


def drift_plans(db: str) -> list[str]:
    return psql(
        db, "SELECT plan_number FROM nebula.v_plan_status_drift ORDER BY 1"
    ).splitlines()


def test_ac1_probe_block_after_review_pass_does_not_block(db):
    assert status_row(db, PLAN_PROBE_AFTER_PASS) == ("completed", "completed", "review_pass")
    assert PLAN_PROBE_AFTER_PASS not in drift_plans(db)


def test_ac2_real_block_still_wins_and_still_drifts(db):
    assert status_row(db, PLAN_REAL_BLOCK) == ("work_requested", "blocked", "block")
    assert PLAN_REAL_BLOCK in drift_plans(db)


def test_ac3_probe_only_plan_derives_no_status(db):
    assert status_row(db, PLAN_PROBE_ONLY) == ("pending", "NULL", "NULL")
    assert PLAN_PROBE_ONLY not in drift_plans(db)


def test_ac1_uppercase_string_flag_is_also_ignored(db):
    assert status_row(db, PLAN_PROBE_STRING) == (
        "work_requested",
        "work_requested",
        "implementation",
    )
    assert PLAN_PROBE_STRING not in drift_plans(db)


def test_ac4_probe_receipts_are_kept_not_deleted(db):
    plans = (
        f"'{PLAN_PROBE_AFTER_PASS}','{PLAN_REAL_BLOCK}',"
        f"'{PLAN_PROBE_ONLY}','{PLAN_PROBE_STRING}'"
    )
    assert psql(
        db,
        "SELECT count(*) FROM resolution.receipt "
        f"WHERE refs->>'plan_id' IN ({plans}) "
        "AND payload->'metadata'->>'probe' IS NOT NULL",
    ) == "3"
    assert psql(
        db, f"SELECT count(*) FROM resolution.receipt WHERE refs->>'plan_id' IN ({plans})"
    ) == "8"


def test_ac4_migration_has_no_in_place_status_write_and_no_delete():
    sql = V225.read_text(encoding="utf-8")
    assert re.search(r"set\s+blueprint_status", sql, re.IGNORECASE) is None
    assert re.search(r"\bdelete\s+from\b", sql, re.IGNORECASE) is None
    assert re.search(r"update\s+resolution\.receipt", sql, re.IGNORECASE) is None


def test_ac5_reconciler_reads_the_view_only():
    src = RECONCILER.read_text(encoding="utf-8")
    assert "v_plan_status_drift" in src
    assert not re.search(r"from\s+resolution\.receipt", src, re.IGNORECASE), (
        "the reconciler must not carry a second receipt query; the probe filter "
        "lives in the view so there is one definition"
    )
    assert "probe" in src.lower(), (
        "the reconciler must say that probe receipts are skipped, so the next "
        "reader does not add them back"
    )


def test_ac1_setter_then_probe_keeps_status_and_reports_clean(db):
    """End-to-end shape of 8261650: a completed plan gets a later probe."""
    psql(
        db,
        f"""
        INSERT INTO nebula.blueprints_history (id, plan_number, title, blueprint_status)
        VALUES (gen_random_uuid(), '8269105', 'close-out replay', 'blocked');
        INSERT INTO resolution.receipt (kind, refs, payload, created_at) VALUES
          ('review_pass', '{{"plan_id":"8269105"}}'::jsonb, '{{}}'::jsonb, now() - interval '2 hours');
        """,
    )
    psql(db, "SELECT nebula.fn_blueprint_set_status('8269105', 'completed', 'close-out')")
    psql(
        db,
        """
        INSERT INTO resolution.receipt (kind, refs, payload, created_at) VALUES
          ('block', '{"plan_id":"8269105"}'::jsonb,
           '{"metadata":{"probe":true}}'::jsonb, now() - interval '1 hour');
        """,
    )
    assert status_row(db, "8269105") == ("completed", "completed", "review_pass")
    assert "8269105" not in drift_plans(db)
