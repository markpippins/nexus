#!/usr/bin/env python3
"""Guards and functional tests for V232 role-targeted WorkRequest creation.

V232 adds resolution.work_request_create(...): one atomic call that validates
the request fields and inserts both the APPROVED resolution.work_request row
and its resolution.request_role_eligibility row. The helper CLI is
bin/workrequest-create.py.

The DB half runs in the `guards-db` tier. Every client call passes `-w` and
DEVNULL stdin so a password prompt fails instead of hanging CI.

DB tier: bin/tests-ci-manifest.json -> tiers.db
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from host_tool_guard import skip_unless_host_tools  # noqa: E402

pytestmark = skip_unless_host_tools(
    "createdb", "dropdb", "psql", doing="these tests create a throwaway database"
)

V228 = REPO_ROOT / "sql" / "V228__workrequest_lane_claim_outcome.sql"
V229 = REPO_ROOT / "sql" / "V229__workrequest_outcome_atomic_followup.sql"
V230 = REPO_ROOT / "sql" / "V230__workrequest_no_self_followup.sql"
V231 = REPO_ROOT / "sql" / "V231__workrequest_followup_prompt_context.sql"
V232 = REPO_ROOT / "sql" / "V232__work_request_create_role_targeted.sql"
HELPER = REPO_ROOT / "bin" / "workrequest-create.py"

ENV = {
    **os.environ,
    "PGHOST": os.environ.get("PGHOST", "localhost"),
    "PGPORT": os.environ.get("PGPORT", "5432"),
    "PGUSER": os.environ.get("PGUSER", "pguser"),
}
PSQL = ("psql", "-w")

SKELETON = """
CREATE SCHEMA resolution;
CREATE SCHEMA tackle;
CREATE SCHEMA nebula;

CREATE TABLE resolution.work_request (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  title text NOT NULL,
  description text,
  business_status text NOT NULL DEFAULT 'DRAFT',
  intent text,
  context jsonb NOT NULL DEFAULT '{}'::jsonb,
  constraints jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_by text,
  consumed_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  recorded_on_dt timestamptz NOT NULL DEFAULT now(),
  request_kind text
);

CREATE TABLE resolution.request_role_eligibility (
  request_id uuid NOT NULL REFERENCES resolution.work_request (id) ON DELETE CASCADE,
  role text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (request_id, role)
);

CREATE TABLE resolution.request_kind_registry (
  request_kind text PRIMARY KEY
);
INSERT INTO resolution.request_kind_registry (request_kind)
VALUES ('build'), ('attestation'), ('decision');

CREATE TABLE resolution.work_request_edge (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  parent_work_request_id uuid NOT NULL REFERENCES resolution.work_request (id),
  child_work_request_id uuid NOT NULL REFERENCES resolution.work_request (id),
  edge_type text NOT NULL,
  metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  valid_from timestamptz NOT NULL DEFAULT now(),
  valid_until timestamptz NOT NULL DEFAULT 'infinity'::timestamptz
);

CREATE TABLE tackle.roles (
  name text PRIMARY KEY
);
INSERT INTO tackle.roles (name) VALUES
  ('devops'), ('builder'), ('reviewer'), ('inspector'), ('analyst'),
  ('architect'), ('planner'), ('engineer');

