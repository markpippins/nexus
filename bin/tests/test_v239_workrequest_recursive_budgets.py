#!/usr/bin/env python3
"""Guards and functional tests for V239 (Campaign 6 recursive budgets).

V239 adds:
  * immutable lineage (work_request_lineage) with a stable root and one
    active caused_followup parent per child;
  * configurable limits (work_request_budget_limit; 0 = zero usage allowed,
    enabled=false disables the dimension; initial defaults are a starting
    policy);
  * atomic per-root checks/debits under pg_advisory_xact_lock, an
    append-only ledger, authorized extension, visible holds, and status;
  * execution debit at the launch receipt (work_request_claim_bind_job);
  * repeated-question semantics (max_repeated_question = allowed repeats
    after the initial occurrence; key: vs text: namespaces);
  * refusals on follow-up creation held as waiting/cycle_blocked while the
    source outcome still settles; extension rechecks holds FIFO.

DB tier: bin/tests-ci-manifest.json -> tiers.db
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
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

V239 = REPO_ROOT / "sql" / "V239__workrequest_recursive_budgets.sql"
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
CREATE TABLE tackle.roles (
  name text PRIMARY KEY
);
INSERT INTO tackle.roles (name) VALUES ('devops'), ('builder'), ('architect');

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


# ── static guards ───────────────────────────────────────────────────────────

def test_migration_is_v239_and_additive():
    assert V239.is_file(), f"missing {V239}"
    code = code_of(V239.read_text(encoding="utf-8"))
    assert "V239" in V239.name
    assert not re.search(r"\b(DROP\s+TABLE|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    assert "BEGIN;" in body_of(V239.read_text(encoding="utf-8"))
    assert "COMMIT;" in body_of(V239.read_text(encoding="utf-8"))


def test_protected_surfaces_are_untouched():
    code = code_of(V239.read_text(encoding="utf-8"))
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
    assert not re.search(r"ALTER\s+TABLE\s+resolution\.work_request_(dead_letter|outcome|claim)\b", code, re.IGNORECASE)


def test_vocabulary_and_initial_defaults():
    code = code_of(V239.read_text(encoding="utf-8"))
    for token in (
        "work_request_lineage",
        "work_request_budget_limit",
        "work_request_budget_ledger",
        "work_request_budget_extension",
        "work_request_budget_hold",
        "work_request_budget_status",
        "work_request_budget_root_lock",
        "work_request_budget_release_holds",
        "work_request_budget_extend",
        "work_request_lineage_ensure",
        "work_request_question_fingerprint",
        "pg_advisory_xact_lock",
        "parentage_conflict",
        "cycle_detected",
        "repeated_question_cycle",
        "launch_receipt_bound",
        "forbid_work_request_lineage_mutation",
        "forbid_work_request_budget_ledger_mutation",
        "forbid_work_request_budget_extension_mutation",
    ):
        assert token in code, f"missing vocabulary: {token}"
    # Initial defaults are seeded rows, not hardcoded checks.
    assert "INSERT INTO resolution.work_request_budget_limit" in code
    for dim in (
        "max_children_per_request", "max_depth", "max_total_requests",
        "max_harness_executions", "max_simultaneous_descendants",
        "max_repeated_question", "max_lifetime_seconds",
        "max_inference_spend_usd",
    ):
        assert dim in code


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
    name = f"e2e_wr_budget_v239_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", name], env=ENV, capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert created.returncode == 0, "cannot create throwaway DB"
    seeded = apply_script(name, SKELETON)
    assert seeded.returncode == 0, f"skeleton failed: {seeded.stderr}"
    try:
        for script in PREREQUISITES + [V239]:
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
                   title: str = "Budget subject", description: str = "Budget test.",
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


def set_limit(db: str, dimension: str, value: int, enabled: bool = True):
    psql(db, f"""
        update resolution.work_request_budget_limit
           set max_value = {value}, enabled = {'true' if enabled else 'false'}
         where dimension = '{dimension}';
    """)


def claim(db: str, role: str = "devops"):
    out = psql(db, f"select claim_id || '|' || request_id from resolution.work_request_claim_next('{role}', 120)")
    if not out:
        return None
    cid, rid = out.split("|")
    return cid, rid


def bind(db: str, claim_id: str, job_id: str, role: str = "devops"):
    psql(db, f"select resolution.work_request_claim_bind_job('{claim_id}', '{job_id}', '{role}')")


def complete(db: str, claim_id: str, request_id: str, job_id: str,
             role: str = "devops", evidence: dict | None = None,
             suggested_role: str | None = None):
    ev = json.dumps(evidence or {}).replace("'", "''")
    sug = "NULL" if suggested_role is None else q(suggested_role)
    return psql(db, f"""
        select resolution.work_request_outcome_record(
            '{request_id}', '{claim_id}', '{job_id}', '{role}', 'completed',
            'completed', '{ev}'::jsonb, {sug}
        )
    """)


def make_completed_source(db: str, *, role: str = "devops", title: str = "Source",
                          description: str = "Do the source work.",
                          context: dict | None = None,
                          evidence: dict | None = None) -> tuple[str, str]:
    """Create, claim, bind and complete a root request; return (request_id, job_id)."""
    rid = insert_request(db, role=role, title=title, description=description,
                         context=context)
    cid, _ = claim(db, role)
    assert cid
    job = f"job-{uuid.uuid4().hex[:8]}"
    bind(db, cid, job, role)
    out = complete(db, cid, rid, job, role, evidence=evidence)
    return rid, out


def followup(db: str, outcome_id: str, *, role: str = "builder",
             title: str = "Follow-up", description: str = "Follow the source."):
    out = psql(db, f"""
        select coalesce(
            resolution.work_request_followup_create(
                '{outcome_id}', {q(title)}, {q(description)}, '{role}',
                'build', '[]'::jsonb, 'tester'
            )::text, 'NULL')
    """)
    return None if out in ("", "NULL") else out


# ── tests ───────────────────────────────────────────────────────────────────

def test_initial_defaults_and_zero_semantics(migrated):
    rows = psql(migrated, """
        select dimension || '=' || max_value || ':' || enabled
          from resolution.work_request_budget_limit order by dimension
    """).splitlines()
    found = dict(r.split("=", 1) for r in rows)
    assert found == {
        "max_children_per_request": "3:true",
        "max_depth": "4:true",
        "max_total_requests": "25:true",
        "max_harness_executions": "12:true",
        "max_simultaneous_descendants": "3:true",
        "max_repeated_question": "1:true",
        "max_lifetime_seconds": "86400:true",
        "max_inference_spend_usd": "0:false",
    }

    # 0 means zero usage allowed, not disabled.
    set_limit(migrated, "max_children_per_request", 0, True)
    rid, out = make_completed_source(migrated)
    assert followup(migrated, out) is None
    states = psql(migrated, """
        select state || '|' || reason from resolution.work_request_budget_hold
    """)
    assert states == "waiting|budget_exhausted:max_children_per_request"
    refusal = psql(migrated, """
        select count(*) from resolution.work_request_budget_ledger
         where kind='refusal' and not allowed
           and reason='budget_exhausted:max_children_per_request'
    """)
    assert refusal == "1"

    # enabled=false disables the dimension.
    set_limit(migrated, "max_children_per_request", 0, False)
    rid2, out2 = make_completed_source(migrated, title="Other source",
                                       description="Another question.")
    child = followup(migrated, out2)
    assert child is not None


def test_lineage_is_immutable_and_single_parent(migrated):
    root = insert_request(migrated, title="Root")
    child = insert_request(migrated, title="Child")
    p = ("'workrequest-lane'", "'lane'", "'lane:1'")
    eid = psql(migrated, f"""
        select resolution.work_request_edge_record(
            '{root}', '{child}', 'caused_followup', '{{}}'::jsonb,
            'workrequest-lane', 'lane', 'lane:1', 'idem-1'
        )
    """)
    assert eid
    line = psql(migrated, f"""
        select root_request_id || '|' || parent_request_id || '|' || depth
          from resolution.work_request_lineage where request_id = '{child}'
    """)
    assert line == f"{root}|{root}|1"

    # Lineage rows are immutable (root cannot move).
    err = psql(migrated, f"""
        update resolution.work_request_lineage set depth = 9 where request_id='{child}'
    """, expect_fail=True)
    assert "immutable" in err
    err = psql(migrated, f"""
        delete from resolution.work_request_lineage where request_id='{child}'
    """, expect_fail=True)
    assert "immutable" in err

    # A second active caused_followup parent is refused.
    other = insert_request(migrated, title="Other parent")
    err = psql(migrated, f"""
        select resolution.work_request_edge_record(
            '{other}', '{child}', 'caused_followup', '{{}}'::jsonb,
            'workrequest-lane', 'lane', 'lane:1', 'idem-2'
        )
    """, expect_fail=True)
    assert "parentage_conflict" in err

    # A third request without lineage cannot be reparented to a root that
    # already has an immutable lineage assignment.
    grand = insert_request(migrated, title="Grand")
    psql(migrated, f"select * from resolution.work_request_lineage_ensure('{root}')")
    err = psql(migrated, f"""
        select resolution.work_request_edge_record(
            '{grand}', '{root}', 'caused_followup', '{{}}'::jsonb,
            'workrequest-lane', 'lane', 'lane:1', 'idem-3'
        )
    """, expect_fail=True)
    assert "parentage_conflict" in err


def test_edge_record_cycle_detection(migrated):
    a = insert_request(migrated, title="A")
    b = insert_request(migrated, title="B")
    c = insert_request(migrated, title="C")
    for parent, child, key in ((a, b, "ab"), (b, c, "bc")):
        psql(migrated, f"""
            select resolution.work_request_edge_record(
                '{parent}', '{child}', 'caused_followup', '{{}}'::jsonb,
                'workrequest-lane', 'lane', 'lane:1', 'idem-{key}'
            )
        """)
    err = psql(migrated, f"""
        select resolution.work_request_edge_record(
            '{c}', '{a}', 'caused_followup', '{{}}'::jsonb,
            'workrequest-lane', 'lane', 'lane:1', 'idem-ca'
        )
    """, expect_fail=True)
    assert "cycle_detected" in err


def test_followup_refusal_held_and_outcome_settles(migrated):
    set_limit(migrated, "max_children_per_request", 1)
    rid, outcome = make_completed_source(migrated, description="Root question")
    child = followup(migrated, outcome, description="Child question one")
    assert child is not None

    # The source outcome settled even when a follow-up is refused.
    assert psql(migrated, f"""
        select business_status || '|' || (consumed_at is not null)::text
          from resolution.work_request where id='{rid}'
    """) == "COMPLETED|true"

    # Same parent, second outcome question: make a second source root and
    # pin its child cap to 0 to force a refusal, then check outcome settles.
    set_limit(migrated, "max_children_per_request", 0)
    src = insert_request(migrated, role="devops", title="Source2",
                         description="Second root question")
    cid, _ = claim(migrated, "devops")
    job = f"job-{uuid.uuid4().hex[:8]}"
    bind(migrated, cid, job)
    out = psql(migrated, f"""
        select resolution.work_request_outcome_record(
            '{src}', '{cid}', '{job}', 'devops', 'completed',
            'done', '{{"summary":"ok"}}'::jsonb, 'builder'
        )
    """)
    assert psql(migrated, f"select business_status from resolution.work_request where id='{src}'") == "COMPLETED"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_outcome where request_id='{src}'
    """) == "1"
    assert followup(migrated, out, description="Refused child") is None
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_budget_hold
         where root_request_id='{src}' and state='waiting'
           and reason='budget_exhausted:max_children_per_request'
    """) == "1"


def test_depth_and_total_caps(migrated):
    set_limit(migrated, "max_depth", 1)
    set_limit(migrated, "max_total_requests", 2)
    set_limit(migrated, "max_repeated_question", 99)
    rid, out = make_completed_source(migrated, description="depth q1")
    child1 = followup(migrated, out, description="depth q2")
    assert child1 is not None
    # Complete child1 and try a grandchild: depth 2 > max_depth 1.
    cid, _ = claim(migrated, "builder")
    job = f"job-{uuid.uuid4().hex[:8]}"
    bind(migrated, cid, job, "builder")
    out1 = complete(migrated, cid, child1, job, "builder")
    assert followup(migrated, out1, description="depth q3") is None
    assert psql(migrated, f"""
        select state || '|' || reason from resolution.work_request_budget_hold
         where root_request_id='{rid}'
    """) == "waiting|budget_exhausted:max_depth"


def test_repeated_question_normalization_and_namespaces(migrated):
    # Explicit key wins; normalization trims/lowercases.
    f1 = psql(migrated, """
        select resolution.work_request_question_fingerprint(
            '{"question_key":"  MyKey "}'::jsonb, 'ignored', 'ignored')
    """)
    f2 = psql(migrated, """
        select resolution.work_request_question_fingerprint(
            '{"question_key":"mykey"}'::jsonb, 'other', 'other')
    """)
    assert f1 == f2 == "key:mykey"
    # No key: normalized objective/description/title hashed as text:.
    t1 = psql(migrated, """
        select resolution.work_request_question_fingerprint(
            '{"objective":"Fix: the API!"}'::jsonb, 't', 'd')
    """)
    t2 = psql(migrated, """
        select resolution.work_request_question_fingerprint(
            '{}'::jsonb, 't', ' fix  the api ')
    """)
    assert t1.startswith("text:") and t1 == t2
    assert f1 != t1  # namespaces do not collide

    # max_repeated_question=1 allows one repeat after the initial occurrence:
    # initial (1) -> repeat allowed (2) -> next refused (2 > 1).
    set_limit(migrated, "max_repeated_question", 1)
    rid, out = make_completed_source(migrated, description="Repeat question")
    child = followup(migrated, out, description="Repeat question")
    assert child is not None
    cid, _ = claim(migrated, "builder")
    job = f"job-{uuid.uuid4().hex[:8]}"
    bind(migrated, cid, job, "builder")
    out2 = complete(migrated, cid, child, job, "builder")
    assert followup(migrated, out2, description="Repeat question") is None
    assert psql(migrated, f"""
        select state || '|' || reason from resolution.work_request_budget_hold
         where root_request_id='{rid}'
    """) == "cycle_blocked|repeated_question_cycle"

    # max_repeated_question=0 allows only the initial occurrence.
    set_limit(migrated, "max_repeated_question", 0)
    rid0, out0 = make_completed_source(migrated, description="Zero repeats")
    assert followup(migrated, out0, description="Zero repeats") is None


def test_extension_rechecks_and_releases_holds_fifo(migrated):
    set_limit(migrated, "max_repeated_question", 0)
    rid, out = make_completed_source(migrated, description="Held question")
    assert followup(migrated, out, description="Held question") is None
    hold = psql(migrated, """
        select id || '|' || state || '|' || reason
          from resolution.work_request_budget_hold limit 1
    """)
    hold_id, state, reason = hold.split("|")
    assert (state, reason) == ("cycle_blocked", "repeated_question_cycle")

    # Missing authority/rationale is refused.
    err = psql(migrated, f"""
        select resolution.work_request_budget_extend('{rid}', p_added_repeated_question => 1)
    """, expect_fail=True)
    assert "authority_or_rationale_missing" in err

    # An extension that does not fix the repeated-question rule keeps the
    # hold, records the continued hold, and still allows retry later.
    psql(migrated, f"""
        select resolution.work_request_budget_extend(
            '{rid}', 0, 0, 0, 0, 0, 0, 0, 0,
            'owner', 'owner-request', 'extra latency budget', 'ext-1')
    """)
    assert psql(migrated, f"""
        select state || '|' || attempt_count || '|' || reason
          from resolution.work_request_budget_hold where id='{hold_id}'
    """) == "cycle_blocked|1|repeated_question_cycle"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_budget_ledger
         where hold_id='{hold_id}' and kind='hold_release' and not allowed
           and reason='repeated_question_cycle'
    """) == "1"

    # Idempotent replay returns the same extension id; conflict refused.
    ext_id = psql(migrated, f"""
        select resolution.work_request_budget_extend(
            '{rid}', 0, 0, 0, 0, 0, 0, 0, 0,
            'owner', 'owner-request', 'extra latency budget', 'ext-1')
    """)
    err = psql(migrated, f"""
        select resolution.work_request_budget_extend(
            '{rid}', 1, 0, 0, 0, 0, 0, 0, 0,
            'owner', 'owner-request', 'different terms', 'ext-1')
    """, expect_fail=True)
    assert "work_request_budget_extend: conflict" in err

    # Extending the repeated-question rule releases the hold via normal
    # checks and records both the debit and the release.
    psql(migrated, f"""
        select resolution.work_request_budget_extend(
            '{rid}', 0, 0, 0, 0, 0, 1, 0, 0,
            'owner', 'owner-request', 'one more examination', 'ext-2')
    """)
    assert psql(migrated, f"""
        select state || '|' || (released_request_id is not null)::text || '|' || reason
          from resolution.work_request_budget_hold where id='{hold_id}'
    """) == "released|true|released"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_budget_ledger
         where hold_id='{hold_id}' and kind='hold_release' and allowed
           and reason='released'
    """) == "1"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_budget_ledger
         where hold_id='{hold_id}' and kind='generated_request' and allowed
    """) == "1"
    assert psql(migrated, f"""
        select state from resolution.work_request_budget_status
         where root_request_id='{rid}'
    """) == "active"


