#!/usr/bin/env python3
"""Guards and functional tests for V229 (atomic WorkRequest outcome + follow-up).

V228 split outcome recording and follow-up creation into two SQL operations.
V229 adds resolution.work_request_outcome_record_with_followup(...), which
performs both in one SQL statement. Any follow-up failure rolls back the
outcome insert and the claim/request settlement, so a retry can record the
outcome again instead of hitting outcome_exists.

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
INSERT INTO tackle.roles (name) VALUES
  ('devops'), ('builder'), ('reviewer'), ('inspector'), ('analyst'),
  ('architect'), ('planner');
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


def test_migration_is_v229_additive_and_defines_atomic_function():
    assert V229.is_file(), f"missing {V229}"
    code = code_of(V229.read_text(encoding="utf-8"))
    assert "V229" in V229.name
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    assert "CREATE OR REPLACE FUNCTION resolution.work_request_outcome_record_with_followup" in code
    assert "resolution.work_request_outcome_record(" in code
    assert "resolution.work_request_followup_create(" in code
    assert "IF p_outcome_type = 'completed' THEN" in code
    assert "EXCEPTION" not in code.upper(), "follow-up errors must propagate and roll back"


def test_v230_migration_is_additive_and_keeps_loop_guard():
    assert V230.is_file(), f"missing {V230}"
    code = code_of(V230.read_text(encoding="utf-8"))
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    assert "CREATE OR REPLACE FUNCTION resolution.work_request_outcome_record_with_followup" in code
    assert "resolution.work_request_outcome_record(" in code
    assert "resolution.work_request_followup_create(" in code
    assert "lower(btrim(v_role)) = lower(btrim(COALESCE(p_role, '')))" in code
    assert "v_followup_id := NULL" in code
    assert "EXCEPTION" not in code.upper(), "follow-up errors must propagate and roll back"


def test_v230_does_not_touch_pipeline_surfaces():
    code = code_of(V230.read_text(encoding="utf-8"))
    for surface in (
        "nebula.implementation_plans",
        "vision.tickets",
        "execution.requests",
    ):
        assert surface not in code, f"migration touches protected surface: {surface}"


def test_v231_migration_is_additive_and_stores_evidence_and_live_urls():
    assert V231.is_file(), f"missing {V231}"
    code = code_of(V231.read_text(encoding="utf-8"))
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    assert "CREATE OR REPLACE FUNCTION resolution.work_request_followup_create" in code
    assert "source_outcome_evidence" in code
    assert "live_urls" in code
    assert "resolution.work_request_evidence_urls" in code
    for surface in (
        "nebula.implementation_plans",
        "vision.tickets",
        "execution.requests",
    ):
        assert surface not in code, f"migration touches protected surface: {surface}"


def test_pipeline_surfaces_are_untouched():
    code = code_of(V229.read_text(encoding="utf-8"))
    for surface in (
        "nebula.implementation_plans",
        "vision.tickets",
        "execution.requests",
        "conduit-mcp",
        "execution_worker",
        "admission_subscriber",
    ):
        assert surface not in code, f"migration touches protected surface: {surface}"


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
    name = f"e2e_wr_lane_v229_{os.getpid()}_{uuid.uuid4().hex[:6]}"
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
    for path in (V228, V229, V230, V231):
        result = apply_script(db, path.read_text(encoding="utf-8"))
        assert result.returncode == 0, f"apply {path.name} failed: {result.stderr}"
    return db


def insert_request(db: str, *, role: str = "devops",
                   title: str = "Parity check") -> str:
    request_id = str(uuid.uuid4())
    psql(db, f"""
        insert into resolution.work_request
          (id, title, description, business_status, request_kind, context)
        values
          ('{request_id}', '{title}', 'Compare payloads.', 'APPROVED',
           'attestation',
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


def record_atomic_outcome(db: str, c: dict[str, str], job_id: str = "job-1",
                          outcome_type: str = "completed", summary: str = "done",
                          suggested_role: str | None = None,
                          evidence: str = '{"matched":1}') -> tuple[str, str]:
    suggested = "null" if suggested_role is None else f"'{suggested_role}'"
    row = psql(db, f"""
        select outcome_id || '|' || coalesce(followup_id::text, '')
          from resolution.work_request_outcome_record_with_followup(
            '{c["request_id"]}'::uuid, '{c["claim_id"]}'::uuid, '{job_id}',
            '{c["role"]}', '{outcome_type}', '{summary}',
            '{evidence}'::jsonb, {suggested}
          )
    """)
    assert row, "expected an outcome row"
    outcome_id, followup_id = row.split("|")
    return outcome_id, followup_id


# ── apply / idempotence ─────────────────────────────────────────────────────


def test_double_apply_is_idempotent_and_rollback_is_clean(db):
    v228 = apply_script(db, V228.read_text(encoding="utf-8"))
    assert v228.returncode == 0, f"V228 apply failed: {v228.stderr}"
    before = catalog(db)
    body = without_transaction(V229.read_text(encoding="utf-8"))
    rolled = apply_script(db, f"BEGIN;\n{body}\n{body}\nROLLBACK;\n")
    assert rolled.returncode == 0, f"double apply failed: {rolled.stderr}"
    assert catalog(db) == before


def test_committed_apply_adds_atomic_function(migrated):
    assert psql(migrated, """
        select count(*)
          from pg_proc p
          join pg_namespace n on n.oid = p.pronamespace
         where n.nspname = 'resolution'
           and p.proname = 'work_request_outcome_record_with_followup'
    """) == "1"


# ── atomic completed outcome + follow-up ────────────────────────────────────


def test_completed_outcome_creates_one_outcome_and_one_linked_followup(migrated):
    request_id = insert_request(migrated, role="devops")
    c = claim(migrated, role="devops")
    bind(migrated, c["claim_id"], role="devops")
    outcome_id, followup_id = record_atomic_outcome(
        migrated, c, summary="Parity check completed: 0 mismatches.",
        suggested_role="builder",
    )
    assert outcome_id and followup_id

    assert psql(migrated, f"""
        select state from resolution.work_request_claim where id='{c["claim_id"]}'
    """) == "COMPLETED"
    assert psql(migrated, f"""
        select business_status || '|' || (consumed_at is not null)
          from resolution.work_request where id='{request_id}'
    """) == "COMPLETED|true"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_outcome
         where claim_id='{c["claim_id"]}'
    """) == "1"

    assert psql(migrated, f"""
        select business_status || '|' || request_kind || '|' || created_by
               || '|' || title
          from resolution.work_request where id='{followup_id}'
    """) == "APPROVED|build|devops|Follow-up: Parity check completed: 0 mismatches."
    assert psql(migrated, f"""
        select context->>'objective' from resolution.work_request
         where id='{followup_id}'
    """) == (
        f"Parity check completed: 0 mismatches.\n\n"
        f"Source WorkRequest: {request_id}\nOutcome: {outcome_id}"
    )
    assert psql(migrated, f"""
        select context->>'source_outcome_id' from resolution.work_request
         where id='{followup_id}'
    """) == outcome_id
    assert psql(migrated, f"""
        select jsonb_array_length(context->'acceptance_criteria') || '|'
               || (context->'acceptance_criteria'->>0) || '|'
               || (context->'acceptance_criteria'->>1)
          from resolution.work_request where id='{followup_id}'
    """) == (
        f"2|Complete the follow-up work from outcome {outcome_id}.|"
        "Record a typed outcome for this follow-up WorkRequest."
    )
    assert psql(migrated, f"""
        select role from resolution.request_role_eligibility
         where request_id='{followup_id}'
    """) == "builder"
    assert psql(migrated, f"""
        select parent_work_request_id || '|' || child_work_request_id || '|'
               || edge_type || '|' || (metadata->>'outcome_id') || '|'
               || (metadata->>'created_by')
          from resolution.work_request_edge
         where metadata->>'outcome_id' = '{outcome_id}'
    """) == f"{request_id}|{followup_id}|caused_followup|{outcome_id}|devops"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_edge
         where metadata->>'outcome_id' = '{outcome_id}'
    """) == "1"