CREATE TABLE nebula.harness_jobs (
  job_id text PRIMARY KEY,
  state text NOT NULL DEFAULT 'accepted'
);
"""


def code_of(text: str) -> str:
    lines = text.splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if not line.lstrip().startswith("--"))
    body = "".join(lines[start:])
    return "\n".join(re.sub(r"--.*$", "", line) for line in body.splitlines())


def psql(db: str, sql: str, expect_fail: bool = False) -> str:
    result = subprocess.run(
        [*PSQL, "-d", db, "-v", "ON_ERROR_STOP=1", "-Atc", sql],
        env=ENV, capture_output=True, text=True, timeout=90,
        stdin=subprocess.DEVNULL,
    )
    if expect_fail:
        assert result.returncode != 0, f"expected failure, got: {result.stdout}"
        return result.stdout + result.stderr
    assert result.returncode == 0, f"psql failed: {result.stderr}"
    return result.stdout.strip()


def apply_script(db: str, script: str):
    return subprocess.run(
        [*PSQL, "-d", db, "-v", "ON_ERROR_STOP=1", "-q"],
        input=script, env=ENV, capture_output=True, text=True, timeout=90,
    )


def dsn_for(db: str) -> str:
    user = ENV["PGUSER"]
    password = ENV.get("PGPASSWORD", "pgpass")
    return f"postgresql://{user}:{password}@{ENV['PGHOST']}:{ENV['PGPORT']}/{db}"


@pytest.fixture
def migrated():
    name = f"e2e_wr_create_v232_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", name], env=ENV, capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert created.returncode == 0, "cannot create throwaway DB"
    seeded = apply_script(name, SKELETON)
    assert seeded.returncode == 0, f"skeleton failed: {seeded.stderr}"
    try:
        for path in (V228, V229, V230, V231, V232):
            result = apply_script(name, path.read_text(encoding="utf-8"))
            assert result.returncode == 0, f"apply {path.name} failed: {result.stderr}"
        yield name
    finally:
        subprocess.run(
            ["dropdb", "-w", name], env=ENV, capture_output=True,
            stdin=subprocess.DEVNULL,
        )


def create_sql(
    db: str,
    *,
    title: str = "Parity check",
    description: str | None = "Compare list and detail.",
    role: str = "devops",
    kind: str | None = "attestation",
    context: str = '{}',
    constraints: str = '{}',
    acceptance: str | None = None,
    actor: str = "architect",
) -> str:
    def lit(value: str | None) -> str:
        return "NULL" if value is None else "'" + value.replace("'", "''") + "'"

    sql = f"""
        select resolution.work_request_create(
          {lit(title)}, {lit(description)}, {lit(role)}, {lit(kind)},
          {lit(context)}::jsonb, {lit(constraints)}::jsonb,
          {lit(acceptance)}::jsonb, {lit(actor)}
        )::text
    """
    result = subprocess.run(
        [*PSQL, "-d", db, "-v", "ON_ERROR_STOP=1", "-Atc", sql],
        env=ENV, capture_output=True, text=True, timeout=90,
        stdin=subprocess.DEVNULL,
    )
    return result


# ── static guards ───────────────────────────────────────────────────────────

def test_v232_is_additive_and_defines_create_helper():
    assert V232.is_file(), f"missing {V232}"
    code = code_of(V232.read_text(encoding="utf-8"))
    assert "V232" in V232.name
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    assert "CREATE OR REPLACE FUNCTION resolution.work_request_create(" in code
    assert "INSERT INTO resolution.work_request" in code
    assert "INSERT INTO resolution.request_role_eligibility" in code
    assert "'APPROVED'" in code
    assert "work_request_create: role_unknown" in code
    assert "work_request_create: request_kind_unknown" in code


def test_v232_touches_only_work_request_and_eligibility_surfaces():
    code = code_of(V232.read_text(encoding="utf-8")).lower()
    for surface in (
        "nebula.implementation_plans",
        "vision.tickets",
        "execution.requests",
        "conduit-mcp",
        "execution_worker",
        "admission_subscriber",
    ):
        assert surface not in code, f"migration touches protected surface: {surface}"


def test_double_apply_is_idempotent(migrated):
    result = apply_script(migrated, V232.read_text(encoding="utf-8"))
    assert result.returncode == 0, f"double apply failed: {result.stderr}"
    assert psql(migrated, """
        select count(*)
          from pg_proc p
          join pg_namespace n on n.oid = p.pronamespace
         where n.nspname = 'resolution'
           and p.proname = 'work_request_create'
    """) == "1"


# ── creation + eligibility ──────────────────────────────────────────────────

def test_create_inserts_approved_request_and_eligibility_atomically(migrated):
    acceptance = '["Record compared fields", "Record evidence"]'
    context = (
        '{"list_url":"http://localhost:3101/api/work-requests",'
        '"detail_url":"http://localhost:3101/api/work-requests/abc"}'
    )
    result = create_sql(
        migrated,
        title="  Parity check: list vs detail  ",
        description="  Compare live list and detail payloads.  ",
        role="devops",
        kind="attestation",
        context=context,
        constraints='{"no_plan_changes":true}',
        acceptance=acceptance,
        actor="  architect  ",
    )
    assert result.returncode == 0, f"create failed: {result.stderr}"
    request_id = result.stdout.strip()
    assert re.fullmatch(r"[0-9a-f-]{36}", request_id)

    row = psql(migrated, f"""
        select title || '|' || description || '|' || business_status || '|'
               || coalesce(intent, '') || '|' || created_by || '|'
               || coalesce(request_kind, '') || '|' || (consumed_at is null) || '|'
               || (context->>'objective') || '|'
               || (context->'acceptance_criteria'->>0) || '|'
               || (context->'acceptance_criteria'->>1) || '|'
               || (context->>'list_url') || '|'
               || (constraints->>'no_plan_changes')
          from resolution.work_request where id='{request_id}'
    """)
    assert row == (
        "Parity check: list vs detail|Compare live list and detail payloads.|"
        "APPROVED||architect|attestation|true|"
        "Compare live list and detail payloads.|Record compared fields|"
        "Record evidence|http://localhost:3101/api/work-requests|true"
    )
    assert psql(migrated, f"""
        select role from resolution.request_role_eligibility
         where request_id='{request_id}'
    """) == "devops"
    assert psql(migrated, f"""
        select count(*) from resolution.request_role_eligibility
         where request_id='{request_id}'
    """) == "1"


def test_create_accepts_null_kind_and_derives_objective_from_title(migrated):
    result = create_sql(
        migrated,
        title="Title-only objective",
        description=None,
        role="builder",
        kind=None,
        context='{"acceptance_criteria":["Do the thing"]}',
        acceptance=None,
    )
    assert result.returncode == 0, f"create failed: {result.stderr}"
    request_id = result.stdout.strip()
    row = psql(migrated, f"""
        select coalesce(request_kind, '<null>') || '|' || (context->>'objective')
               || '|' || (context->'acceptance_criteria'->>0)
          from resolution.work_request where id='{request_id}'
    """)
    assert row == "<null>|Title-only objective|Do the thing"
    assert psql(migrated, f"""
        select role from resolution.request_role_eligibility
         where request_id='{request_id}'
    """) == "builder"


# ── validation and atomicity ────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"title": "   "}, "invalid_title"),
        ({"role": "ghost-role"}, "role_unknown"),
        ({"kind": "ghost-kind"}, "request_kind_unknown"),
        ({"context": "[]"}, "invalid_context"),
        ({"constraints": "[]"}, "invalid_constraints"),
        ({"acceptance": '{"not":"an array"}'}, "invalid_acceptance_criteria"),
        ({"actor": "   "}, "invalid_created_by"),
    ],
)
def test_validation_failures_leave_no_rows(migrated, kwargs, expected):
    result = create_sql(migrated, **kwargs)
    assert result.returncode != 0
    assert expected in (result.stdout + result.stderr)
    assert psql(migrated, "select count(*) from resolution.work_request") == "0"
    assert psql(
        migrated, "select count(*) from resolution.request_role_eligibility"
    ) == "0"


# ── helper CLI + lane claim verification ────────────────────────────────────

def test_helper_cli_creates_request_and_lane_claims_it(migrated):
    dsn = dsn_for(migrated)
    proc = subprocess.run(
        [
            sys.executable,
            str(HELPER),
            "--dsn", dsn,
            "--role", "devops",
            "--title", "Parity check: lane claim proof",
            "--description", "Compare list and detail payloads.",
            "--request-kind", "attestation",
            "--acceptance-criteria-json", '["Record evidence"]',
            "--created-by", "architect",
        ],
        capture_output=True, text=True, timeout=60,
        env={**ENV, "PYTHONPATH": str(REPO_ROOT / "python")},
    )
    assert proc.returncode == 0, f"helper failed: {proc.stderr}"
    payload = json.loads(proc.stdout)
    request_id = payload["request_id"]
    assert payload["role"] == "devops"
    assert payload["business_status"] == "APPROVED"

    assert psql(migrated, f"""
        select business_status || '|' || request_kind || '|' || created_by
          from resolution.work_request where id='{request_id}'
    """) == "APPROVED|attestation|architect"
    assert psql(migrated, f"""
        select role from resolution.request_role_eligibility
         where request_id='{request_id}'
    """) == "devops"

    psql(migrated, """
        insert into tackle.workrequest_lane (role, enabled)
        values ('devops', true)
    """)

    sys.path.insert(0, str(REPO_ROOT / "python"))
    from tackle import workrequest_lane as lane

    import psycopg2

    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    posts: list[tuple[str, dict]] = []

    def fake_post(url: str, body: dict) -> tuple[int, Any]:
        posts.append((url, body))
        return 202, {"job_id": "job-created-proof"}

    try:
        summary = lane.tick(conn, http_post=fake_post)
    finally:
        conn.close()

    assert summary["claimed"] == 1
    assert summary["dispatched"] == 1
    assert summary["errors"] == 0
    assert len(posts) == 1
    _url, body = posts[0]
    assert body["role"] == "devops"
    assert body["channel"] == "workrequest"
    assert body["work_request_claim_id"]
    assert request_id in body["prompt"]
    assert "Parity check: lane claim proof" in body["prompt"]

    assert psql(migrated, f"""
        select business_status from resolution.work_request where id='{request_id}'
    """) == "DISPATCHED"
    row = psql(migrated, f"""
        select role || '|' || state || '|' || prior_business_status
          from resolution.work_request_claim
         where request_id='{request_id}'
    """)
    assert row == "devops|ACTIVE|APPROVED"

    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    try:
        second = lane.tick(conn, http_post=fake_post)
    finally:
        conn.close()
    assert second["claimed"] == 0
