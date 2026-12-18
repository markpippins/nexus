#!/usr/bin/env python3
"""Guards and functional tests for V236 (Campaign 3 decision ticket).

V236 records architect decisions outside Conduit: a decision ticket on
resolution.ticket, an immutable work_request_decision receipt with
fingerprint idempotency and conflict refusal, a transition row, and a
lookup helper. Decision authority (governing grant/policy/delegation) is
kept distinct from execution provenance; decisions bind to subject
revisions and distinguish affected/commissioning/originating
WorkRequests; supersession is governed by an explicit rationale.

The fixtures apply V228, then V235, then V236. Every client call passes
-w and DEVNULL stdin so a password prompt fails instead of hanging CI.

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

V236 = REPO_ROOT / "sql" / "V236__workrequest_decision_ticket.sql"
PREREQUISITES = [
    REPO_ROOT / "sql" / "V228__workrequest_lane_claim_outcome.sql",
    REPO_ROOT / "sql" / "V235__workrequest_durable_blocking.sql",
]

ENV = {
    **os.environ,
    "PGHOST": os.environ.get("PGHOST", "localhost"),
    "PGPORT": os.environ.get("PGPORT", "5432"),
    "PGUSER": os.environ.get("PGUSER", "pguser"),
}
PSQL = ("psql", "-w")

PROV = ("'workrequest-lane'", "'lane'", "'lane:1'", "'idem-1'")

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

def test_migration_is_v236_and_additive():
    assert V236.is_file(), f"missing {V236}"
    code = code_of(V236.read_text(encoding="utf-8"))
    assert "V236" in V236.name
    assert not re.search(r"\b(DROP\s+TABLE|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)


def test_protected_surfaces_are_untouched():
    code = code_of(V236.read_text(encoding="utf-8"))
    for surface in (
        "nebula.implementation_plans",
        "vision.tickets",
        "execution.requests",
        "execution_claim",
        "work_request_claim\"",
        "work_request_claim ",
        "work_request_claim(",
        "conduit-mcp/src",
        "execution_worker",
        "db_adapter",
        "admission_subscriber",
    ):
        assert surface not in code, f"migration touches protected surface: {surface}"


def test_authority_and_supersession_vocabulary_is_present():
    code = code_of(V236.read_text(encoding="utf-8"))
    for token in (
        "work_request_decision_ticket_open",
        "work_request_decision_record",
        "work_request_decision_lookup",
        "forbid_decision_receipt_mutation",
        "work_request_decision",
        "grant_ref",
        "policy_ref",
        "delegation_ref",
        "authority_basis_missing_governing_reference",
        "supersession_rationale_required",
        "duplicate_equivalent",
        "conflict_refused",
        "existing_fingerprint",
        "attempted_fingerprint",
    ):
        assert token in code, f"missing vocabulary: {token}"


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
    name = f"e2e_wr_decision_v236_{os.getpid()}_{uuid.uuid4().hex[:6]}"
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
    for script in PREREQUISITES + [V236]:
        result = apply_script(db, script.read_text(encoding="utf-8"))
        assert result.returncode == 0, f"apply {script.name} failed: {result.stderr}"
    return db


def insert_request(db: str, *, status: str = "APPROVED", role: str = "devops",
                   title: str = "Subject") -> str:
    request_id = str(uuid.uuid4())
    psql(db, f"""
        insert into resolution.work_request
          (id, title, description, business_status, request_kind, context)
        values
          ('{request_id}', '{title}', 'Decide something.', '{status}', 'decision',
           '{{}}'::jsonb);
        insert into resolution.request_role_eligibility (request_id, role)
        values ('{request_id}', '{role}');
    """)
    return request_id


def open_ticket(db: str, subject: str, objective: str = "Decide the subject",
                generation: int = 0) -> str:
    return psql(db, f"""
        select resolution.work_request_decision_ticket_open(
          '{subject}'::uuid, '{objective}', 'architect', {generation},
          {PROV[0]}, {PROV[1]}, {PROV[2]}, {PROV[3]}
        )
    """)


def record(db: str, ticket: str, *, key: str = "dec-1", decision: str = "approved",
           rationale: str = "Rationale.", supersedes: str | None = None,
           supersession_rationale: str | None = None,
           authority_basis: str = '\'{"grant_ref":"grant-1"}\'',
           revision: str | None = None, commissioning: str | None = None,
           originating: str | None = None) -> str:
    sup = f"'{supersedes}'::uuid" if supersedes else "null"
    sup_why = f"'{supersession_rationale}'" if supersession_rationale else "null"
    rev = f"'{revision}'::uuid" if revision else "null"
    com = f"'{commissioning}'::uuid" if commissioning else "null"
    ori = f"'{originating}'::uuid" if originating else "null"
    return psql(db, f"""
        select coalesce(receipt_id::text, 'null') || '|' || status
          from resolution.work_request_decision_record(
            '{ticket}'::uuid, '{decision}', '{rationale}',
            '{{"artifact":"plan#1"}}'::jsonb,
            {authority_basis}::jsonb, 'decide the subject',
            '{{"role":"architect","persona_version":4,"model":"m","harness_job_id":"job-1","decided_at":"2026-12-18T00:00:00Z"}}'::jsonb,
            {rev}, {com}, {ori}, {sup}, {sup_why},
            '{key}', {PROV[0]}, {PROV[1]}, {PROV[2]}, {PROV[3]}
          )
    """)


# ── apply / idempotence ─────────────────────────────────────────────────────

def test_double_apply_is_idempotent(migrated):
    body = without_transaction(V236.read_text(encoding="utf-8"))
    rolled = apply_script(migrated, f"BEGIN;\n{body}\nROLLBACK;\n")
    assert rolled.returncode == 0, f"re-apply failed: {rolled.stderr}"


# ── ticket open/close/read-back (AC1) ───────────────────────────────────────

def test_ticket_open_record_close_and_read_back(migrated):
    subject = insert_request(migrated)
    ticket = open_ticket(migrated, subject)
    assert ticket
    assert psql(migrated, f"select workflow_ref || '|' || role || '|' || status from resolution.ticket where id='{ticket}'") \
        == f"work_request:{subject}|architect|open"

    receipt_id, status = record(migrated, ticket).split("|")
    assert receipt_id and status == "recorded"

    assert psql(migrated, f"select status from resolution.ticket where id='{ticket}'") == "closed"
    assert psql(migrated, f"select count(*) from resolution.ticket_transition where ticket_id='{ticket}' and outcome_class='accepted' and input_receipt_id='{receipt_id}'") == "1"

    row = psql(migrated, f"""
        select payload->>'decision', payload->>'governing_reference',
               payload->'authority_basis'->>'grant_ref',
               payload->'execution_provenance'->>'harness_job_id',
               kind, contract_version
          from resolution.receipt where id='{receipt_id}'
    """)
    assert row == "approved|grant-1|grant-1|job-1|work_request_decision|1"

    # A closed ticket cannot take another decision.
    message = psql(migrated, f"""
        select * from resolution.work_request_decision_record(
          '{ticket}'::uuid, 'approved', 'again', '{{}}'::jsonb,
          '{{"grant_ref":"g"}}'::jsonb, 'scope',
          '{{"role":"architect"}}'::jsonb, null, null, null, null, null,
          'dec-2', {PROV[0]}, {PROV[1]}, {PROV[2]}, {PROV[3]}
        )
    """, expect_fail=True)
    assert "ticket_closed" in message


def test_ticket_open_is_idempotent(migrated):
    subject = insert_request(migrated)
    first = open_ticket(migrated, subject)
    second = open_ticket(migrated, subject)
    assert first == second
    assert psql(migrated, f"select count(*) from resolution.ticket where workflow_ref='work_request:{subject}'") == "1"


def test_authority_without_governing_reference_is_refused(migrated):
    subject = insert_request(migrated)
    ticket = open_ticket(migrated, subject)
    message = psql(migrated, f"""
        select * from resolution.work_request_decision_record(
          '{ticket}'::uuid, 'approved', 'No grant.', '{{}}'::jsonb,
          '{{"model":"m"}}'::jsonb, 'scope',
          '{{"role":"architect"}}'::jsonb, null, null, null, null, null,
          'dec-noref', {PROV[0]}, {PROV[1]}, {PROV[2]}, {PROV[3]}
        )
    """, expect_fail=True)
    assert "authority_basis_missing_governing_reference" in message
    # Provenance alone never establishes authority, and nothing was written.
    assert psql(migrated, "select count(*) from resolution.receipt where kind='work_request_decision'") == "0"


# ── immutable, idempotent receipts with conflict refusal (AC2) ─────────────

def test_receipt_update_and_delete_are_refused(migrated):
    subject = insert_request(migrated)
    ticket = open_ticket(migrated, subject)
    receipt_id, _ = record(migrated, ticket).split("|")
    message = psql(migrated, f"update resolution.receipt set payload='{{}}'::jsonb where id='{receipt_id}'", expect_fail=True)
    assert "append-only" in message
    message = psql(migrated, f"delete from resolution.receipt where id='{receipt_id}'", expect_fail=True)
    assert "append-only" in message


def test_replay_is_duplicate_equivalent_and_conflict_is_refused(migrated, db):
    subject = insert_request(db, title="Subject")
    ticket = open_ticket(db, subject)
    receipt_id, status = record(db, ticket).split("|")
    assert status == "recorded"

    # Genuine replay against the same (now closed) ticket: duplicate-equivalent,
    # no second receipt, and the history is untouched.
    replay_id, replay_status = record(db, ticket).split("|")
    assert replay_id == receipt_id and replay_status == "duplicate_equivalent"
    assert psql(db, f"select count(*) from resolution.receipt where kind='work_request_decision'") == "1"
    assert psql(db, f"select count(*) from resolution.ticket_transition where ticket_id='{ticket}' and outcome_class='duplicate-equivalent'") == "1"

    # Same idempotency key on another ticket with a different payload ->
    # conflict refused, both fingerprints preserved in the transition payload.
    ticket3 = open_ticket(db, subject, generation=1)
    conflict_id, conflict_status = record(db, ticket3, rationale="Different rationale.").split("|")
    assert conflict_id == "null" and conflict_status == "conflict_refused"
    assert psql(db, f"select count(*) from resolution.receipt where kind='work_request_decision'") == "1"
    payload = psql(db, f"""
        select (payload->>'existing_fingerprint') || '|' ||
               (payload->>'attempted_fingerprint' != payload->>'existing_fingerprint')
          from resolution.ticket_transition
         where ticket_id='{ticket3}' and outcome_class='conflict'
    """)
    old_fp, differs = payload.split("|")
    assert old_fp and differs == "true"


# ── lookup (AC3) plus revisions and WorkRequest roles ───────────────────────

def test_lookup_by_subject_commissioning_ticket_and_revision(migrated):
    subject = insert_request(migrated, title="Affected")
    commissioning = insert_request(migrated, title="Commissioning", role="architect")
    originating = insert_request(migrated, title="Originating")
    revision = str(uuid.uuid4())
    ticket = open_ticket(migrated, subject)
    receipt_id, _ = record(migrated, ticket, revision=revision,
                           commissioning=commissioning, originating=originating).split("|")

    for filt in (
        f"affected={subject}",
        f"commissioning={commissioning}",
        f"ticket={ticket}",
        f"revision={revision}",
    ):
        args = {"affected": "null", "commissioning": "null", "ticket": "null", "revision": "null"}
        args[filt.split("=")[0]] = f"'{filt.split('=')[1]}'::uuid"
        row = psql(migrated, f"""
            select receipt_id::text from resolution.work_request_decision_lookup(
              {args['affected']}, {args['commissioning']}, {args['ticket']}, {args['revision']}
            )
        """)
        assert row == receipt_id, filt

    row = psql(migrated, f"""
        select decision || '|' || affected_work_request_id::text || '|' ||
               originating_work_request_id::text || '|' ||
               commissioning_work_request_id::text || '|' ||
               subject_revision_id::text || '|' || ticket_status
          from resolution.work_request_decision_lookup('{subject}'::uuid, null, null, null)
    """)
    assert row == f"approved|{subject}|{originating}|{commissioning}|{revision}|closed"

    message = psql(migrated, "select * from resolution.work_request_decision_lookup(null, null, null, null)", expect_fail=True)
    assert "lookup_requires_filter" in message


# ── governed supersession ───────────────────────────────────────────────────

def test_supersession_requires_rationale_and_preserves_history(migrated):
    subject = insert_request(migrated)
    ticket = open_ticket(migrated, subject)
    first_id, _ = record(migrated, ticket).split("|")

    # Superseding without rationale is refused.
    ticket2 = open_ticket(migrated, subject, generation=1)
    message = psql(migrated, f"""
        select * from resolution.work_request_decision_record(
          '{ticket2}'::uuid, 'rejected', 'Reversed.', '{{}}'::jsonb,
          '{{"grant_ref":"g"}}'::jsonb, 'scope',
          '{{"role":"architect"}}'::jsonb, null, null, null,
          '{first_id}'::uuid, null, 'dec-9',
          {PROV[0]}, {PROV[1]}, {PROV[2]}, {PROV[3]}
        )
    """, expect_fail=True)
    assert "supersession_rationale_required" in message

    # With rationale: the new receipt supersedes the old one; both remain.
    second_id, status = record(migrated, ticket2, key="dec-2", decision="rejected",
                               rationale="Reversed.", supersedes=first_id,
                               supersession_rationale="New evidence arrived.").split("|")
    assert status == "recorded"
    assert psql(migrated, f"select count(*) from resolution.receipt where kind='work_request_decision'") == "2"
    assert psql(migrated, f"select (payload->>'supersedes_receipt_id') || '|' || (payload->>'supersession_rationale') from resolution.receipt where id='{second_id}'") \
        == f"{first_id}|New evidence arrived."


# ── authority separation and resume behaviour (AC4, AC5) ────────────────────

def test_recording_writes_no_claims_and_touches_no_subject_state(migrated):
    subject = insert_request(migrated)
    before = psql(migrated, f"select business_status || '|' || (consumed_at is not null) from resolution.work_request where id='{subject}'")
    ticket = open_ticket(migrated, subject)
    record(migrated, ticket)
    after = psql(migrated, f"select business_status || '|' || (consumed_at is not null) from resolution.work_request where id='{subject}'")
    assert before == after == "APPROVED|false"
    assert psql(migrated, "select count(*) from resolution.work_request_claim") == "0"
    assert psql(migrated, "select count(*) from resolution.execution_claim") == "0"


def test_blocked_subject_resumes_when_blocker_completes(migrated):
    subject = insert_request(migrated, title="Blocked subject")
    blocker = insert_request(migrated, title="Decision blocker", role="builder")
    ticket = open_ticket(migrated, subject)
    record(migrated, ticket)
    psql(migrated, f"""
        select resolution.work_request_blocked_by_create(
          '{subject}'::uuid, '{blocker}'::uuid, 'tester'
        )
    """)
    # Decision recorded but blocker unresolved: still ineligible.
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"
    # Blocked outcome on the blocker does not resolve it either.
    claim = psql(migrated, "select claim_id, request_id from resolution.work_request_claim_next('builder', 60)")
    claim_id, claim_request = claim.split("|")
    assert claim_request == blocker
    psql(migrated, f"select resolution.work_request_claim_bind_job('{claim_id}', 'job-1', 'builder')")
    psql(migrated, f"""
        select resolution.work_request_outcome_record(
          '{blocker}'::uuid, '{claim_id}'::uuid, 'job-1', 'builder',
          'blocked', 'still waiting', '{{}}'::jsonb, null
        )
    """)
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"
    # Blocker completes: subject becomes claimable; ticket linkage intact.
    claim = psql(migrated, "select claim_id from resolution.work_request_claim_next('builder', 60)")
    psql(migrated, f"select resolution.work_request_claim_bind_job('{claim}', 'job-2', 'builder')")
    psql(migrated, f"""
        select resolution.work_request_outcome_record(
          '{blocker}'::uuid, '{claim}'::uuid, 'job-2', 'builder',
          'completed', 'answered', '{{}}'::jsonb, null
        )
    """)
    row = psql(migrated, "select request_id from resolution.work_request_claim_next('devops', 60)")
    assert row == subject