def test_followup_context_includes_source_outcome_evidence_and_live_urls(migrated):
    request_id = insert_request(migrated, role="devops")
    c = claim(migrated, role="devops")
    bind(migrated, c["claim_id"], role="devops")
    list_url = "http://localhost:3101/api/work-requests?status=CANCELLED"
    detail_url = "http://localhost:3101/api/work-requests/468aa85c-8b75-44ea-885f-2d5ca9dfdcf2"
    nested_url = "https://example.test/reports/parity"
    evidence = (
        '{"counts":{"matched":4,"mismatched":0},"list_url":"' + list_url
        + '","detail_url":"' + detail_url
        + '","nested":{"report_url":"' + nested_url + '"}}'
    )
    outcome_id, followup_id = record_atomic_outcome(
        migrated, c, summary="Parity check clean: 4 matched.",
        suggested_role="reviewer", evidence=evidence,
    )
    assert outcome_id and followup_id

    assert psql(migrated, f"""
        select (context->>'source_outcome_id') || '|' ||
               (context->>'source_work_request_id') || '|' ||
               (context->>'source_outcome_role') || '|' ||
               (context->>'source_outcome_type') || '|' ||
               (context->>'source_outcome_summary')
          from resolution.work_request where id='{followup_id}'
    """) == f"{outcome_id}|{request_id}|devops|completed|Parity check clean: 4 matched."
    assert psql(migrated, f"""
        select context->'source_outcome_evidence' = '{evidence}'::jsonb
          from resolution.work_request where id='{followup_id}'
    """) == "t"
    assert psql(migrated, f"""
        select jsonb_array_length(context->'live_urls')
          from resolution.work_request where id='{followup_id}'
    """) == "3"
    assert psql(migrated, f"""
        select (context->'live_urls' ? '{list_url}') || '|' ||
               (context->'live_urls' ? '{detail_url}') || '|' ||
               (context->'live_urls' ? '{nested_url}')
          from resolution.work_request where id='{followup_id}'
    """) == "true|true|true"


