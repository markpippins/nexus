#!/usr/bin/env python3
"""Guards for V223 — receipt-driven plan status (plan 8261676).

Pinned promises:

  AC1  `nebula.v_plan_status_live` resolves BOTH receipt key shapes — a 7-digit
       plan_number and a blueprint row uuid — and returns exactly the latest
       plan receipt per plan.
  AC2  `nebula.fn_blueprint_set_status` closes the open row (valid_until and
       recorded_until_dt) and inserts a new version; the superseded row stays
       queryable; a repeated identical call returns the same id and writes
       nothing; blueprint_status is never updated in place.
  AC3  the drift surface is empty after the setter runs, and an unknown receipt
       kind maps to NULL rather than inventing a status.
  AC4  the migration contains no in-place `SET blueprint_status`.
  AC5  this file — the behaviour above runs in CI's db tier.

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
ENV = {
    **os.environ,
    "PGHOST": os.environ.get("PGHOST", "localhost"),
    "PGPORT": os.environ.get("PGPORT", "5432"),
    "PGUSER": os.environ.get("PGUSER", "pguser"),
}
PSQL = ("psql", "-w", "-q", "-v", "ON_ERROR_STOP=1")

PLAN_NUMBER = "8269001"
PLAN_UUID_KEY = "8269002"
PLAN_BLOCKED = "8269003"
PLAN_UNKNOWN = "8269004"
PLAN_SCRIPT = "8269005"
BLUEPRINT_UUID = str(uuid.uuid4())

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
CREATE UNIQUE INDEX uq_blueprints_plan_number_active
    ON nebula.blueprints_history (plan_number)
    WHERE plan_number IS NOT NULL
      AND valid_until IN ('infinity'::timestamptz, '9999-12-31 00:00:00+00'::timestamptz);

CREATE TABLE resolution.receipt (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind        text NOT NULL,
    refs        jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO nebula.blueprints_history (id, plan_number, title, payload, blueprint_status)
VALUES
  (gen_random_uuid(), '{PLAN_NUMBER}', 'number-keyed plan',
   '{{"project":"nexus"}}'::jsonb, 'pending'),
  ('{BLUEPRINT_UUID}', '{PLAN_UUID_KEY}', 'uuid-keyed plan',
   '{{"project":"nexus"}}'::jsonb, 'pending'),
  (gen_random_uuid(), '{PLAN_BLOCKED}', 'blocked plan',
   '{{"project":"nexus"}}'::jsonb, 'pending'),
  (gen_random_uuid(), '{PLAN_UNKNOWN}', 'unknown-kind plan',
   '{{"project":"nexus"}}'::jsonb, 'pending');

-- number-keyed receipts: latest is implementation
INSERT INTO resolution.receipt (kind, refs, created_at) VALUES
  ('plan_create', '{{"plan_id":"{PLAN_NUMBER}"}}'::jsonb, now() - interval '2 hours'),
  ('implementation', '{{"plan_id":"{PLAN_NUMBER}"}}'::jsonb, now() - interval '1 hour'),
  ('planning', '{{"plan_id":"{PLAN_NUMBER}"}}'::jsonb, now() - interval '30 minutes');

-- uuid-keyed receipts: latest is review_pass
INSERT INTO resolution.receipt (kind, refs, created_at) VALUES
  ('plan_create', '{{"plan_id":"{BLUEPRINT_UUID}"}}'::jsonb, now() - interval '3 hours'),
  ('implementation', '{{"plan_id":"{BLUEPRINT_UUID}"}}'::jsonb, now() - interval '2 hours'),
  ('review_pass', '{{"plan_id":"{BLUEPRINT_UUID}"}}'::jsonb, now() - interval '1 hour');

INSERT INTO resolution.receipt (kind, refs, created_at) VALUES
  ('block', '{{"plan_id":"{PLAN_BLOCKED}"}}'::jsonb, now() - interval '1 hour');

-- a receipt kind with no lifecycle meaning must not invent a status
INSERT INTO resolution.receipt (kind, refs, created_at) VALUES
  ('api_limit', '{{"plan_id":"{PLAN_UNKNOWN}"}}'::jsonb, now() - interval '1 hour');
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
    assert result.returncode == 0, f"apply failed: {result.stderr}"


def new_db() -> str:
    db = f"v223_{os.getpid()}_{uuid.uuid4().hex[:6]}"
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
        # Idempotent: a second apply must succeed unchanged.
        apply_script(database, V223)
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


def test_ac1_both_key_shapes_resolve_the_latest_receipt(db):
    assert status_row(db, PLAN_NUMBER) == ("pending", "work_requested", "implementation")
    assert status_row(db, PLAN_UUID_KEY) == ("pending", "completed", "review_pass")
    # `planning` receipts are not lifecycle transitions and never win.
    assert status_row(db, PLAN_NUMBER)[2] != "planning"


def test_ac1_drift_surface_names_exactly_the_disagreements(db):
    drift = psql(db, "SELECT plan_number FROM nebula.v_plan_status_drift ORDER BY 1")
    assert drift.splitlines() == sorted([PLAN_BLOCKED, PLAN_NUMBER, PLAN_UUID_KEY])


def test_ac3_unknown_receipt_kind_maps_to_null_and_is_not_drift(db):
    assert status_row(db, PLAN_UNKNOWN) == ("pending", "NULL", "api_limit")
    assert PLAN_UNKNOWN not in psql(
        db, "SELECT plan_number FROM nebula.v_plan_status_drift"
    ).splitlines()


def test_ac2_close_insert_preserves_the_superseded_row(db):
    before = psql(
        db,
        f"SELECT count(*) FROM nebula.blueprints_history WHERE plan_number='{PLAN_NUMBER}'",
    )
    new_id = psql(
        db,
        f"SELECT nebula.fn_blueprint_set_status('{PLAN_NUMBER}', 'work_requested', 'test')",
    ).strip()
    after = psql(
        db,
        f"SELECT count(*) FROM nebula.blueprints_history WHERE plan_number='{PLAN_NUMBER}'",
    )
    assert int(before) == 1 and int(after) == 2

    superseded = psql(
        db,
        f"""
        SELECT blueprint_status || '|' || (valid_until < 'infinity'::timestamptz)::text
          FROM nebula.blueprints_history
         WHERE plan_number='{PLAN_NUMBER}' AND blueprint_status='pending'
        """,
    )
    assert superseded == "pending|true", "the prior status must stay queryable"

    open_row = psql(
        db,
        f"""
        SELECT id::text || '|' || blueprint_status
          FROM nebula.blueprints_history
         WHERE plan_number='{PLAN_NUMBER}' AND valid_until='infinity'::timestamptz
        """,
    )
    assert open_row == f"{new_id}|work_requested"


def test_ac2_repeated_set_is_a_no_op_returning_the_same_id(db):
    first = psql(
        db,
        f"SELECT nebula.fn_blueprint_set_status('{PLAN_NUMBER}', 'work_requested')",
    ).strip()
    count_before = psql(
        db,
        f"SELECT count(*) FROM nebula.blueprints_history WHERE plan_number='{PLAN_NUMBER}'",
    )
    second = psql(
        db,
        f"SELECT nebula.fn_blueprint_set_status('{PLAN_NUMBER}', 'work_requested')",
    ).strip()
    count_after = psql(
        db,
        f"SELECT count(*) FROM nebula.blueprints_history WHERE plan_number='{PLAN_NUMBER}'",
    )
    assert first == second
    assert count_before == count_after == "2"


def test_ac1_drift_reads_zero_after_backfill(db):
    psql(
        db,
        f"SELECT nebula.fn_blueprint_set_status('{PLAN_UUID_KEY}', 'completed')",
    )
    psql(
        db,
        f"SELECT nebula.fn_blueprint_set_status('{PLAN_BLOCKED}', 'blocked')",
    )
    assert psql(db, "SELECT count(*) FROM nebula.v_plan_status_drift") == "0"
    assert status_row(db, PLAN_BLOCKED) == ("blocked", "blocked", "block")


def test_ac2_setter_rejects_unknown_status(db):
    out = subprocess.run(
        [
            *PSQL, "-d", db, "-A", "-t", "-c",
            f"SELECT nebula.fn_blueprint_set_status('{PLAN_NUMBER}', 'invented')",
        ],
        env=ENV,
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    assert out.returncode != 0
    assert "invalid status" in out.stderr


def test_ac4_no_in_place_status_writer_in_the_migration():
    sql = V223.read_text(encoding="utf-8")
    assert re.search(r"set\s+blueprint_status", sql, re.IGNORECASE) is None


def test_ac3_apply_mode_actually_reconciles_through_the_script(db):
    """`--apply` must write, not report a clean-looking no-op.

    Regression guard: the first version handed the statement to `psql -c`,
    which does not interpolate `:'var'` placeholders. Every setter call died
    on syntax while the script reported "applied 0/11" and exited 1 — the SQL
    guards below all passed because they call the function directly.
    """
    psql(
        db,
        f"""
        INSERT INTO nebula.blueprints_history (id, plan_number, title, payload, blueprint_status)
        VALUES (gen_random_uuid(), '{PLAN_SCRIPT}', 'script-apply plan', '{{}}'::jsonb, 'pending');
        INSERT INTO resolution.receipt (kind, refs, created_at)
        VALUES ('review_pass', '{{"plan_id":"{PLAN_SCRIPT}"}}'::jsonb, now());
        """,
    )
    assert status_row(db, PLAN_SCRIPT) == ("pending", "completed", "review_pass")

    # `--dsn` explicitly: the script prefers CONDUIT_PG_DSN / NEXUS_PG_DSN /
    # PG_DSN from the environment, which on CI points at the seeded bootstrap
    # database where V223 is not applied. Relying on PGDATABASE alone made the
    # guard pass locally and fail on CI.
    dsn = (
        f"host={ENV['PGHOST']} port={ENV['PGPORT']} "
        f"user={ENV['PGUSER']} dbname={db}"
    )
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
    assert status_row(db, PLAN_SCRIPT) == ("completed", "completed", "review_pass")
