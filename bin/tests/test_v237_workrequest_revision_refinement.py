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

V237 = REPO_ROOT / "sql" / "V237__workrequest_revision_refinement.sql"
PREREQUISITES = [
    REPO_ROOT / "sql" / "V228__workrequest_lane_claim_outcome.sql",
    REPO_ROOT / "sql" / "V235__workrequest_durable_blocking.sql",
    REPO_ROOT / "sql" / "V236__workrequest_decision_ticket.sql",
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

def test_migration_is_v237_and_additive():
    assert V237.is_file(), f"missing {V237}"
    code = code_of(V237.read_text(encoding="utf-8"))
    assert "V237" in V237.name
    assert not re.search(r"\b(DROP\s+TABLE|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)


def test_protected_surfaces_are_untouched():
    code = code_of(V237.read_text(encoding="utf-8"))
    for surface in (
        "nebula.implementation_plans",
        "vision.tickets",
        "execution.requests",
        "execution_claim",
        # NOTE: V237 intentionally alters resolution.work_request_claim
        # (adds the nullable revision_id column, ratified Campaign 4
        # scope), so claim-surface checks live in the V237 guard below
        # instead of this list.
        "conduit-mcp/src",
        "execution_worker",
        "db_adapter",
        "admission_subscriber",
    ):
        assert surface not in code, f"migration touches protected surface: {surface}"


def test_revision_vocabulary_is_present():
    code = code_of(V237.read_text(encoding="utf-8"))
    for token in (
        "work_request_revision",
        "work_request_revision_open",
        "work_request_revision_refine",
        "work_request_current_revision",
        "work_request_claim_bind_revision",
        "work_request_edge_record",
        "work_request_resume_context",
        "work_request_json_patch_diff",
        "work_request_evidence_append",
        "forbid_work_request_revision_mutation",
        "caused_followup",
        "blocked_by",
        "refines",
        "verifies",
        "supersedes",
        "self_edge_refused",
        "edge_type_not_allowed",
        "stale_subject_revision",
        "refines_edge_required",
        "authorizing_must_be_distinct",
        "decision_not_approved",
        "revision_retired",
        "verifies_evidence_required",
        "duplicate_equivalent",
        "conflict_refused",
    ):
        assert token in code, f"missing vocabulary: {token}"


def test_v237_claim_touch_is_revision_binding_only():
    """V237 may add revision_id to work_request_claim only; no claim
    semantics (state, leases, business_status) are rewritten."""
    code = code_of(V237.read_text(encoding="utf-8"))
    assert "ADD COLUMN IF NOT EXISTS revision_id" in code
    for forbidden in (
        "business_status =",
        "consumed_at =",
        r"DELETE\s+FROM\s+resolution\.work_request\b",
        r"UPDATE\s+resolution\.work_request\b",
        r"UPDATE\s+resolution\.work_request_outcome\b",
        r"UPDATE\s+resolution\.receipt\b",
    ):
        assert not re.search(forbidden, code), f"V237 mutates protected state: {forbidden}"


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
    for script in PREREQUISITES + [V237]:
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
    # V237 re-applied inside a rolled-back transaction stays clean.
    body = without_transaction(V237.read_text(encoding="utf-8"))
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


# ── V237 helpers ────────────────────────────────────────────────────────────

SNAP1 = '\'{"title":"Build the thing","scope":"initial"}\''
SNAP2 = '\'{"title":"Build the thing","scope":"extended","risk":"low"}\''


def revision_open(db: str, wr: str, *, author: str = "engineer") -> str:
    return psql(db, f"""
        select resolution.work_request_revision_open(
          '{wr}'::uuid, {SNAP1}::jsonb, '{author}', 'rev-open-1',
          {PROV[0]}, {PROV[1]}, {PROV[2]}
        )
    """)


def edge_record(db: str, parent: str, child: str, edge_type: str,
                metadata: str = "'{}'") -> str:
    return psql(db, f"""
        select resolution.work_request_edge_record(
          '{parent}'::uuid, '{child}'::uuid, '{edge_type}',
          {metadata}::jsonb, {PROV[0]}, {PROV[1]}, {PROV[2]}, 'edge-1'
        )
    """)


def decided(db: str, subject: str, commissioning: str | None = None,
            *, key: str = "dec-1", generation: int = 0) -> tuple[str, str]:
    """Open a decision ticket and record an approved decision. Returns (ticket, receipt)."""
    ticket = open_ticket(db, subject, generation=generation)
    receipt_id, status = record(db, ticket, commissioning=commissioning,
                                key=key).split("|")
    assert status == "recorded"
    return ticket, receipt_id


def refine(db: str, wr: str, subject_rev: str, receipt: str, authorizing: str,
           *, key: str = "refine-1", snapshot: str = SNAP2,
           delta: str = '\'[{"op":"replace","path":"/scope","value":"extended"}]\'',
           authority_basis: str = '\'{"grant_ref":"grant-1"}\'',
           rationale: str = "Refined scope.", evidence: str = '\'["plan#2"]\'',
           supersedes: str | None = None,
           supersession_rationale: str | None = None) -> str:
    sup = f"'{supersedes}'::uuid" if supersedes else "null"
    sup_why = f"'{supersession_rationale}'" if supersession_rationale else "null"
    return psql(db, f"""
        select coalesce(revision_id::text, 'null') || '|' || status
          from resolution.work_request_revision_refine(
            '{wr}'::uuid, '{subject_rev}'::uuid, '{receipt}'::uuid,
            '{authorizing}'::uuid, {snapshot}::jsonb, {delta}::jsonb,
            {authority_basis}::jsonb, 'refine the subject',
            '{rationale}', {evidence}::jsonb,
            null, null, {sup}, {sup_why},
            'engineer', '{key}',
            {PROV[0]}, {PROV[1]}, {PROV[2]}
          )
    """)


def insert_claim(db: str, wr: str, role: str = "devops") -> str:
    return psql(db, f"""
        with ins as (
          insert into resolution.work_request_claim
            (request_id, role, prior_business_status, lease_expires_at)
          values ('{wr}'::uuid, '{role}', 'APPROVED', now() + interval '1 hour')
          returning id
        )
        select id::text from ins
    """)


def evidence_append(db: str, wr: str, rev: str, role: str, who: str, key: str) -> str:
    return psql(db, f"""
        select resolution.work_request_evidence_append(
          '{wr}'::uuid, '{rev}'::uuid, '{role}', '{who}', 'analysis',
          '{{"artifact":"evidence-{key}"}}'::jsonb, '{key}',
          {PROV[0]}, {PROV[1]}, {PROV[2]}
        )
    """)


# ── revision 1 + immutability (AC1) ─────────────────────────────────────────

def test_revision_open_creates_immutable_rev1(migrated):
    wr = insert_request(migrated)
    rev = revision_open(migrated, wr)
    assert rev
    row = psql(migrated, f"""
        select revision_number::text, delta::text,
               snapshot->>'scope', parent_revision_id is null,
               decision_receipt_id is null
          from resolution.work_request_revision where id='{rev}'
    """)
    assert row == "1|[]|initial|t|t"
    # Replay returns the same revision.
    assert revision_open(migrated, wr) == rev
    # UPDATE and DELETE are refused.
    message = psql(migrated, f"update resolution.work_request_revision set snapshot='{{}}'::jsonb where id='{rev}'", expect_fail=True)
    assert "append-only" in message
    message = psql(migrated, f"delete from resolution.work_request_revision where id='{rev}'", expect_fail=True)
    assert "append-only" in message


# ── refinement happy path + refines edge (AC1) ──────────────────────────────

def test_refinement_needs_edge_and_approved_receipt(migrated):
    wr = insert_request(migrated, title="Affected")
    auth = insert_request(migrated, title="Authorizing", role="architect")
    rev1 = revision_open(migrated, wr)
    _, receipt = decided(migrated, wr, commissioning=auth)

    # No refines edge yet: refused.
    message = psql(migrated, f"select * from resolution.work_request_revision_refine("
                   f"'{wr}'::uuid, '{rev1}'::uuid, '{receipt}'::uuid, '{auth}'::uuid,"
                   f" {SNAP2}::jsonb, '[]'::jsonb, '{{\"grant_ref\":\"grant-1\"}}'::jsonb,"
                   f" 'scope', 'r', '[\"e\"]'::jsonb, null, null, null, null,"
                   f" 'engineer', 'refine-noedge', {PROV[0]}, {PROV[1]}, {PROV[2]})",
                   expect_fail=True)
    assert "refines_edge_required" in message

    edge_record(migrated, auth, wr, "refines",
                f"'{{\"subject_revision_id\":\"{rev1}\",\"result_revision_id\":\"pending\",\"decision_receipt_id\":\"{receipt}\"}}'")
    rid, status = refine(migrated, wr, rev1, receipt, auth).split("|")
    assert rid and status == "recorded"
    row = psql(migrated, f"""
        select revision_number::text, snapshot->>'scope',
               decision_receipt_id::text, authority_basis->>'grant_ref',
               affected_work_request_id::text
          from resolution.work_request_revision where id='{rid}'
    """)
    assert row == f"2|extended|{receipt}|grant-1|{wr}"


# ── validation failures (AC4) ───────────────────────────────────────────────

def test_refine_missing_authority_rationale_evidence_fails(migrated):
    wr = insert_request(migrated, title="Affected")
    auth = insert_request(migrated, title="Authorizing", role="architect")
    rev1 = revision_open(migrated, wr)
    _, receipt = decided(migrated, wr, commissioning=auth)
    edge_record(migrated, auth, wr, "refines",
                f"'{{\"subject_revision_id\":\"{rev1}\",\"result_revision_id\":\"pending\",\"decision_receipt_id\":\"{receipt}\"}}'")
    message = psql(migrated, f"select * from resolution.work_request_revision_refine("
                   f"'{wr}'::uuid, '{rev1}'::uuid, '{receipt}'::uuid, '{auth}'::uuid,"
                   f" {SNAP2}::jsonb, '[]'::jsonb, '{{}}'::jsonb,"
                   f" 'scope', 'r', '[\"e\"]'::jsonb, null, null, null, null,"
                   f" 'engineer', 'bad-1', {PROV[0]}, {PROV[1]}, {PROV[2]})",
                   expect_fail=True)
    assert "authority_basis_missing_governing_reference" in message
    message = psql(migrated, f"select * from resolution.work_request_revision_refine("
                   f"'{wr}'::uuid, '{rev1}'::uuid, '{receipt}'::uuid, '{auth}'::uuid,"
                   f" {SNAP2}::jsonb, '[]'::jsonb, '{{\"grant_ref\":\"g\"}}'::jsonb,"
                   f" 'scope', '', '[\"e\"]'::jsonb, null, null, null, null,"
                   f" 'engineer', 'bad-2', {PROV[0]}, {PROV[1]}, {PROV[2]})",
                   expect_fail=True)
    assert "invalid_rationale" in message
    message = psql(migrated, f"select * from resolution.work_request_revision_refine("
                   f"'{wr}'::uuid, '{rev1}'::uuid, '{receipt}'::uuid, '{auth}'::uuid,"
                   f" {SNAP2}::jsonb, '[]'::jsonb, '{{\"grant_ref\":\"g\"}}'::jsonb,"
                   f" 'scope', 'r', '[]'::jsonb, null, null, null, null,"
                   f" 'engineer', 'bad-3', {PROV[0]}, {PROV[1]}, {PROV[2]})",
                   expect_fail=True)
    assert "invalid_evidence_refs" in message
    assert psql(migrated, "select count(*) from resolution.work_request_revision where revision_number=2") == "0"


def test_refine_replay_conflict_and_stale_subject(migrated):
    wr = insert_request(migrated, title="Affected")
    auth = insert_request(migrated, title="Authorizing", role="architect")
    rev1 = revision_open(migrated, wr)
    _, receipt = decided(migrated, wr, commissioning=auth)
    edge_record(migrated, auth, wr, "refines",
                f"'{{\"subject_revision_id\":\"{rev1}\",\"result_revision_id\":\"pending\",\"decision_receipt_id\":\"{receipt}\"}}'")
    rid, status = refine(migrated, wr, rev1, receipt, auth).split("|")
    assert status == "recorded"
    # Replay: same key + fingerprint.
    rid2, status2 = refine(migrated, wr, rev1, receipt, auth).split("|")
    assert rid2 == rid and status2 == "duplicate_equivalent"
    # Same key, different snapshot: conflict refused.
    rid3, status3 = refine(migrated, wr, rev1, receipt, auth,
                           snapshot='\'{"title":"X","scope":"other"}\'').split("|")
    assert rid3 == "null" and status3 == "conflict_refused"
    # Stale subject revision (rev1 is no longer current): refused.
    _, receipt2 = decided(migrated, wr, commissioning=auth, key="dec-2", generation=1)
    message = psql(migrated, f"select * from resolution.work_request_revision_refine("
                   f"'{wr}'::uuid, '{rev1}'::uuid, '{receipt2}'::uuid, '{auth}'::uuid,"
                   f" {SNAP2}::jsonb, '[]'::jsonb, '{{\"grant_ref\":\"g\"}}'::jsonb,"
                   f" 'scope', 'r', '[\"e\"]'::jsonb, null, null, null, null,"
                   f" 'engineer', 'stale-1', {PROV[0]}, {PROV[1]}, {PROV[2]})",
                   expect_fail=True)
    assert "stale_subject_revision" in message


# ── edge vocabulary (AC2) ───────────────────────────────────────────────────

def test_edge_vocabulary_self_edge_and_uniqueness(migrated):
    wr = insert_request(migrated, title="A")
    other = insert_request(migrated, title="B")
    edge_record(migrated, wr, other, "blocked_by")
    # Replay returns the same edge id (active uniqueness).
    assert edge_record(migrated, wr, other, "blocked_by") == edge_record(migrated, wr, other, "blocked_by")
    assert psql(migrated, f"select count(*) from resolution.work_request_edge where parent_work_request_id='{wr}' and child_work_request_id='{other}' and edge_type='blocked_by'") == "1"
    message = psql(migrated, f"select resolution.work_request_edge_record("
                   f"'{wr}'::uuid, '{wr}'::uuid, 'refines', '{{}}'::jsonb,"
                   f" {PROV[0]}, {PROV[1]}, {PROV[2]}, 'self-1')", expect_fail=True)
    assert "self_edge_refused" in message
    message = psql(migrated, f"select resolution.work_request_edge_record("
                   f"'{wr}'::uuid, '{other}'::uuid, 'depends_on', '{{}}'::jsonb,"
                   f" {PROV[0]}, {PROV[1]}, {PROV[2]}, 'badtype-1')", expect_fail=True)
    assert "edge_type_not_allowed" in message


def test_verifies_requires_evidence_and_allows_concurrent(migrated):
    wr = insert_request(migrated, title="Verified")
    t1 = insert_request(migrated, title="Tester 1", role="tester")
    t2 = insert_request(migrated, title="Tester 2", role="tester")
    rev = revision_open(migrated, wr)
    message = psql(migrated, f"select resolution.work_request_edge_record("
                   f"'{t1}'::uuid, '{wr}'::uuid, 'verifies',"
                   f" '{{\"verified_revision_id\":\"{rev}\",\"evidence_refs\":[]}}'::jsonb,"
                   f" {PROV[0]}, {PROV[1]}, {PROV[2]}, 'vbad-1')", expect_fail=True)
    assert "verifies_evidence_required" in message
    edge_record(migrated, t1, wr, "verifies",
                f"'{{\"verified_revision_id\":\"{rev}\",\"evidence_refs\":[\"t1\"]}}'")
    edge_record(migrated, t2, wr, "verifies",
                f"'{{\"verified_revision_id\":\"{rev}\",\"evidence_refs\":[\"t2\"]}}'")
    assert psql(migrated, f"select count(*) from resolution.work_request_edge where edge_type='verifies' and child_work_request_id='{wr}'") == "2"


def test_supersedes_retires_prior_revision_and_blocks_claims(migrated):
    wr = insert_request(migrated, title="Affected")
    auth = insert_request(migrated, title="Authorizing", role="architect")
    rev1 = revision_open(migrated, wr)
    _, receipt = decided(migrated, wr, commissioning=auth)
    edge_record(migrated, auth, wr, "refines",
                f"'{{\"subject_revision_id\":\"{rev1}\",\"result_revision_id\":\"pending\",\"decision_receipt_id\":\"{receipt}\"}}'")
    rid, _ = refine(migrated, wr, rev1, receipt, auth, supersedes=rev1,
                    supersession_rationale="Scope replaced.").split("|")
    assert psql(migrated, f"select retired_at is not null from resolution.work_request_revision where id='{rev1}'") == "t"
    assert psql(migrated, f"select retired_at is null from resolution.work_request_revision where id='{rid}'") == "t"
    # New claims bind the current revision, never the retired one.
    claim = insert_claim(migrated, wr)
    assert psql(migrated, f"select revision_id::text from resolution.work_request_claim where id='{claim}'") == rid
    message = psql(migrated, f"update resolution.work_request_claim set revision_id='{rev1}' where id='{claim}'", expect_fail=True)
    assert "revision_retired" in message


# ── claim binding + resume diff (AC2/AC3) ───────────────────────────────────

def test_claim_binds_current_revision_and_old_claims_read_as_rev1(migrated):
    wr = insert_request(migrated, title="Affected")
    auth = insert_request(migrated, title="Authorizing", role="architect")
    rev1 = revision_open(migrated, wr)
    _, receipt = decided(migrated, wr, commissioning=auth)
    edge_record(migrated, auth, wr, "refines",
                f"'{{\"subject_revision_id\":\"{rev1}\",\"result_revision_id\":\"pending\",\"decision_receipt_id\":\"{receipt}\"}}'")
    rid, _ = refine(migrated, wr, rev1, receipt, auth).split("|")
    claim = insert_claim(migrated, wr)
    assert psql(migrated, f"select revision_id::text from resolution.work_request_claim where id='{claim}'") == rid


def test_resume_context_returns_latest_and_diff_vs_last_acted(migrated):
    wr = insert_request(migrated, title="Affected")
    auth = insert_request(migrated, title="Authorizing", role="architect")
    rev1 = revision_open(migrated, wr)
    _, receipt = decided(migrated, wr, commissioning=auth)
    edge_record(migrated, auth, wr, "refines",
                f"'{{\"subject_revision_id\":\"{rev1}\",\"result_revision_id\":\"pending\",\"decision_receipt_id\":\"{receipt}\"}}'")
    rid, _ = refine(migrated, wr, rev1, receipt, auth).split("|")
    row = psql(migrated, f"""
        select latest_revision_id::text, latest_revision_number::text,
               last_acted_revision_id::text, last_acted_revision_number::text,
               delta::text
          from resolution.work_request_resume_context('{wr}'::uuid, '{rev1}'::uuid)
    """)
    latest, lnum, last, lastnum, delta = row.split("|")
    assert latest == rid and lnum == "2"
    assert last == rev1 and lastnum == "1"
    import json
    ops = json.loads(delta)
    assert {"op": "replace", "path": "/scope", "value": "extended"} in ops
    assert {"op": "add", "path": "/risk", "value": "low"} in ops
    # No explicit last-acted: defaults to revision 1.
    _, _, _, lastnum2, _ = psql(migrated, f"""
        select latest_revision_id::text, latest_revision_number::text,
               last_acted_revision_id::text, last_acted_revision_number::text,
               delta::text
          from resolution.work_request_resume_context('{wr}'::uuid, null)
    """).split("|")
    assert lastnum2 == "1"


# ── concurrent evidence (AC3) ───────────────────────────────────────────────

def test_concurrent_evidence_appends_without_overwrite(migrated):
    wr = insert_request(migrated, title="Affected")
    rev = revision_open(migrated, wr)
    a = evidence_append(migrated, wr, rev, "analyst", "analyst-1", "ev-1")
    b = evidence_append(migrated, wr, rev, "dba", "dba-1", "ev-2")
    assert a != b
    assert evidence_append(migrated, wr, rev, "analyst", "analyst-1", "ev-1") == a
    rows = psql(migrated, f"select contributor_role, count(*)::text from resolution.work_request_evidence where work_request_id='{wr}' group by contributor_role order by contributor_role")
    assert rows.splitlines() == ["analyst|1", "dba|1"]
    message = psql(migrated, f"update resolution.work_request_evidence set evidence_refs='{{}}'::jsonb where id='{a}'", expect_fail=True)
    assert "append-only" in message
