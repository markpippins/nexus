#!/usr/bin/env python3
"""Guards and functional tests for V240 (Campaign 7 recovery/observability).

V240 adds:
  * append-only resolution.work_request_recovery_event;
  * resolution.work_request_recovery_sweep(p_actor, p_stale_after):
      - releases expired ACTIVE claims via the existing claim state machine;
      - releases ACTIVE claims bound to terminal harness jobs with mapped
        reasons;
      - owner amendment: releases orphaned ACTIVE claims (missing job row)
        only after p_stale_after since bound/claimed, never immediately;
      - flags stale non-terminal harness jobs and stale ACTIVE role leases
        without mutating those registry rows;
      - replay-safe and single-flight;
  * claimant fencing: bind_revision and the claim revision trigger refuse a
    released/expired claim (outcome and job-bind paths already fence);
  * read-only resolution.work_request_inflight_status view;
  * read-only resolution.work_request_registry_health view.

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

V240 = REPO_ROOT / "sql" / "V240__workrequest_recovery_observability.sql"
PREREQUISITES = [
    REPO_ROOT / "sql" / name
    for name in (
        "V228__workrequest_lane_claim_outcome.sql",
        "V229__workrequest_outcome_atomic_followup.sql",
        "V230__workrequest_no_self_followup.sql",
        "V231__workrequest_followup_prompt_context.sql",
        "V232__work_request_create_role_targeted.sql",
        "V233__workrequest_dead_letter.sql",
        "V234__workrequest_requeue_support.sql",
        "V235__workrequest_durable_blocking.sql",
        "V236__workrequest_decision_ticket.sql",
        "V237__workrequest_revision_refinement.sql",
        "V238__workrequest_admission_governor.sql",
        "V239__workrequest_recursive_budgets.sql",
    )
]

ENV = {
    **os.environ,
    "PGHOST": os.environ.get("PGHOST", "localhost"),
    "PGPORT": os.environ.get("PGPORT", "5432"),
    "PGUSER": os.environ.get("PGUSER", "pguser"),
    "PGPASSWORD": os.environ.get("PGPASSWORD", "pgpass"),
}
PSQL = ("psql", "-w")
PROV = ("'workrequest-lane'", "'lane'", "'lane:1'", "'idem-1'")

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
CREATE UNIQUE INDEX IF NOT EXISTS idx_work_request_edge_active_pair
    ON resolution.work_request_edge
        (parent_work_request_id, child_work_request_id, edge_type)
    WHERE valid_until = 'infinity'::timestamptz;

CREATE TABLE tackle.roles (
  name text PRIMARY KEY
);
INSERT INTO tackle.roles (name) VALUES ('devops'), ('builder'), ('architect');

CREATE TABLE tackle.role_leases (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  role text NOT NULL,
  channel text,
  status text NOT NULL DEFAULT 'ACTIVE'
    CHECK (status IN ('ACTIVE', 'EXPIRED', 'RELEASED')),
  expires_at timestamptz NOT NULL
);

CREATE TABLE nebula.harness_jobs (
  job_id text PRIMARY KEY,
  role text,
  model text,
  model_used text,
  state text NOT NULL DEFAULT 'accepted',
  started_at timestamptz,
  finished_at timestamptz,
  updated_at timestamptz
);

CREATE TABLE resolution.execution_claim (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  claim_key text NOT NULL,
  declared_by text NOT NULL
);

CREATE TABLE resolution.producer_registry (
  producer_id text PRIMARY KEY,
  name text NOT NULL,
  allowed_kinds text[] NOT NULL,
  contract_version_min integer NOT NULL,
  contract_version_max integer NOT NULL,
  state text NOT NULL DEFAULT 'active',
  registered_by text NOT NULL,
  registered_at timestamptz NOT NULL DEFAULT now(),
  retired_at timestamptz
);
INSERT INTO resolution.producer_registry
    (producer_id, name, allowed_kinds, contract_version_min,
     contract_version_max, registered_by)
VALUES
    ('conduit-mcp', 'Conduit MCP',
     ARRAY['plan_create'], 1, 1, 'engineer');

CREATE TABLE resolution.receipt (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  producer_id text NOT NULL REFERENCES resolution.producer_registry (producer_id),
  kind text NOT NULL,
  source_system text NOT NULL,
  source_receipt_id text NOT NULL,
  payload_fingerprint text NOT NULL,
  payload jsonb NOT NULL,
  refs jsonb NOT NULL DEFAULT '{}'::jsonb,
  contract_version integer NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  source_implementation text,
  runtime_route text,
  source_identity text,
  idempotency_key text,
  UNIQUE (source_system, source_receipt_id)
);
CREATE INDEX idx_resolution_receipt_refs ON resolution.receipt USING gin (refs);

CREATE TABLE resolution.ticket (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workflow_ref text NOT NULL,
  role text NOT NULL,
  position integer NOT NULL,
  status text NOT NULL DEFAULT 'open',
  predecessor_receipt_id uuid REFERENCES resolution.receipt (id),
  generation integer NOT NULL DEFAULT 0,
  objective text NOT NULL DEFAULT '',
  contract_version integer NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  source_implementation text,
  runtime_route text,
  source_identity text,
  idempotency_key text,
  UNIQUE (workflow_ref, role, position, generation)
);

CREATE TABLE resolution.ticket_transition (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  ticket_id uuid NOT NULL REFERENCES resolution.ticket (id),
  input_receipt_id uuid REFERENCES resolution.receipt (id),
  from_status text NOT NULL,
  to_status text NOT NULL,
  fanout_policy_version integer NOT NULL DEFAULT 1,
  outcome_class text NOT NULL,
  payload jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at timestamptz NOT NULL DEFAULT now(),
  source_implementation text,
  runtime_route text,
  source_identity text,
  idempotency_key text,
  UNIQUE (ticket_id, from_status, to_status, input_receipt_id,
          fanout_policy_version)
);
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

def test_migration_is_v240_and_additive():
    assert V240.is_file(), f"missing {V240}"
    code = code_of(V240.read_text(encoding="utf-8"))
    assert "V240" in V240.name
    assert not re.search(r"\b(DROP\s+TABLE|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    text = V240.read_text(encoding="utf-8")
    assert "BEGIN;" in body_of(text)
    assert "COMMIT;" in body_of(text)


def test_protected_surfaces_are_untouched():
    code = code_of(V240.read_text(encoding="utf-8"))
    for surface in (
        "nebula.implementation_plans",
        "vision.tickets",
        "execution.requests",
        "conduit-mcp/src",
        "execution_worker",
        "db_adapter",
        "admission_subscriber",
    ):
        assert surface not in code, f"migration touches protected surface: {surface}"
    assert not re.search(
        r"ALTER\s+TABLE\s+resolution\.work_request_(dead_letter|outcome|claim)\b",
        code, re.IGNORECASE,
    )


def test_recovery_and_observability_vocabulary():
    code = code_of(V240.read_text(encoding="utf-8"))
    for token in (
        "work_request_recovery_event",
        "work_request_recovery_sweep",
        "forbid_work_request_recovery_event_mutation",
        "work_request_inflight_status",
        "work_request_registry_health",
        "orphaned_claim",
        "stale_harness_job",
        "stale_role_lease",
        "p_stale_after",
        "claim_not_active",
        "claim_expired",
        "pg_advisory_xact_lock",
    ):
        assert token in code, f"missing vocabulary: {token}"
    # Owner amendment: orphan release must be age-gated by p_stale_after.
    assert "COALESCE(c.bound_at, c.claimed_at) <= v_now - p_stale_after" in code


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
        input=script, env=ENV, capture_output=True, text=True, timeout=120,
    )


@pytest.fixture
def migrated():
    name = f"e2e_wr_recovery_v240_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", name], env=ENV, capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert created.returncode == 0, "cannot create throwaway DB"
    seeded = apply_script(name, SKELETON)
    assert seeded.returncode == 0, f"skeleton failed: {seeded.stderr}"
    try:
        for script in PREREQUISITES + [V240]:
            result = apply_script(name, script.read_text(encoding="utf-8"))
            assert result.returncode == 0, f"apply {script.name} failed: {result.stderr}"
        yield name
    finally:
        subprocess.run(
            ["dropdb", "-w", name], env=ENV, capture_output=True,
            stdin=subprocess.DEVNULL,
        )


def q(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def insert_request(db: str, *, status: str = "APPROVED", role: str = "devops",
                   title: str = "Recovery subject",
                   description: str = "Recovery test.",
                   context: dict | None = None) -> str:
    request_id = str(uuid.uuid4())
    ctx = json.dumps(context or {}).replace("'", "''")
    psql(db, f"""
        insert into resolution.work_request
          (id, title, description, business_status, request_kind, context,
           created_by)
        values
          ('{request_id}', {q(title)}, {q(description)}, '{status}', 'build',
           '{ctx}'::jsonb, 'tester');
        insert into resolution.request_role_eligibility (request_id, role)
        values ('{request_id}', '{role}');
    """)
    return request_id


def claim(db: str, role: str = "devops"):
    out = psql(db, f"select claim_id || '|' || request_id from resolution.work_request_claim_next('{role}', 120)")
    if not out:
        return None
    cid, rid = out.split("|")
    return cid, rid


def bind(db: str, claim_id: str, job_id: str, role: str = "devops"):
    psql(db, f"select resolution.work_request_claim_bind_job('{claim_id}', '{job_id}', '{role}')")


def insert_job(db: str, job_id: str, *, state: str = "running",
               role: str = "devops", updated_offset: str = "now()"):
    psql(db, f"""
        insert into nebula.harness_jobs
          (job_id, role, state, started_at, updated_at)
        values
          ({q(job_id)}, {q(role)}, {q(state)}, now(), {updated_offset})
    """)


def sweep(db: str, actor: str = "tester", stale_after: str | None = None):
    interval = "interval '15 minutes'" if stale_after is None else f"interval {q(stale_after)}"
    raw = psql(db, f"""
        select sweep_id || '|' || released_claims || '|' ||
               flagged_stale_jobs || '|' || flagged_stale_leases || '|' ||
               event_count
          from resolution.work_request_recovery_sweep({q(actor)}, {interval})
    """)
    sid, rel, jobs, leases, events = raw.split("|")
    return {
        "sweep_id": sid,
        "released": int(rel),
        "jobs": int(jobs),
        "leases": int(leases),
        "events": int(events),
    }


def open_ticket(db: str, subject: str, generation: int = 0,
                key: str = "idem-ticket") -> str:
    return psql(db, f"""
        select resolution.work_request_decision_ticket_open(
          '{subject}'::uuid, 'Decide the blocked question', 'architect',
          {generation}, {PROV[0]}, {PROV[1]}, {PROV[2]}, {q(key)}
        )
    """)


def record_decision(db: str, ticket: str, *, key: str = "dec-1",
                    decision: str = "approved", rationale: str = "Rationale.",
                    authority_basis: str = '\'{"grant_ref":"grant-1"}\'',
                    commissioning: str | None = None,
                    originating: str | None = None,
                    revision: str | None = None) -> str:
    com = f"'{commissioning}'::uuid" if commissioning else "null"
    ori = f"'{originating}'::uuid" if originating else "null"
    rev = f"'{revision}'::uuid" if revision else "null"
    return psql(db, f"""
        select coalesce(receipt_id::text, 'null') || '|' || status
          from resolution.work_request_decision_record(
            '{ticket}'::uuid, {q(decision)}, {q(rationale)},
            '{{"artifact":"plan#1"}}'::jsonb,
            {authority_basis}::jsonb, 'decide the subject',
            '{{"role":"architect","persona_version":4,"model":"m","harness_job_id":"job-dec","decided_at":"2026-12-18T00:00:00Z"}}'::jsonb,
            {rev}, {com}, {ori}, null, null,
            {q(key)}, {PROV[0]}, {PROV[1]}, {PROV[2]}, {PROV[3]}
          )
    """)


# ── recovery tests ──────────────────────────────────────────────────────────

def test_double_apply_is_idempotent(migrated):
    body = without_transaction(body_of(V240.read_text(encoding="utf-8")))
    rolled = apply_script(migrated, f"BEGIN;\n{body}\nROLLBACK;\n")
    assert rolled.returncode == 0, f"re-apply failed: {rolled.stderr}"


def test_expired_claim_released_and_stale_claimant_fenced(migrated):
    rid = insert_request(migrated, title="Expired claim subject")
    cid, _ = claim(migrated, "devops")
    job = f"job-exp-{uuid.uuid4().hex[:8]}"
    bind(migrated, cid, job, "devops")
    insert_job(migrated, job, state="running")
    psql(migrated, f"""
        update resolution.work_request_claim
           set lease_expires_at = now() - interval '1 minute'
         where id = '{cid}'
    """)

    # Fencing before sweep: an expired lease cannot record an outcome.
    err = psql(migrated, f"""
        select resolution.work_request_outcome_record(
          '{rid}', '{cid}', '{job}', 'devops', 'completed',
          'late', '{{}}'::jsonb, null
        )
    """, expect_fail=True)
    assert "claim_expired" in err

    first = sweep(migrated)
    assert first["released"] == 1
    assert psql(migrated, f"select state || '|' || release_reason from resolution.work_request_claim where id='{cid}'") == "EXPIRED|lease_expired"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{rid}'") == "APPROVED"
    assert psql(migrated, f"select kind || '|' || reason from resolution.work_request_recovery_event where claim_id='{cid}' and action='release'") == "expired_claim|lease_expired"

    # Fencing after release: the stale claimant cannot act under the claim.
    err = psql(migrated, f"""
        select resolution.work_request_outcome_record(
          '{rid}', '{cid}', '{job}', 'devops', 'completed',
          'late', '{{}}'::jsonb, null
        )
    """, expect_fail=True)
    assert "claim_not_active" in err
    new_job = f"job-late-{uuid.uuid4().hex[:8]}"
    err = psql(migrated, f"select resolution.work_request_claim_bind_job('{cid}', '{new_job}', 'devops')", expect_fail=True)
    assert "claim_not_active" in err
    err = psql(migrated, f"select resolution.work_request_claim_bind_revision('{cid}', null)", expect_fail=True)
    assert "claim_not_active" in err

    # Replay is idempotent: nothing released twice, one release event only.
    second = sweep(migrated)
    assert second["released"] == 0
    assert psql(migrated, f"select count(*) from resolution.work_request_recovery_event where claim_id='{cid}' and action='release'") == "1"


def test_terminal_job_claims_release_with_mapped_reasons(migrated):
    # failed -> job_failed
    rid_failed = insert_request(migrated, title="Failed job subject")
    cid_failed, _ = claim(migrated, "devops")
    job_failed = f"job-fail-{uuid.uuid4().hex[:8]}"
    bind(migrated, cid_failed, job_failed, "devops")
    insert_job(migrated, job_failed, state="failed")

    # completed without outcome -> no_outcome
    rid_done = insert_request(migrated, title="Completed job no outcome")
    cid_done, _ = claim(migrated, "devops")
    job_done = f"job-done-{uuid.uuid4().hex[:8]}"
    bind(migrated, cid_done, job_done, "devops")
    insert_job(migrated, job_done, state="completed")

    result = sweep(migrated)
    assert result["released"] == 2
    assert psql(migrated, f"select release_reason from resolution.work_request_claim where id='{cid_failed}'") == "job_failed"
    assert psql(migrated, f"select release_reason from resolution.work_request_claim where id='{cid_done}'") == "no_outcome"
    assert psql(migrated, f"select kind || '|' || reason from resolution.work_request_recovery_event where claim_id='{cid_failed}'") == "terminal_job_claim|job_failed"
    assert psql(migrated, f"select kind || '|' || reason from resolution.work_request_recovery_event where claim_id='{cid_done}'") == "terminal_job_claim|no_outcome"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{rid_failed}'") == "APPROVED"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{rid_done}'") == "APPROVED"


def test_orphan_claim_requires_stale_after_and_is_fenced(migrated):
    rid = insert_request(migrated, title="Orphan subject")
    cid, _ = claim(migrated, "devops")
    missing_job = f"job-missing-{uuid.uuid4().hex[:8]}"
    bind(migrated, cid, missing_job, "devops")  # no nebula.harness_jobs row

    # Missing job row alone must NOT release immediately.
    first = sweep(migrated)
    assert first["released"] == 0
    assert psql(migrated, f"select state from resolution.work_request_claim where id='{cid}'") == "ACTIVE"
    assert psql(migrated, f"select count(*) from resolution.work_request_recovery_event where claim_id='{cid}'") == "0"
    health = psql(migrated, f"""
        select kind || '|' || stale from resolution.work_request_registry_health
         where ref_id = '{cid}'
    """)
    assert health == "orphaned_claim|false"

    # Age beyond custom threshold still protects fresh claims.
    psql(migrated, f"""
        update resolution.work_request_claim
           set claimed_at = now() - interval '20 minutes',
               bound_at = now() - interval '20 minutes'
         where id = '{cid}'
    """)
    not_yet = sweep(migrated, stale_after="1 hour")
    assert not_yet["released"] == 0
    assert psql(migrated, f"select state from resolution.work_request_claim where id='{cid}'") == "ACTIVE"

    # Past the threshold the claim is visibly stale, then releases as no_outcome.
    assert psql(migrated, f"""
        select stale from resolution.work_request_registry_health where ref_id='{cid}'
    """) == "t"
    aged = sweep(migrated)
    assert aged["released"] == 1
    assert psql(migrated, f"select state || '|' || release_reason from resolution.work_request_claim where id='{cid}'") == "RELEASED|no_outcome"
    assert psql(migrated, f"select kind || '|' || reason from resolution.work_request_recovery_event where claim_id='{cid}'") == "orphaned_claim|no_outcome"

    # Stale claimant is fenced after orphan release.
    err = psql(migrated, f"""
        select resolution.work_request_outcome_record(
          '{rid}', '{cid}', '{missing_job}', 'devops', 'completed',
          'late', '{{}}'::jsonb, null
        )
    """, expect_fail=True)
    assert "claim_not_active" in err

    # Replay releases nothing twice.
    again = sweep(migrated)
    assert again["released"] == 0
    assert psql(migrated, f"select count(*) from resolution.work_request_recovery_event where claim_id='{cid}' and action='release'") == "1"


def test_stale_registry_entries_flagged_not_mutated(migrated):
    stale_job = f"job-stale-{uuid.uuid4().hex[:8]}"
    fresh_job = f"job-fresh-{uuid.uuid4().hex[:8]}"
    insert_job(migrated, stale_job, state="running",
               updated_offset="now() - interval '1 hour'")
    insert_job(migrated, fresh_job, state="running")
    psql(migrated, f"""
        insert into tackle.role_leases (role, channel, status, expires_at)
        values ('tester', 'interactive', 'ACTIVE', now() - interval '1 hour'),
               ('engineer', 'interactive', 'ACTIVE', now() + interval '1 hour')
    """)

    result = sweep(migrated)
    assert result["jobs"] == 1
    assert result["leases"] == 1
    assert result["released"] == 0

    # Registry rows are unchanged by the sweep (flag only).
    assert psql(migrated, f"select state from nebula.harness_jobs where job_id='{stale_job}'") == "running"
    assert psql(migrated, f"select state from nebula.harness_jobs where job_id='{fresh_job}'") == "running"
    assert psql(migrated, "select count(*) from tackle.role_leases where status='ACTIVE'") == "2"

    events = psql(migrated, """
        select kind || '|' || coalesce(harness_job_id, role)
          from resolution.work_request_recovery_event
         where action='flag' order by kind, role
    """).splitlines()
    assert "stale_harness_job|" + stale_job in events
    assert "stale_role_lease|tester" in events

    health = psql(migrated, """
        select kind || '|' || stale || '|' || role
          from resolution.work_request_registry_health
         order by kind, role
    """).splitlines()
    assert "stale_harness_job|true|devops" in health
    assert f"stale_harness_job|false|devops" in health or any(
        row.startswith("stale_harness_job|false|") for row in health
    )
    assert "stale_role_lease|true|tester" in health

    # Append-only guard on recovery events.
    err = psql(migrated, "update resolution.work_request_recovery_event set actor='x'", expect_fail=True)
    assert "append-only" in err
    err = psql(migrated, "delete from resolution.work_request_recovery_event", expect_fail=True)
    assert "append-only" in err


# ── observability test ──────────────────────────────────────────────────────

def test_inflight_status_view_shows_collaboration_state(migrated):
    rid = insert_request(migrated, title="Observability subject")
    cid, _ = claim(migrated, "devops")
    job = f"job-obs-{uuid.uuid4().hex[:8]}"
    bind(migrated, cid, job, "devops")
    insert_job(migrated, job, state="running")

    blocker = insert_request(migrated, title="Blocking question", role="builder")
    psql(migrated, f"""
        select resolution.work_request_blocked_by_create('{rid}', '{blocker}', 'tester')
    """)

    ticket = open_ticket(migrated, rid, generation=0, key="idem-obs-0")
    receipt_id, status = record_decision(
        migrated, ticket, key="dec-obs", decision="approved",
        rationale="Resolved the blocked question.", commissioning=blocker,
    ).split("|")
    assert status == "recorded"
    open_ticket(migrated, rid, generation=1, key="idem-obs-1")

    # Revisions: original + a refinement linked to the decision receipt.
    rev1 = str(uuid.uuid4())
    rev2 = str(uuid.uuid4())
    psql(migrated, f"""
        insert into resolution.work_request_revision
          (id, work_request_id, revision_number, snapshot, author)
        values
          ('{rev1}', '{rid}', 1, '{{"objective":"obs"}}'::jsonb, 'tester');
        insert into resolution.work_request_revision
          (id, work_request_id, revision_number, parent_revision_id, snapshot,
           delta, decision_receipt_id, rationale, author)
        values
          ('{rev2}', '{rid}', 2, '{rev1}', '{{"objective":"obs revised"}}'::jsonb,
           '[{{"op":"replace","path":"/objective","value":"obs revised"}}]'::jsonb,
           '{receipt_id}', 'Authorized refinement.', 'tester')
    """)
    psql(migrated, f"""
        insert into resolution.work_request_admission_event
          (request_id, claim_id, role, dimension, dimension_key, allowed,
           reason, source)
        values
          ('{rid}', '{cid}', 'devops', 'role', 'devops', true, 'admitted',
           'test')
    """)

    row = psql(migrated, f"""
        select latest_claim_state || '|' || harness_job_state || '|' ||
               active_blocker_count || '|' || open_decision_tickets || '|' ||
               coalesce(latest_decision_verdict, '') || '|' ||
               current_revision_number || '|' ||
               coalesce(latest_refinement_receipt_id::text, '') || '|' ||
               coalesce(budget_state, '') || '|' ||
               coalesce(harness_executions_used, -1) || '|' ||
               latest_admission_allowed || '|' ||
               (queue_wait_seconds is not null)
          from resolution.work_request_inflight_status
         where request_id = '{rid}'
    """)
    assert row == (
        f"ACTIVE|running|1|1|approved|2|{receipt_id}|active|1|true|true"
    )


# ── adversarial hardening tests ─────────────────────────────────────────────

def test_duplicate_decision_receipt_and_conflict(migrated):
    subject = insert_request(migrated, title="Decision subject")
    ticket = open_ticket(migrated, subject)
    first_receipt, first_status = record_decision(
        migrated, ticket, key="dec-dup", rationale="First rationale."
    ).split("|")
    assert first_status == "recorded"
    assert first_receipt

    # Same key with a different fingerprint is refused as a conflict and the
    # transition keeps both fingerprints as refusal evidence.
    conflict_receipt, conflict_status = record_decision(
        migrated, ticket, key="dec-dup", rationale="Different rationale."
    ).split("|")
    assert conflict_status == "conflict_refused"
    assert conflict_receipt == "null"
    assert psql(migrated, "select count(*) from resolution.receipt where kind='work_request_decision'") == "1"
    assert psql(migrated, """
        select count(*) from resolution.ticket_transition
         where outcome_class='conflict' and input_receipt_id is not null
    """) == "1"
    row = psql(migrated, """
        select payload->>'existing_fingerprint' <> payload->>'attempted_fingerprint'
          from resolution.ticket_transition
         where outcome_class='conflict' limit 1
    """)
    assert row == "t"

    # Duplicate delivery of the original receipt is duplicate-equivalent.
    replay_receipt, replay_status = record_decision(
        migrated, ticket, key="dec-dup", rationale="First rationale."
    ).split("|")
    assert replay_status == "duplicate_equivalent"
    assert replay_receipt == first_receipt
    assert psql(migrated, "select count(*) from resolution.receipt where kind='work_request_decision'") == "1"


def test_forged_authority_basis_is_refused(migrated):
    subject = insert_request(migrated, title="Forged authority subject")
    ticket = open_ticket(migrated, subject)
    err = psql(migrated, f"""
        select * from resolution.work_request_decision_record(
          '{ticket}'::uuid, 'approved', 'Forged authority.',
          '{{"artifact":"forged"}}'::jsonb,
          '{{"model":"m","persona_version":4}}'::jsonb, 'scope',
          '{{"role":"architect","harness_job_id":"job-forged"}}'::jsonb,
          null, null, null, null, null,
          'dec-forged', {PROV[0]}, {PROV[1]}, {PROV[2]}, {PROV[3]}
        )
    """, expect_fail=True)
    assert "authority_basis_missing_governing_reference" in err
    assert psql(migrated, "select count(*) from resolution.receipt where kind='work_request_decision'") == "0"
    # No execution claim or decision authority leaked.
    assert psql(migrated, "select count(*) from resolution.work_request_claim") == "0"
    assert psql(migrated, "select count(*) from resolution.execution_claim") == "0"
    assert psql(migrated, f"select status from resolution.ticket where id='{ticket}'") == "open"


def test_blocker_cycle_is_refused(migrated):
    a = insert_request(migrated, title="Blocked A")
    b = insert_request(migrated, title="Blocker B")
    c = insert_request(migrated, title="Blocker C")
    psql(migrated, f"select resolution.work_request_blocked_by_create('{a}', '{b}', 'tester')")
    psql(migrated, f"select resolution.work_request_blocked_by_create('{b}', '{c}', 'tester')")
    err = psql(migrated, f"select resolution.work_request_blocked_by_create('{c}', '{a}', 'tester')", expect_fail=True)
    assert "blocked_by_cycle" in err
    assert psql(migrated, "select count(*) from resolution.work_request_edge where edge_type='blocked_by'") == "2"


def test_capacity_refusal_during_saturation_queues_not_dead_letters(migrated):
    rid = insert_request(migrated, title="Queued subject")
    psql(migrated, """
        insert into resolution.admission_limit
          (dimension, dimension_key, max_active, reserved, enabled, updated_by)
        values ('role', 'devops', 0, 0, true, 'test')
        on conflict (dimension, dimension_key) do update
          set max_active = excluded.max_active,
              reserved = excluded.reserved,
              enabled = true
    """)
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 120)") == "0"
    assert psql(migrated, f"select count(*) from resolution.work_request_claim where request_id='{rid}'") == "0"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{rid}'") == "APPROVED"
    assert psql(migrated, "select count(*) from resolution.work_request_dead_letter") == "0"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_admission_event
         where request_id='{rid}' and allowed=false
           and dimension='role' and reason='capacity_denied'
    """) == "1"


