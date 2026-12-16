#!/usr/bin/env python3
"""Guards and functional tests for V228 (WorkRequest CLI lane).

Plan c85fe1ea, architect ruling 5c2f1432 (APPROVE). The migration is additive:
it creates the claim/outcome/lane tables, the typed outcome registry, the
one-follow-up partial unique edge index, and five SQL authority functions. It
does not touch nebula.implementation_plans, vision.tickets, execution.requests,
or the existing plan/ticket pipeline.

The DB half runs in the `guards-db` tier. Every client call passes `-w` and
DEVNULL stdin so a password prompt fails instead of hanging CI.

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

V228 = REPO_ROOT / "sql" / "V228__workrequest_lane_claim_outcome.sql"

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
INSERT INTO tackle.roles (name) VALUES ('devops'), ('builder'), ('architect');
"""


def body_of(text: str) -> str:
    lines = text.splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if not line.lstrip().startswith("--"))
    return "".join(lines[start:])


def code_of(text: str) -> str:
    return "\n".join(re.sub(r"--.*$", "", line) for line in body_of(text).splitlines())


def without_transaction(body: str) -> str:
    return "\n".join(
        line for line in body.splitlines()
        if line.strip().upper() not in ("BEGIN;", "COMMIT;")
    ) + "\n"


# ── static guards ───────────────────────────────────────────────────────────

def test_migration_is_v228_and_additive():
    assert V228.is_file(), f"missing {V228}"
    code = code_of(V228.read_text(encoding="utf-8"))
    assert "V228" in V228.name
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    assert "CREATE TABLE IF NOT EXISTS" in code
    assert "CREATE OR REPLACE FUNCTION" in code


def test_pipeline_surfaces_are_untouched():
    code = code_of(V228.read_text(encoding="utf-8"))
    for surface in (
        "nebula.implementation_plans",
        "vision.tickets",
        "execution.requests",
        "conduit-mcp",
        "execution_worker",
        "admission_subscriber",
    ):
        assert surface not in code, f"migration touches protected surface: {surface}"


def test_claim_and_outcome_authority_is_present():
    code = code_of(V228.read_text(encoding="utf-8"))
    for fn in (
        "work_request_claim_next",
        "work_request_claim_bind_job",
        "work_request_outcome_record",
        "work_request_claim_release",
        "work_request_followup_create",
    ):
        assert f"FUNCTION resolution.{fn}" in code
    assert "FOR UPDATE OF wr SKIP LOCKED" in code
    assert "claim_already_bound" in code
    assert "job_already_bound" in code
    assert "outcome_exists" in code
    assert "followup_exists" in code


def test_exactly_one_followup_index_is_partial_on_outcome_id():
    code = code_of(V228.read_text(encoding="utf-8"))
    assert "uq_work_request_edge_caused_outcome" in code
    assert "metadata->>'outcome_id'" in code
    assert "WHERE edge_type = 'caused_followup'" in code


def test_outcome_registry_is_seeded_and_extensible():
    code = code_of(V228.read_text(encoding="utf-8"))
    assert "work_request_outcome_type" in code
    for outcome in ("completed", "blocked", "failed"):
        assert f"('{outcome}'" in code


# ── DB helpers ──────────────────────────────────────────────────────────────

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


def catalog(db: str) -> dict[str, int]:
    return {
        "relations": int(psql(db, """
            select count(*) from pg_class c join pg_namespace n on n.oid=c.relnamespace
             where n.nspname in ('resolution','tackle')
        """)),
        "columns": int(psql(db, """
            select count(*) from information_schema.columns
             where table_schema in ('resolution','tackle')
        """)),
        "indexes": int(psql(db, """
            select count(*) from pg_indexes
             where schemaname in ('resolution','tackle')
        """)),
        "functions": int(psql(db, """
            select count(*) from pg_proc p join pg_namespace n on n.oid=p.pronamespace
             where n.nspname='resolution'
        """)),
    }


