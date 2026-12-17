#!/usr/bin/env python3
"""Guards and functional tests for V234 dead-letter inspect/requeue helper.

V234 adds the operator requeue path: retry_attempt_base, dead-letter
requeued markers, resolution.work_request_requeue(...), and helper CLI
bin/workrequest-dead-letter.py for list and requeue.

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
V233 = REPO_ROOT / "sql" / "V233__workrequest_dead_letter.sql"
V234 = REPO_ROOT / "sql" / "V234__workrequest_requeue_support.sql"
HELPER = REPO_ROOT / "bin" / "workrequest-dead-letter.py"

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
  business_status text NOT NULL DEFAULT 'DRAFT'
    CHECK (business_status IN ('DRAFT','APPROVED','DISPATCHED','COMPLETED','CANCELLED')),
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
    name = f"e2e_wr_requeue_v234_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", name], env=ENV, capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert created.returncode == 0, "cannot create throwaway DB"
    seeded = apply_script(name, SKELETON)
    assert seeded.returncode == 0, f"skeleton failed: {seeded.stderr}"
    try:
        for path in (V228, V229, V230, V231, V232, V233, V234):
            result = apply_script(name, path.read_text(encoding="utf-8"))
            assert result.returncode == 0, f"apply {path.name} failed: {result.stderr}"
        yield name
    finally:
        subprocess.run(
            ["dropdb", "-w", name], env=ENV, capture_output=True,
            stdin=subprocess.DEVNULL,
        )


def insert_request(db: str, role: str = "devops", title: str = "Dead-letter proof") -> str:
    request_id = str(uuid.uuid4())
    psql(db, f"""
        insert into resolution.work_request
          (id, title, description, business_status, request_kind, context,
           created_by)
        values
          ('{request_id}', '{title}', 'Attempt work.', 'APPROVED',
           'attestation', '{{"objective":"Attempt work."}}'::jsonb, 'architect');
        insert into resolution.request_role_eligibility (request_id, role)
        values ('{request_id}', '{role}');
    """)
    return request_id


def set_lane_max(db: str, role: str, max_attempts: int, enabled: bool = False) -> None:
    psql(db, f"""
        insert into tackle.workrequest_lane (role, enabled, max_attempts)
        values ('{role}', {'true' if enabled else 'false'}, {max_attempts})
        on conflict (role) do update
           set enabled = excluded.enabled,
               max_attempts = excluded.max_attempts
    """)


def claim_next(db: str, role: str = "devops", lease: int = 60):
    row = psql(db, f"""
        select claim_id || '|' || request_id
          from resolution.work_request_claim_next('{role}', {lease})
    """)
    if not row:
        return None
    claim_id, request_id = row.split("|")
    return {"claim_id": claim_id, "request_id": request_id}


def release(db: str, claim_id: str, reason: str = "job_failed") -> None:
    psql(db, f"""
        select resolution.work_request_claim_release('{claim_id}', '{reason}')
    """)


def fail_attempt(db: str, role: str = "devops", reason: str = "job_failed"):
    c = claim_next(db, role)
    assert c is not None
    release(db, c["claim_id"], reason)
    return c


def run_helper(db: str, *args: str):
    dsn = dsn_for(db)
    return subprocess.run(
        [sys.executable, str(HELPER), *args, "--dsn", dsn],
        capture_output=True, text=True, timeout=60,
        env={**ENV, "PYTHONPATH": str(REPO_ROOT / "python")},
    )


# ── static guards ───────────────────────────────────────────────────────────

def test_v234_is_additive_and_defines_requeue_surfaces():
    assert V234.is_file(), f"missing {V234}"
    code = code_of(V234.read_text(encoding="utf-8"))
    assert "V234" in V234.name
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    assert "retry_attempt_base" in code
    assert "requeued_at" in code
    assert "requeued_by" in code
    assert "CREATE OR REPLACE FUNCTION resolution.work_request_requeue(" in code
    assert "ON CONFLICT (request_id) DO UPDATE" in code
    assert "dl.requeued_at IS NULL" in code
    assert "work_request_requeue: not_dead_lettered" in code


def test_v234_touches_no_protected_pipeline_surface():
    code = code_of(V234.read_text(encoding="utf-8")).lower()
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
    result = apply_script(migrated, V234.read_text(encoding="utf-8"))
    assert result.returncode == 0, f"double apply failed: {result.stderr}"
    assert psql(migrated, """
        select count(*)
          from pg_proc p
          join pg_namespace n on n.oid = p.pronamespace
         where n.nspname = 'resolution'
           and p.proname = 'work_request_requeue'
    """) == "1"


# ── helper list + requeue paths ─────────────────────────────────────────────

def test_helper_lists_dead_lettered_request_and_filters(migrated):
    set_lane_max(migrated, "devops", 1)
    request_id = insert_request(migrated, title="Dead letter for list")
    fail_attempt(migrated, reason="job_timed_out")

    listed = run_helper(migrated, "list")
    assert listed.returncode == 0, listed.stderr
    items = json.loads(listed.stdout)
    assert len(items) == 1
    assert items[0]["request_id"] == request_id
    assert items[0]["title"] == "Dead letter for list"
    assert items[0]["role"] == "devops"
    assert items[0]["attempts"] == 1
    assert items[0]["max_attempts"] == 1
    assert items[0]["last_reason"] == "job_timed_out"
    assert items[0]["requeued_at"] is None

    other_role = run_helper(migrated, "list", "--role", "builder")
    assert other_role.returncode == 0, other_role.stderr
    assert json.loads(other_role.stdout) == []

    limited = run_helper(migrated, "list", "--limit", "0")
    assert limited.returncode == 2


def test_helper_requeues_one_request_and_grants_a_fresh_retry_budget(migrated):
    set_lane_max(migrated, "devops", 2)
    request_id = insert_request(migrated, title="Requeue this request")
    c1 = fail_attempt(migrated, reason="job_failed")
    c2 = fail_attempt(migrated, reason="no_outcome")
    assert c1["claim_id"] != c2["claim_id"]
    assert psql(migrated, f"""
        select business_status from resolution.work_request where id='{request_id}'
    """) == "CANCELLED"

    queued = run_helper(
        migrated,
        "requeue",
        "--request-id",
        request_id,
        "--requeued-by",
        "architect",
    )
    assert queued.returncode == 0, queued.stderr
    result = json.loads(queued.stdout)
    assert result == {
        "request_id": request_id,
        "requeued": True,
        "business_status": "APPROVED",
        "requeued_by": "architect",
    }

    row = psql(migrated, f"""
        select wr.business_status || '|' || wr.retry_attempt_base || '|'
               || (dl.requeued_at is not null) || '|' || dl.requeued_by
          from resolution.work_request wr
          join resolution.work_request_dead_letter dl ON dl.request_id = wr.id
         where wr.id = '{request_id}'
    """)
    assert row == "APPROVED|2|true|architect"

    assert json.loads(run_helper(migrated, "list").stdout) == []
    history = json.loads(run_helper(migrated, "list", "--all").stdout)
    assert len(history) == 1
    assert history[0]["requeued_by"] == "architect"
    assert history[0]["requeued_at"] is not None

    # Fresh retry budget of 2 attempts after requeue.
    fail_attempt(migrated, reason="job_failed")
    assert psql(migrated, f"""
        select business_status from resolution.work_request where id='{request_id}'
    """) == "APPROVED"
    assert len(json.loads(run_helper(migrated, "list").stdout)) == 0

    fail_attempt(migrated, reason="job_cancelled")
    assert psql(migrated, f"""
        select business_status from resolution.work_request where id='{request_id}'
    """) == "CANCELLED"
    active = json.loads(run_helper(migrated, "list").stdout)
    assert len(active) == 1
    assert active[0]["request_id"] == request_id
    assert active[0]["attempts"] == 2
    assert active[0]["max_attempts"] == 2
    assert active[0]["last_reason"] == "job_cancelled"
    assert active[0]["requeued_at"] is None
    assert active[0]["requeued_by"] is None
    assert claim_next(migrated) is None


def test_requeue_rejects_non_dead_letter_and_second_requeue(migrated):
    set_lane_max(migrated, "devops", 1)
    request_id = insert_request(migrated, title="Normal request")
    c = claim_next(migrated)
    release(migrated, c["claim_id"], "job_failed")

    # Requeue once through SQL to test the second-call rejection.
    psql(migrated, f"""
        select resolution.work_request_requeue('{request_id}', 'architect')
    """)
    second = psql(migrated, f"""
        select resolution.work_request_requeue('{request_id}', 'architect')
    """, expect_fail=True)
    assert "not_dead_lettered" in second

    # A normal open request is not dead-lettered and cannot be requeued.
    other_id = insert_request(migrated, title="Still open")
    helper = run_helper(
        migrated, "requeue", "--request-id", other_id, "--requeued-by", "architect"
    )
    assert helper.returncode == 1
    assert "not_dead_lettered" in helper.stderr

    bad_actor = psql(migrated, f"""
        select resolution.work_request_requeue('{other_id}', '   ')
    """, expect_fail=True)
    assert "invalid_requeued_by" in bad_actor


def test_requeue_keeps_other_dead_letters_inspectable(migrated):
    set_lane_max(migrated, "devops", 1)
    first_id = insert_request(migrated, title="First dead letter")
    second_id = insert_request(migrated, title="Second dead letter")
    fail_attempt(migrated)
    fail_attempt(migrated)
    assert psql(migrated, """
        select count(*) from resolution.work_request_dead_letter
         where requeued_at is null
    """) == "2"

    run_helper(migrated, "requeue", "--request-id", first_id, "--requeued-by", "operator")
    remaining = json.loads(run_helper(migrated, "list").stdout)
    assert [row["request_id"] for row in remaining] == [second_id]
    assert psql(migrated, f"""
        select business_status from resolution.work_request where id='{first_id}'
    """) == "APPROVED"