def test_partially_resolved_blocked_request_stays_blocked_until_all_resolve(migrated):
    subject = insert_request(migrated, title="Partially blocked subject")
    blocker_one = insert_request(migrated, title="Decision blocker", role="architect")
    blocker_two = insert_request(migrated, title="Remaining blocker", role="builder")
    psql(migrated, f"select resolution.work_request_blocked_by_create('{subject}', '{blocker_one}', 'tester')")
    psql(migrated, f"select resolution.work_request_blocked_by_create('{subject}', '{blocker_two}', 'tester')")

    # A decision on the subject's question (recorded on the blocking decision
    # WorkRequest) resolves blocker_one only; the subject remains blocked by
    # blocker_two and cannot be claimed.
    ticket = open_ticket(migrated, subject)
    receipt, status = record_decision(
        migrated, ticket, key="dec-partial", decision="approved",
        rationale="Answers part of the question.",
        commissioning=blocker_one,
    ).split("|")
    assert status == "recorded" and receipt
    psql(migrated, f"""
        update resolution.work_request
           set business_status='COMPLETED', consumed_at=now()
         where id='{blocker_one}'
    """)
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 120)") == "0"
    assert psql(migrated, f"select count(*) from resolution.work_request_claim where request_id='{subject}'") == "0"

    # Only after the remaining blocker resolves does the subject become eligible.
    psql(migrated, f"""
        update resolution.work_request
           set business_status='COMPLETED', consumed_at=now()
         where id='{blocker_two}'
    """)
    out = psql(migrated, "select request_id from resolution.work_request_claim_next('devops', 120)")
    assert out == subject