@pytest.fixture
def db():
    name = f"e2e_wr_lane_v228_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", name], env=ENV, capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert created.returncode == 0, "cannot create throwaway DB"
    seeded = apply_script(name, SKELETON)
    assert seeded.returncode == 0, f"skeleton failed: {seeded.stderr}"
    try:
        yield name
    finally:
        subprocess.run(
            ["dropdb", "-w", name], env=ENV, capture_output=True,
            stdin=subprocess.DEVNULL,
        )


@pytest.fixture
def migrated(db):
    result = apply_script(db, V228.read_text(encoding="utf-8"))
    assert result.returncode == 0, f"apply failed: {result.stderr}"
    return db


def insert_request(db: str, *, status: str = "APPROVED", role: str = "devops",
                   title: str = "Parity check", kind: str = "attestation") -> str:
    request_id = str(uuid.uuid4())
    psql(db, f"""
        insert into resolution.work_request
          (id, title, description, business_status, request_kind, context)
        values
          ('{request_id}', '{title}', 'Compare payloads.', '{status}', '{kind}',
           '{{"objective":"Compare payloads.","acceptance_criteria":["Record evidence"]}}'::jsonb);
        insert into resolution.request_role_eligibility (request_id, role)
        values ('{request_id}', '{role}');
    """)
    return request_id


def claim(db: str, role: str = "devops", lease: int = 60) -> dict[str, str]:
    row = psql(db, f"""
        select claim_id, request_id, role, prior_business_status
          from resolution.work_request_claim_next('{role}', {lease})
    """)
    assert row, "expected a claim"
    claim_id, request_id, claimed_role, prior = row.split("|")
    return {
        "claim_id": claim_id,
        "request_id": request_id,
        "role": claimed_role,
        "prior": prior,
    }


def bind(db: str, claim_id: str, job_id: str = "job-1", role: str = "devops"):
    psql(db, f"select resolution.work_request_claim_bind_job('{claim_id}', '{job_id}', '{role}')")


def record_outcome(db: str, c: dict[str, str], job_id: str = "job-1",
                   outcome_type: str = "completed", summary: str = "done") -> str:
    return psql(db, f"""
        select resolution.work_request_outcome_record(
          '{c["request_id"]}'::uuid, '{c["claim_id"]}'::uuid, '{job_id}',
          '{c["role"]}', '{outcome_type}', '{summary}',
          '{{"matched":1}}'::jsonb, null
        )
    """)


def settled_outcome(db: str) -> tuple[dict[str, str], str]:
    insert_request(db)
    c = claim(db)
    bind(db, c["claim_id"])
    return c, record_outcome(db, c)


# ── apply / idempotence / rollback ─────────────────────────────────────────

def test_double_apply_is_idempotent_and_rollback_is_clean(db):
    before = catalog(db)
    body = without_transaction(V228.read_text(encoding="utf-8"))
    rolled = apply_script(db, f"BEGIN;\n{body}\n{body}\nROLLBACK;\n")
    assert rolled.returncode == 0, f"double apply failed: {rolled.stderr}"
    assert catalog(db) == before


def test_committed_apply_creates_objects_and_seeds_registry(migrated):
    assert psql(migrated, "select to_regclass('resolution.work_request_claim')::text") \
        == "resolution.work_request_claim"
    assert psql(migrated, "select to_regclass('resolution.work_request_outcome')::text") \
        == "resolution.work_request_outcome"
    assert psql(migrated, "select to_regclass('tackle.workrequest_lane')::text") \
        == "tackle.workrequest_lane"
    assert psql(migrated, """
        select count(*) from resolution.work_request_outcome_type
         where outcome_type in ('completed','blocked','failed')
    """) == "3"


# ── claim / bind / outcome / release ───────────────────────────────────────