def test_followup_prompt_renders_source_outcome_evidence_and_live_urls_end_to_end(migrated):
    request_id = insert_request(migrated, role="devops")
    c = claim(migrated, role="devops")
    bind(migrated, c["claim_id"], role="devops")
    list_url = "http://localhost:3101/api/work-requests?status=CANCELLED"
    detail_url = "http://localhost:3101/api/work-requests/468aa85c-8b75-44ea-885f-2d5ca9dfdcf2"
    evidence = json.dumps({
        "list_url": list_url,
        "detail_url": detail_url,
        "counts": {"matched": 4, "mismatched": 0, "unreadable": 0},
    })
    outcome_id, followup_id = record_atomic_outcome(
        migrated, c, summary="Parity check clean: 4 matched.",
        suggested_role="reviewer", evidence=evidence,
    )
    assert outcome_id and followup_id

    row = psql(migrated, """
        select row_to_json(t)::text from (
          select claim_id, request_id, role, title, description, context,
                 constraints, request_kind, prior_business_status, lease_expires_at
            from resolution.work_request_claim_next('reviewer', 900)
        ) t
    """)
    followup_claim = json.loads(row)
    assert followup_claim["request_id"] == followup_id

    sys.path.insert(0, str(REPO_ROOT / "python"))
    from tackle import workrequest_lane as lane

    prompt = lane.build_prompt("reviewer", followup_claim)
    assert f"Source outcome: {outcome_id}" in prompt
    assert "Source outcome summary: Parity check clean: 4 matched." in prompt
    assert "Source outcome evidence:" in prompt
    assert '"matched": 4' in prompt
    assert "Live URLs:" in prompt
    assert f"- {list_url}" in prompt
    assert f"- {detail_url}" in prompt


def test_self_role_followup_is_suppressed_for_completed_attestation(migrated):
    for index, suggested in enumerate((None, "reviewer", "Reviewer")):
        request_id = insert_request(
            migrated, role="reviewer", title=f"Attestation work {index}"
        )
        job_id = f"job-reviewer-{index}"
        c = claim(migrated, role="reviewer")
        bind(migrated, c["claim_id"], job_id=job_id, role="reviewer")
        outcome_id, followup_id = record_atomic_outcome(
            migrated, c, job_id=job_id,
            summary=f"Attestation verified {index}", suggested_role=suggested,
        )
        assert outcome_id
        assert followup_id == "", "self-role follow-up must not be created"

        assert psql(migrated, f"""
            select state from resolution.work_request_claim
             where id='{c["claim_id"]}'
        """) == "COMPLETED"
        assert psql(migrated, f"""
            select business_status || '|' || (consumed_at is not null)
              from resolution.work_request where id='{request_id}'
        """) == "COMPLETED|true"
        assert psql(migrated, f"""
            select count(*) from resolution.work_request
             where context->>'source_outcome_id' = '{outcome_id}'
        """) == "0"
        assert psql(migrated, f"""
            select count(*) from resolution.work_request_edge
             where metadata->>'outcome_id' = '{outcome_id}'
        """) == "0"


def test_reviewer_completed_outcome_can_still_route_to_a_different_role(migrated):
    request_id = insert_request(migrated, role="reviewer", title="Review failed")
    c = claim(migrated, role="reviewer")
    bind(migrated, c["claim_id"], job_id="job-reviewer-builder", role="reviewer")
    outcome_id, followup_id = record_atomic_outcome(
        migrated, c, job_id="job-reviewer-builder",
        summary="Found a regression to fix", suggested_role="builder",
    )
    assert outcome_id and followup_id
    assert psql(migrated, f"""
        select business_status || '|' || request_kind || '|' || created_by
          from resolution.work_request where id='{followup_id}'
    """) == "APPROVED|build|reviewer"
    assert psql(migrated, f"""
        select role from resolution.request_role_eligibility
         where request_id='{followup_id}'
    """) == "builder"
    assert psql(migrated, f"""
        select parent_work_request_id || '|' || child_work_request_id
          from resolution.work_request_edge
         where metadata->>'outcome_id' = '{outcome_id}'
    """) == f"{request_id}|{followup_id}"