def test_launch_receipt_debit_boundary_and_unique(migrated):
    set_limit(migrated, "max_harness_executions", 1)
    root = insert_request(migrated, title="Exec root", description="exec q")
    c1, _ = claim(migrated, "devops")
    assert c1
    # Pre-bind release never debits.
    psql(migrated, f"""
        select resolution.work_request_claim_release('{c1}', 'launch_failed')
    """)
    assert psql(migrated, """
        select count(*) from resolution.work_request_budget_ledger
         where kind='harness_execution' and allowed
    """) == "0"

    # First launch receipt: one debit.
    c2, _ = claim(migrated, "devops")
    assert c2
    job2 = f"job-{uuid.uuid4().hex[:8]}"
    bind(migrated, c2, job2)
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_budget_ledger
         where kind='harness_execution' and allowed and claim_id='{c2}'
    """) == "1"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_budget_ledger
         where kind='harness_execution' and allowed
           and evidence->>'harness_job_id' = '{job2}'
    """) == "1"

    # Binding the same claim twice is refused; no second debit.
    err = psql(migrated, f"""
        select resolution.work_request_claim_bind_job('{c2}', 'job-other', 'devops')
    """, expect_fail=True)
    assert "claim_already_bound" in err

    # Post-bind failure keeps the debit; at the limit the next claim is
    # refused with a visible ledger refusal and no new claim row.
    psql(migrated, f"""
        select resolution.work_request_claim_release('{c2}', 'job_failed')
    """)
    assert psql(migrated, """
        select count(*) from resolution.work_request_budget_ledger
         where kind='harness_execution' and allowed
    """) == "1"
    assert claim(migrated, "devops") is None
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_budget_ledger
         where kind='refusal' and not allowed
           and reason='budget_exhausted:max_harness_executions'
    """) == "1"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_claim
         where request_id='{root}' and state='ACTIVE'
    """) == "0"

    # Raising the configurable limit permits a retry: new claim + new bind
    # is a second debit, and each bound claim has exactly one debit.
    set_limit(migrated, "max_harness_executions", 2)
    c3, _ = claim(migrated, "devops")
    assert c3
    job3 = f"job-{uuid.uuid4().hex[:8]}"
    bind(migrated, c3, job3)
    assert psql(migrated, """
        select count(*) from resolution.work_request_budget_ledger
         where kind='harness_execution' and allowed
    """) == "2"
    assert psql(migrated, """
        select count(distinct claim_id) from resolution.work_request_budget_ledger
         where kind='harness_execution' and allowed
    """) == "2"


