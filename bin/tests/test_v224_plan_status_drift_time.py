#!/usr/bin/env python3
"""Guards for V224 — drift means a receipt NEWER than the recorded status.

Pinned promises:

  AC1  `nebula.v_plan_status_live` exposes `status_version_from` (the open
       version's `valid_from`), appended after the V223 columns.
  AC2  a status version recorded AFTER the last receipt is not drift — this is
       the seven-plan case: an evidenced terminal restoration must not be
       reverted by the next reconciler tick.
  AC3  a receipt NEWER than the recorded status is still drift — the original
       8261676 case must keep reconciling.
  AC4  equal timestamps are agreement, not drift (strict `>`).
  AC5  end-to-end: the reconciler applies only the genuinely stale plan and
       leaves the restored terminal status alone.
  AC6  the migration contains no in-place `SET blueprint_status`.

The DB half runs against a throwaway PostgreSQL database, never live.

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
ENV = {
    **os.environ,
    "PGHOST": os.environ.get("PGHOST", "localhost"),
    "PGPORT": os.environ.get("PGPORT", "5432"),
    "PGUSER": os.environ.get("PGUSER", "pguser"),
}
PSQL = ("psql", "-w", "-q", "-v", "ON_ERROR_STOP=1")

PLAN_RESTORED = "8269101"  # status version newer than its receipt
PLAN_STALE = "8269102"     # receipt newer than its status version
PLAN_TIE = "8269103"       # status version and receipt at the same instant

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
            ('draft','pending','approved','work_requested','completed','archived')),
    created_at         timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    valid_from         timestamptz NOT NULL DEFAULT now(),
    valid_until        timestamptz NOT NULL DEFAULT 'infinity'::timestamptz,
    recorded_on_dt     timestamptz NOT NULL DEFAULT now(),
    recorded_until_dt  timestamptz NOT NULL DEFAULT 'infinity'::timestamptz,
    asset_id           uuid
);

CREATE TABLE resolution.receipt (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind        text NOT NULL,
    refs        jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Restored terminal state: completed written an hour AFTER the last receipt.
INSERT INTO nebula.blueprints_history
    (plan_number, title, blueprint_status, valid_from, recorded_on_dt)
VALUES
    ('{PLAN_RESTORED}', 'restored completed', 'completed',
     now() - interval '1 hour', now() - interval '1 hour'),
    ('{PLAN_STALE}', 'stale pending', 'pending',
     now() - interval '2 hours', now() - interval '2 hours'),
    ('{PLAN_TIE}', 'tie', 'pending',
     now() - interval '90 minutes', now() - interval '90 minutes');

INSERT INTO resolution.receipt (kind, refs, created_at) VALUES
    ('implementation', '{{"plan_id":"{PLAN_RESTORED}"}}'::jsonb, now() - interval '2 hours'),
    ('implementation', '{{"plan_id":"{PLAN_STALE}"}}'::jsonb, now() - interval '1 hour'),
    ('implementation', '{{"plan_id":"{PLAN_TIE}"}}'::jsonb, now() - interval '90 minutes');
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
    db = f"v224_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", db], env=ENV, capture_output=True, stdin=subprocess.DEVNULL
    )
    assert created.returncode == 0, f"cannot create throwaway DB {db}: {created.stderr}"
    return db


def drop_db(db: str) -> None:
    subprocess.run(["dropdb", "-w", db], env=ENV, capture_output=True, stdin=subprocess.DEVNULL)


@pytest.fixture(scope="module")
def db():
    database = new_db()
    try:
        psql(database, SKELETON)
        apply_script(database, V223)
        apply_script(database, V224)
        # Idempotent: a second apply must succeed unchanged.
        apply_script(database, V224)
        yield database
    finally:
        drop_db(database)


def drift_plans(db: str) -> list[str]:
    out = psql(db, "SELECT plan_number FROM nebula.v_plan_status_drift ORDER BY 1")
    return out.splitlines() if out else []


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


def test_ac1_live_view_exposes_status_version_from(db):
    out = psql(
        db,
        f"""
        SELECT to_char(status_version_from AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI')
          FROM nebula.v_plan_status_live WHERE plan_number = '{PLAN_RESTORED}'
        """,
    )
    assert out, "status_version_from must be exposed on the live view"
    # The open version's valid_from, not the receipt time.
    assert status_row(db, PLAN_RESTORED) == ("completed", "work_requested", "implementation")


def test_ac2_status_newer_than_receipt_is_not_drift(db):
    assert PLAN_RESTORED not in drift_plans(db)


def test_ac3_receipt_newer_than_status_is_still_drift(db):
    assert PLAN_STALE in drift_plans(db)


def test_ac4_tie_is_agreement_not_drift(db):
    assert PLAN_TIE not in drift_plans(db)


def test_ac5_reconciler_only_touches_the_stale_plan(db):
    dsn = f"host={ENV['PGHOST']} port={ENV['PGPORT']} user={ENV['PGUSER']} dbname={db}"
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "bin" / "reconcile-blueprint-status.py"),
            "--apply",
            "--dsn",
            dsn,
        ],
        env={**ENV, "PGDATABASE": db},
        capture_output=True,
        text=True,
        timeout=120,
        stdin=subprocess.DEVNULL,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "applied 1/1 status version(s)" in result.stdout
    assert "post-apply drift: 0 row(s)" in result.stdout
    # The restored terminal state is untouched, and the stale plan reconciled.
    assert status_row(db, PLAN_RESTORED) == ("completed", "work_requested", "implementation")
    assert status_row(db, PLAN_STALE) == ("work_requested", "work_requested", "implementation")


def test_ac6_no_in_place_status_writer_in_the_migration():
    sql = V224.read_text(encoding="utf-8")
    assert re.search(r"set\s+blueprint_status", sql, re.IGNORECASE) is None
    assert "status_version_from" in sql