def test_role_mapping_uses_attestation_for_reviewer_and_decision_for_architect(migrated):
    cases = (
        ("builder", "reviewer", "reviewer", "attestation"),
        ("devops", "architect", "architect", "decision"),
    )
    for source_role, suggested_role, expected_role, expected_kind in cases:
        request_id = insert_request(migrated, role=source_role, title=f"{source_role} work")
        c = claim(migrated, role=source_role)
        bind(migrated, c["claim_id"], job_id=f"job-{source_role}", role=source_role)
        outcome_id, followup_id = record_atomic_outcome(
            migrated, c, job_id=f"job-{source_role}",
            summary=f"Work from {source_role}", suggested_role=suggested_role,
        )
        assert outcome_id and followup_id
        assert psql(migrated, f"""
            select business_status || '|' || request_kind || '|' || created_by
                   || '|' || title
              from resolution.work_request where id='{followup_id}'
        """) == (
            f"APPROVED|{expected_kind}|{source_role}|Follow-up: Work from {source_role}"
        )
        assert psql(migrated, f"""
            select role from resolution.request_role_eligibility
             where request_id='{followup_id}'
        """) == expected_role
        assert psql(migrated, f"""
            select parent_work_request_id || '|' || child_work_request_id
              from resolution.work_request_edge
             where metadata->>'outcome_id' = '{outcome_id}'
        """) == f"{request_id}|{followup_id}"


# ── failure atomicity and retry ─────────────────────────────────────────────


def test_followup_failure_rolls_back_outcome_and_retry_succeeds(migrated):
    request_id = insert_request(migrated, role="devops")
    c = claim(migrated, role="devops")
    bind(migrated, c["claim_id"], role="devops")

    message = psql(migrated, f"""
        select * from resolution.work_request_outcome_record_with_followup(
          '{request_id}'::uuid, '{c["claim_id"]}'::uuid, 'job-1', 'devops',
          'completed', 'Follow-up target is invalid', '{{"matched":1}}'::jsonb,
          'ghost-role'
        )
    """, expect_fail=True)
    assert "role_unknown" in message

    assert psql(migrated, f"""
        select count(*) from resolution.work_request_outcome
         where request_id='{request_id}'
    """) == "0"
    assert psql(migrated, f"""
        select state from resolution.work_request_claim where id='{c["claim_id"]}'
    """) == "ACTIVE"
    assert psql(migrated, f"""
        select business_status || '|' || (consumed_at is not null)
          from resolution.work_request where id='{request_id}'
    """) == "DISPATCHED|false"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_edge
         where parent_work_request_id='{request_id}'
           and edge_type='caused_followup'
    """) == "0"
    assert psql(migrated, "select count(*) from resolution.work_request") == "1"

    outcome_id, followup_id = record_atomic_outcome(
        migrated, c, summary="Retry after fixing role", suggested_role="reviewer"
    )
    assert outcome_id and followup_id
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_outcome
         where claim_id='{c["claim_id"]}'
    """) == "1"
    assert psql(migrated, f"""
        select business_status || '|' || request_kind || '|' || created_by
          from resolution.work_request where id='{followup_id}'
    """) == "APPROVED|attestation|devops"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_edge
         where metadata->>'outcome_id' = '{outcome_id}'
    """) == "1"


def test_blocked_and_failed_outcomes_settle_without_followup(migrated):
    cases = (("blocked", "job-1"), ("failed", "job-2"))
    for outcome_type, job_id in cases:
        request_id = insert_request(
            migrated, role="devops", title=f"{outcome_type} work"
        )
        c = claim(migrated, role="devops")
        bind(migrated, c["claim_id"], job_id=job_id, role="devops")
        outcome_id, followup_id = record_atomic_outcome(
            migrated, c, job_id=job_id, outcome_type=outcome_type,
            summary=f"{outcome_type} summary", suggested_role="architect",
        )
        assert outcome_id
        assert followup_id == ""

        assert psql(migrated, f"""
            select state from resolution.work_request_claim
             where id='{c["claim_id"]}'
        """) == "COMPLETED"
        assert psql(migrated, f"""
            select business_status || '|' || (consumed_at is not null)
              from resolution.work_request where id='{request_id}'
        """) == "COMPLETED|true"
        assert psql(migrated, f"""
            select count(*) from resolution.work_request_outcome
             where claim_id='{c["claim_id"]}'
        """) == "1"
        assert psql(migrated, f"""
            select count(*) from resolution.work_request
             where context->>'source_outcome_id' = '{outcome_id}'
        """) == "0"
        assert psql(migrated, f"""
            select count(*) from resolution.work_request_edge
             where metadata->>'outcome_id' = '{outcome_id}'
        """) == "0"