def link_child(db: str, parent: str, child: str, key: str):
    psql(db, f"""
        select resolution.work_request_edge_record(
            '{parent}', '{child}', 'caused_followup', '{{}}'::jsonb,
            'workrequest-lane', 'lane', 'lane:1', 'link-{key}')
    """)


def test_claim_next_reserves_against_active_unbound_claims(migrated):
    set_limit(migrated, "max_harness_executions", 1)
    root = insert_request(migrated, title="First")
    child = insert_request(migrated, title="Second")
    link_child(migrated, root, child, "reserve")
    first = claim(migrated, "devops")
    assert first is not None
    # The first claim (same root) is active/unbound and reserves the single
    # execution; the second candidate in the lineage is refused.
    assert claim(migrated, "devops") is None


def test_concurrent_claims_serialize_per_root(migrated):
    set_limit(migrated, "max_harness_executions", 1)
    root = insert_request(migrated, title="Concurrent A", description="ca")
    child = insert_request(migrated, title="Concurrent B", description="cb")
    link_child(migrated, root, child, "concurrent")
    results: list[str] = []
    lock = threading.Lock()

    def worker():
        out = psql(migrated, "select coalesce((select claim_id::text from resolution.work_request_claim_next('devops', 120)),'none')")
        with lock:
            results.append(out)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    claimed = [r for r in results if r != "none"]
    assert len(claimed) == 1, results
    assert psql(migrated, "select count(*) from resolution.work_request_claim where state='ACTIVE'") == "1"


