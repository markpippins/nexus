#!/usr/bin/env python3
"""Guards and functional tests for V235 (WorkRequest durable blocking).

V235 defines blocked/failed outcomes as non-terminal: the claim is
released with reason outcome_blocked/outcome_failed and the WorkRequest
returns to its prior status unconsumed, while completed still settles
and consumes. It adds resolution.work_request_blocked_by_create with
duplicate-edge and cycle protection, and lets
resolution.work_request_claim_release accept 'task_unresolved' (the
reason the Campaign 1 Python lane passes when a named Tackle task
cannot be resolved).

The fixtures apply V228 through V234 in order, then V235. Every client
call passes -w and DEVNULL stdin so a password prompt fails instead of
hanging CI.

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

V235 = REPO_ROOT / "sql" / "V235__workrequest_durable_blocking.sql"
PREREQUISITES = [
    REPO_ROOT / "sql" / "V228__workrequest_lane_claim_outcome.sql",
    REPO_ROOT / "sql" / "V229__workrequest_outcome_atomic_followup.sql",
    REPO_ROOT / "sql" / "V230__workrequest_no_self_followup.sql",
    REPO_ROOT / "sql" / "V233__workrequest_dead_letter.sql",
    REPO_ROOT / "sql" / "V234__workrequest_requeue_support.sql",
]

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

def test_migration_is_v235_and_additive():
    assert V235.is_file(), f"missing {V235}"
    code = code_of(V235.read_text(encoding="utf-8"))
    assert "V235" in V235.name
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    assert "CREATE OR REPLACE FUNCTION" in code
    for fn in (
        "work_request_outcome_record",
        "work_request_claim_release",
        "work_request_blocked_by_create",
    ):
        assert f"FUNCTION resolution.{fn}" in code


def test_pipeline_surfaces_are_untouched():
    code = code_of(V235.read_text(encoding="utf-8"))
    for surface in (
        "nebula.implementation_plans",
        "vision.tickets",
        "execution.requests",
        "conduit-mcp",
        "execution_worker",
        "admission_subscriber",
    ):
        assert surface not in code, f"migration touches protected surface: {surface}"


def test_blocking_authority_is_present():
    code = code_of(V235.read_text(encoding="utf-8"))
    assert "outcome_blocked" in code
    assert "outcome_failed" in code
    for reason in ("blocked_by_exists", "blocked_by_cycle", "blocked_by_self",
                   "blocked_request_settled", "blocker_already_resolved",
                   "task_unresolved"):
        assert reason in code, f"missing refusal reason: {reason}"
    assert "uq_work_request_edge_blocked_by_active" in code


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


@pytest.fixture
def db():
    name = f"e2e_wr_block_v235_{os.getpid()}_{uuid.uuid4().hex[:6]}"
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
    for script in PREREQUISITES + [V235]:
        result = apply_script(db, script.read_text(encoding="utf-8"))
        assert result.returncode == 0, f"apply {script.name} failed: {result.stderr}"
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


def record_outcome_with_followup(db: str, c: dict[str, str], job_id: str,
                               outcome_type: str, suggested_role: str | None) -> str:
    suggested = f"'{suggested_role}'" if suggested_role else "null"
    return psql(db, f"""
        select outcome_id || '|' || coalesce(followup_id::text, 'null')
          from resolution.work_request_outcome_record_with_followup(
            '{c["request_id"]}'::uuid, '{c["claim_id"]}'::uuid, '{job_id}',
            '{c["role"]}', '{outcome_type}', 'done',
            '{{"matched":1}}'::jsonb, {suggested}
          )
    """)


def complete_existing(db: str, request_id: str, role: str, job_id: str):
    c = claim(db, role=role)
    assert c["request_id"] == request_id
    bind(db, c["claim_id"], job_id=job_id, role=role)
    record_outcome(db, c, job_id=job_id)
    assert psql(db, f"select business_status from resolution.work_request where id='{request_id}'") == "COMPLETED"


def blocked_by(db: str, blocked: str, blocker: str, by: str = "tester") -> str:
    return psql(db, f"""
        select resolution.work_request_blocked_by_create(
          '{blocked}'::uuid, '{blocker}'::uuid, '{by}'
        )
    """)


# ── apply / idempotence ─────────────────────────────────────────────────────

def test_double_apply_is_idempotent(migrated):
    body = without_transaction(V235.read_text(encoding="utf-8"))
    rolled = apply_script(migrated, f"BEGIN;\n{body}\n{body}\nROLLBACK;\n")
    assert rolled.returncode == 0, f"re-apply failed: {rolled.stderr}"


# ── blocked / failed are non-terminal ───────────────────────────────────────

def test_blocked_outcome_leaves_request_unconsumed_and_resumable(migrated):
    request_id = insert_request(migrated)
    c = claim(migrated)
    bind(migrated, c["claim_id"])
    outcome_id = record_outcome(migrated, c, outcome_type="blocked", summary="needs decision")
    assert outcome_id
    assert psql(migrated, f"select state || '|' || release_reason from resolution.work_request_claim where id='{c['claim_id']}'") \
        == "RELEASED|outcome_blocked"
    assert psql(migrated, f"select business_status || '|' || (consumed_at is not null) from resolution.work_request where id='{request_id}'") \
        == "APPROVED|false"

    # Resumable: a fresh claim is available to the originating role.
    c2 = claim(migrated)
    assert c2["request_id"] == request_id
    assert c2["claim_id"] != c["claim_id"]


def test_failed_outcome_leaves_request_unconsumed_and_resumable(migrated):
    request_id = insert_request(migrated)
    c = claim(migrated)
    bind(migrated, c["claim_id"])
    record_outcome(migrated, c, outcome_type="failed", summary="attempt failed")
    assert psql(migrated, f"select state || '|' || release_reason from resolution.work_request_claim where id='{c['claim_id']}'") \
        == "RELEASED|outcome_failed"
    assert psql(migrated, f"select business_status || '|' || (consumed_at is not null) from resolution.work_request where id='{request_id}'") \
        == "APPROVED|false"
    c2 = claim(migrated)
    assert c2["request_id"] == request_id


def test_completed_outcome_still_settles_and_consumes(migrated):
    request_id = insert_request(migrated)
    c = claim(migrated)
    bind(migrated, c["claim_id"])
    record_outcome(migrated, c, outcome_type="completed")
    assert psql(migrated, f"select state from resolution.work_request_claim where id='{c['claim_id']}'") == "COMPLETED"
    assert psql(migrated, f"select business_status || '|' || (consumed_at is not null) from resolution.work_request where id='{request_id}'") \
        == "COMPLETED|true"
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"


def test_blocked_outcome_creates_no_followup_and_no_dead_letter(migrated):
    insert_request(migrated)
    c = claim(migrated)
    bind(migrated, c["claim_id"], job_id="job-1")
    outcome_id, followup_id = record_outcome_with_followup(
        migrated, c, "job-1", "blocked", "builder").split("|")
    assert outcome_id and followup_id == "null"
    assert psql(migrated, "select count(*) from resolution.work_request_edge where edge_type = 'caused_followup'") == "0"
    assert psql(migrated, "select count(*) from resolution.work_request_dead_letter") == "0"


def test_completed_outcome_followup_rules_are_unchanged(migrated):
    # Different role: one atomic follow-up.
    insert_request(migrated)
    c = claim(migrated, role="devops")
    bind(migrated, c["claim_id"], job_id="job-1", role="devops")
    _, followup_id = record_outcome_with_followup(migrated, c, "job-1", "completed", "builder").split("|")
    assert followup_id != "null"
    assert psql(migrated, f"select role from resolution.request_role_eligibility where request_id='{followup_id}'") == "builder"

    # Same role: settles, no follow-up (V230 suppression).
    insert_request(migrated, title="Same role second")
    c2 = claim(migrated, role="devops")
    bind(migrated, c2["claim_id"], job_id="job-2", role="devops")
    _, followup_id = record_outcome_with_followup(migrated, c2, "job-2", "completed", None).split("|")
    assert followup_id == "null"


# ── blocked_by edges: multiple blockers, resolution, duplicates, cycles ────

def test_blocked_by_edge_blocks_claim_until_all_blockers_resolve(migrated):
    blocked_id = insert_request(migrated, title="Blocked parent")
    blocker_a = insert_request(migrated, role="builder", title="Blocker A")
    blocker_b = insert_request(migrated, role="builder", title="Blocker B")
    blocked_by(migrated, blocked_id, blocker_a)
    blocked_by(migrated, blocked_id, blocker_b)

    # Only the blockers are claimable; the blocked parent is not.
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"

    # One blocker completes; the parent is still blocked.
    complete_existing(migrated, blocker_a, "builder", "job-a")
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"

    # Both blockers complete; the parent becomes claimable.
    complete_existing(migrated, blocker_b, "builder", "job-b")
    c = claim(migrated, role="devops")
    assert c["request_id"] == blocked_id


def test_blocker_records_blocked_keeps_parent_blocked(migrated):
    blocked_id = insert_request(migrated, title="Blocked parent")
    blocker_id = insert_request(migrated, role="builder", title="Blocker")
    blocked_by(migrated, blocked_id, blocker_id)

    c = claim(migrated, role="builder")
    assert c["request_id"] == blocker_id
    bind(migrated, c["claim_id"], job_id="job-1", role="builder")
    record_outcome(migrated, c, job_id="job-1", outcome_type="blocked")

    # The blocked blocker is not resolved, so the parent stays blocked.
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"


def test_blocked_by_create_refuses_duplicates_and_cycles(migrated, db):
    a = insert_request(db, title="A", role="devops")
    b = insert_request(db, title="B", role="builder")
    edge_id = blocked_by(db, a, b)
    assert edge_id

    message = psql(db, f"""
        select resolution.work_request_blocked_by_create('{a}'::uuid, '{b}'::uuid, 'tester')
    """, expect_fail=True)
    assert "blocked_by_exists" in message

    message = psql(db, f"""
        select resolution.work_request_blocked_by_create('{b}'::uuid, '{a}'::uuid, 'tester')
    """, expect_fail=True)
    assert "blocked_by_cycle" in message

    message = psql(db, f"""
        select resolution.work_request_blocked_by_create('{a}'::uuid, '{a}'::uuid, 'tester')
    """, expect_fail=True)
    assert "blocked_by_self" in message


def test_blocked_by_create_refuses_settled_requests(migrated):
    blocked_id = insert_request(migrated, title="Open")
    blocker_id = insert_request(migrated, role="builder", title="Blocker")
    psql(migrated, f"update resolution.work_request set business_status='COMPLETED', consumed_at=now() where id='{blocked_id}'")
    message = psql(migrated, f"""
        select resolution.work_request_blocked_by_create('{blocked_id}'::uuid, '{blocker_id}'::uuid, 'tester')
    """, expect_fail=True)
    assert "blocked_request_settled" in message

    open_id = insert_request(migrated, title="Open too")
    message = psql(migrated, f"""
        select resolution.work_request_blocked_by_create('{open_id}'::uuid, '{blocked_id}'::uuid, 'tester')
    """, expect_fail=True)
    assert "blocker_already_resolved" in message


# ── resumption after harness termination ────────────────────────────────────

def test_expired_claim_reclaims_without_losing_blocker_link(migrated):
    blocked_id = insert_request(migrated, title="Blocked parent")
    blocker_id = insert_request(migrated, role="builder", title="Blocker")
    blocked_by(migrated, blocked_id, blocker_id)

    c = claim(migrated, role="builder")
    assert c["request_id"] == blocker_id
    psql(migrated, f"update resolution.work_request_claim set lease_expires_at = now() - interval '1 minute' where id='{c['claim_id']}'")
    psql(migrated, f"select resolution.work_request_claim_release('{c['claim_id']}', 'lease_expired')")

    # The blocker can be reclaimed, and the parent is still blocked.
    c2 = claim(migrated, role="builder")
    assert c2["request_id"] == blocker_id
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"

    # When the reclaimed blocker completes, the parent becomes claimable.
    bind(migrated, c2["claim_id"], job_id="job-2", role="builder")
    record_outcome(migrated, c2, job_id="job-2")
    assert claim(migrated, role="devops")["request_id"] == blocked_id


def test_task_unresolved_release_is_accepted(migrated):
    request_id = insert_request(migrated)
    c = claim(migrated)
    psql(migrated, f"select resolution.work_request_claim_release('{c['claim_id']}', 'task_unresolved')")
    assert psql(migrated, f"select state || '|' || release_reason from resolution.work_request_claim where id='{c['claim_id']}'") \
        == "RELEASED|task_unresolved"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{request_id}'") == "APPROVED"