def test_claim_binds_job_and_outcome_settles_request(migrated):
    request_id = insert_request(migrated)
    c = claim(migrated)
    assert c["request_id"] == request_id
    assert c["prior"] == "APPROVED"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{request_id}'") \
        == "DISPATCHED"

    bind(migrated, c["claim_id"])
    assert psql(migrated, f"select harness_job_id from resolution.work_request_claim where id='{c['claim_id']}'") \
        == "job-1"

    outcome_id = record_outcome(migrated, c)
    assert outcome_id
    assert psql(migrated, f"select state from resolution.work_request_claim where id='{c['claim_id']}'") \
        == "COMPLETED"
    assert psql(migrated, f"select business_status || '|' || (consumed_at is not null) from resolution.work_request where id='{request_id}'") \
        == "COMPLETED|true"
    assert psql(migrated, f"select count(*) from resolution.work_request_outcome where claim_id='{c['claim_id']}'") \
        == "1"

    message = psql(migrated, f"""
        select resolution.work_request_outcome_record(
          '{request_id}'::uuid, '{c["claim_id"]}'::uuid, 'job-1', 'devops',
          'completed', 'again', '{{}}'::jsonb, null
        )
    """, expect_fail=True)
    assert "claim_not_active" in message


def test_outcome_refuses_a_duplicate_outcome_on_an_active_claim(migrated):
    insert_request(migrated)
    c = claim(migrated)
    bind(migrated, c["claim_id"])
    psql(migrated, f"""
        insert into resolution.work_request_outcome
          (request_id, claim_id, harness_job_id, role, outcome_type, summary, evidence)
        values ('{c["request_id"]}', '{c["claim_id"]}', 'job-1', 'devops',
                'completed', 'manual', '{{}}'::jsonb)
    """)
    message = psql(migrated, f"""
        select resolution.work_request_outcome_record(
          '{c["request_id"]}'::uuid, '{c["claim_id"]}'::uuid, 'job-1', 'devops',
          'completed', 'again', '{{}}'::jsonb, null
        )
    """, expect_fail=True)
    assert "outcome_exists" in message


def test_claim_next_is_role_targeted_and_skips_active_claim(migrated):
    insert_request(migrated, role="builder", title="Builder only")
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"

    request_id = insert_request(migrated, role="devops", title="Devops target")
    c = claim(migrated)
    assert c["request_id"] == request_id
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"


def test_release_restores_prior_status_and_refuses_second_release(migrated):
    request_id = insert_request(migrated)
    c = claim(migrated)
    psql(migrated, f"select resolution.work_request_claim_release('{c['claim_id']}', 'launch_failed')")

    assert psql(migrated, f"select state || '|' || release_reason from resolution.work_request_claim where id='{c['claim_id']}'") \
        == "RELEASED|launch_failed"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{request_id}'") \
        == "APPROVED"

    message = psql(migrated, f"select resolution.work_request_claim_release('{c['claim_id']}', 'launch_failed')", expect_fail=True)
    assert "claim_not_active" in message


def test_expired_lease_release_marks_expired(migrated):
    request_id = insert_request(migrated)
    c = claim(migrated)
    psql(migrated, f"""
        update resolution.work_request_claim
           set lease_expires_at = now() - interval '1 minute'
         where id = '{c['claim_id']}'
    """)
    psql(migrated, f"select resolution.work_request_claim_release('{c['claim_id']}', 'lease_expired')")

    assert psql(migrated, f"select state from resolution.work_request_claim where id='{c['claim_id']}'") \
        == "EXPIRED"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{request_id}'") \
        == "APPROVED"


def test_blocked_by_edge_prevents_claim_until_blocker_completes(migrated):
    blocker_id = insert_request(migrated, status="DRAFT", role="builder", title="Blocker")
    target_id = insert_request(migrated, title="Blocked target")
    psql(migrated, f"""
        insert into resolution.work_request_edge
          (parent_work_request_id, child_work_request_id, edge_type, metadata)
        values ('{target_id}', '{blocker_id}', 'blocked_by', '{{}}'::jsonb)
    """)
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"

    psql(migrated, f"update resolution.work_request set business_status='COMPLETED', consumed_at=now() where id='{blocker_id}'")
    c = claim(migrated)
    assert c["request_id"] == target_id