def test_outcome_spend_never_blocks_and_is_recorded(migrated):
    set_limit(migrated, "max_inference_spend_usd", 0, True)
    rid = insert_request(migrated, title="Spend", description="spend q")
    cid, _ = claim(migrated, "devops")
    job = f"job-{uuid.uuid4().hex[:8]}"
    bind(migrated, cid, job)
    complete(migrated, cid, rid, job, evidence={"cost_usd": "0.75"})
    assert psql(migrated, f"""
        select business_status from resolution.work_request where id='{rid}'
    """) == "COMPLETED"
    assert psql(migrated, f"""
        select coalesce(sum(amount),0)::text from resolution.work_request_budget_ledger
         where root_request_id='{rid}' and kind='inference_spend' and allowed
    """) == "0.75"
    assert psql(migrated, f"""
        select state from resolution.work_request_budget_status
         where root_request_id='{rid}'
    """) == "active"

    # Malformed cost is ignored and never blocks the outcome.
    rid2 = insert_request(migrated, title="Bad spend", description="bad spend q")
    cid2, _ = claim(migrated, "devops")
    job2 = f"job-{uuid.uuid4().hex[:8]}"
    bind(migrated, cid2, job2)
    complete(migrated, cid2, rid2, job2, evidence={"cost": "not-a-number"})
    assert psql(migrated, f"""
        select business_status from resolution.work_request where id='{rid2}'
    """) == "COMPLETED"


def test_status_and_refusal_query(migrated):
    set_limit(migrated, "max_children_per_request", 0)
    rid, out = make_completed_source(migrated, description="status q")
    followup(migrated, out, description="status child")
    status = psql(migrated, f"""
        select generated_requests_used || '|' || max_total_requests_limit || '|'
               || holds_waiting || '|' || holds_cycle_blocked || '|' || state
          from resolution.work_request_budget_status
         where root_request_id='{rid}'
    """)
    assert status == "0|25|1|0|held"
    refusals = psql(migrated, f"""
        select count(*) from resolution.work_request_budget_ledger
         where root_request_id='{rid}' and kind='refusal' and not allowed
    """)
    assert refusals == "1"


def test_lifetime_expiry_holds_and_refuses(migrated):
    rid = insert_request(migrated, title="Expiring", description="expiry q")
    psql(migrated, f"select resolution.work_request_budget_ensure('{rid}')")
    psql(migrated, f"""
        update resolution.work_request_budget
           set expires_at = now() - interval '1 minute'
         where root_request_id = '{rid}'
    """)
    assert claim(migrated, "devops") is None
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_budget_ledger
         where root_request_id='{rid}' and kind='refusal' and not allowed
           and reason='budget_expired'
    """) >= "1"