def test_bind_rejects_wrong_role_and_double_bind(migrated):
    insert_request(migrated)
    c = claim(migrated)
    message = psql(migrated, f"select resolution.work_request_claim_bind_job('{c['claim_id']}', 'job-1', 'builder')", expect_fail=True)
    assert "role_mismatch" in message

    bind(migrated, c["claim_id"], "job-1")
    message = psql(migrated, f"select resolution.work_request_claim_bind_job('{c['claim_id']}', 'job-2', 'devops')", expect_fail=True)
    assert "claim_already_bound" in message

    insert_request(migrated, title="Second request")
    c2 = claim(migrated)
    message = psql(migrated, f"select resolution.work_request_claim_bind_job('{c2['claim_id']}', 'job-1', 'devops')", expect_fail=True)
    assert "job_already_bound" in message


# ── follow-up ──────────────────────────────────────────────────────────────

def test_followup_creates_exactly_one_linked_request(migrated):
    source, outcome_id = settled_outcome(migrated)
    followup_id = psql(migrated, f"""
        select resolution.work_request_followup_create(
          '{outcome_id}'::uuid,
          'Follow-up: fix the mismatch',
          'Investigate the one mismatched payload.',
          'devops', 'attestation',
          '["Name the mismatch","Record evidence"]'::jsonb,
          'tester'
        )
    """)
    assert followup_id

    assert psql(migrated, f"""
        select business_status || '|' || request_kind || '|' || created_by
          from resolution.work_request where id='{followup_id}'
    """) == "APPROVED|attestation|tester"
    assert psql(migrated, f"""
        select context->>'objective' || '|' || (context->>'source_outcome_id')
          from resolution.work_request where id='{followup_id}'
    """) == f"Investigate the one mismatched payload.|{outcome_id}"
    assert psql(migrated, f"""
        select role from resolution.request_role_eligibility where request_id='{followup_id}'
    """) == "devops"
    assert psql(migrated, f"""
        select parent_work_request_id || '|' || child_work_request_id || '|' || edge_type
          from resolution.work_request_edge
         where metadata->>'outcome_id' = '{outcome_id}'
    """) == f"{source['request_id']}|{followup_id}|caused_followup"

    message = psql(migrated, f"""
        select resolution.work_request_followup_create(
          '{outcome_id}'::uuid, 'Second', 'Second', 'devops', 'attestation',
          '[]'::jsonb, 'tester'
        )
    """, expect_fail=True)
    assert "followup_exists" in message


def test_followup_rejects_unsettled_source(migrated):
    insert_request(migrated)
    c = claim(migrated)
    bind(migrated, c["claim_id"])
    outcome_id = record_outcome(migrated, c)
    psql(migrated, f"update resolution.work_request set business_status='APPROVED', consumed_at=null where id='{c['request_id']}'")

    message = psql(migrated, f"""
        select resolution.work_request_followup_create(
          '{outcome_id}'::uuid, 'Follow-up', 'Description', 'devops',
          'attestation', '[]'::jsonb, 'tester'
        )
    """, expect_fail=True)
    assert "source_not_settled" in message


def test_followup_rejects_unknown_role_and_kind(migrated):
    _, outcome_id = settled_outcome(migrated)
    message = psql(migrated, f"""
        select resolution.work_request_followup_create(
          '{outcome_id}'::uuid, 'Follow-up', 'Description', 'not-a-role',
          'attestation', '[]'::jsonb, 'tester'
        )
    """, expect_fail=True)
    assert "role_unknown" in message

    message = psql(migrated, f"""
        select resolution.work_request_followup_create(
          '{outcome_id}'::uuid, 'Follow-up', 'Description', 'devops',
          'not-a-kind', '[]'::jsonb, 'tester'
        )
    """, expect_fail=True)
    assert "request_kind_unknown" in message
