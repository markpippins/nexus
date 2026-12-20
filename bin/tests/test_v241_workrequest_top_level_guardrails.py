"""Guards and functional tests for V241 (top-level WorkRequest creation guardrails).

Covers:
  * additive/idempotent migration and ledger row;
  * creator role verification (planner/architect allowed, others rejected,
    disabled creator rejected, blank actor still invalid_created_by);
  * duplicate open request rejection by role + request kind + fingerprint;
  * independent-root cap, including follow-up children, zero cap, disabled cap.

Run:
  python3 -m pytest bin/tests/test_v241_workrequest_top_level_guardrails.py -q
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

V241 = REPO_ROOT / "sql" / "V241__workrequest_top_level_guardrails.sql"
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

CREATE TABLE resolution.migration_ledger (
  schema_name text NOT NULL,
  migration_label text NOT NULL,
  description text,
  applied_by text,
  applied_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (schema_name, migration_label)
);

CREATE TABLE tackle.roles (
  name text PRIMARY KEY
);
INSERT INTO tackle.roles (name) VALUES
  ('devops'), ('builder'), ('reviewer'), ('inspector'), ('analyst'),
  ('architect'), ('planner'), ('engineer');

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

def test_v241_migration_is_additive_and_contains_guardrails():
    assert V241.is_file(), f"missing {V241}"
    code = code_of(V241.read_text(encoding="utf-8"))
    assert "V241" in V241.name
    assert not re.search(r"\b(DROP\s+TABLE|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    text = V241.read_text(encoding="utf-8")
    assert "BEGIN;" in body_of(text)
    assert "COMMIT;" in body_of(text)
    for token in (
        "work_request_creator_role",
        "work_request_root_limit",
        "creator_role_not_authorized",
        "duplicate_request",
        "root_limit_reached",
        "pg_advisory_xact_lock(hashtext('work_request_create:top_level'))",
        "resolution.work_request_question_fingerprint",
        "resolution.migration_ledger",
        "V241__workrequest_top_level_guardrails",
        "ON CONFLICT (schema_name, migration_label) DO NOTHING",
    ):
        assert token in code, f"missing vocabulary: {token}"
    assert "INSERT INTO resolution.work_request_creator_role" in code
    assert "INSERT INTO resolution.work_request_root_limit" in code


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


@pytest.fixture(scope="module")
def migrated_template():
    name = f"e2e_wr_guard_v241_tpl_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", name], env=ENV, capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert created.returncode == 0, "cannot create template DB"
    seeded = apply_script(name, SKELETON)
    assert seeded.returncode == 0, f"skeleton failed: {seeded.stderr}"
    try:
        for script in PREREQUISITES + [V241]:
            result = apply_script(name, script.read_text(encoding="utf-8"))
            assert result.returncode == 0, f"apply {script.name} failed: {result.stderr}"
        yield name
    finally:
        subprocess.run(
            ["dropdb", "-w", name], env=ENV, capture_output=True,
            stdin=subprocess.DEVNULL,
        )


@pytest.fixture
def migrated(migrated_template):
    name = f"e2e_wr_guard_v241_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", "-T", migrated_template, name],
        env=ENV, capture_output=True, stdin=subprocess.DEVNULL,
    )
    assert created.returncode == 0, f"cannot clone throwaway DB: {created.stderr}"
    try:
        yield name
    finally:
        subprocess.run(
            ["dropdb", "-w", name], env=ENV, capture_output=True,
            stdin=subprocess.DEVNULL,
        )


def q(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def create_sql(
    *,
    role: str = "devops",
    title: str = "Guardrail subject",
    description: str = "Guardrail test description.",
    kind: str | None = "build",
    context: dict | None = None,
    created_by: str = "planner",
) -> str:
    ctx = json.dumps(context or {}).replace("'", "''")
    kind_sql = "NULL" if kind is None else q(kind)
    return f"""
        select resolution.work_request_create(
          {q(title)}, {q(description)}, {q(role)}, {kind_sql},
          '{ctx}'::jsonb, '{{}}'::jsonb, '[]'::jsonb, {q(created_by)}
        )::text
    """


def create_request(db: str, **kwargs) -> str:
    return psql(db, create_sql(**kwargs))


def create_fails(db: str, **kwargs) -> str:
    return psql(db, create_sql(**kwargs), expect_fail=True)


def set_root_limit(db: str, max_open_roots: int, enabled: bool = True):
    psql(db, f"""
        update resolution.work_request_root_limit
           set max_open_roots = {max_open_roots},
               enabled = {'true' if enabled else 'false'}
         where scope = 'global';
    """)


def count_requests(db: str) -> int:
    return int(psql(db, "select count(*) from resolution.work_request"))


# ── migration idempotency ---------------------------------------------------

def test_v241_double_apply_is_idempotent(migrated):
    body = without_transaction(body_of(V241.read_text(encoding="utf-8")))
    rolled = apply_script(migrated, f"BEGIN;\n{body}\nROLLBACK;\n")
    assert rolled.returncode == 0, f"re-apply failed: {rolled.stderr}"

    again = apply_script(migrated, V241.read_text(encoding="utf-8"))
    assert again.returncode == 0, f"second apply failed: {again.stderr}"
    assert psql(migrated, "select count(*) from resolution.work_request_creator_role") == "2"
    assert psql(migrated, "select count(*) from resolution.work_request_root_limit") == "1"
    assert psql(migrated, "select count(*) from resolution.migration_ledger where schema_name='sql' and migration_label='V241__workrequest_top_level_guardrails'") == "1"


# ── creator role guardrail --------------------------------------------------

def test_authorized_planner_and_architect_create_requests(migrated):
    planner_id = create_request(migrated, created_by="planner", title="Planner root")
    architect_id = create_request(
        migrated,
        created_by="architect",
        role="builder",
        kind="attestation",
        title="Architect root",
        description="Architect-specific description.",
    )

    for rid, actor, target_role in (
        (planner_id, "planner", "devops"),
        (architect_id, "architect", "builder"),
    ):
        row = psql(
            migrated,
            f"select business_status || '|' || created_by from resolution.work_request where id='{rid}'",
        )
        assert row == f"APPROVED|{actor}"
        assert psql(
            migrated,
            f"select role from resolution.request_role_eligibility where request_id='{rid}'",
        ) == target_role


def test_unauthorized_or_disabled_creator_role_is_rejected(migrated):
    for actor in ("engineer", "devops", "ghost-role"):
        err = create_fails(migrated, created_by=actor, title=f"Rejected {actor}")
        assert "creator_role_not_authorized" in err
    assert count_requests(migrated) == 0

    err = create_fails(migrated, created_by="   ", title="Blank actor")
    assert "invalid_created_by" in err

    psql(migrated, "update resolution.work_request_creator_role set enabled=false where role='planner'")
    err = create_fails(migrated, created_by="planner", title="Disabled planner")
    assert "creator_role_not_authorized" in err
    assert count_requests(migrated) == 0


# ── duplicate guardrail -----------------------------------------------------

def test_duplicate_open_request_is_rejected(migrated):
    first = create_request(
        migrated,
        role="devops",
        kind="build",
        title="Duplicate normalization subject",
        description="Compare list and detail payloads.",
        context={"objective": "Fix the Widget!"},
        created_by="planner",
    )

    err = create_fails(
        migrated,
        role="devops",
        kind="build",
        title="Duplicate normalization subject",
        description="Compare list and detail payloads.",
        context={"objective": "  fix   the widget  "},
        created_by="architect",
    )
    assert "duplicate_request" in err
    assert count_requests(migrated) == 1

    # Same objective with a different target role is allowed.
    other_role = create_request(
        migrated,
        role="builder",
        kind="build",
        title="Different target role",
        description="Compare list and detail payloads.",
        context={"objective": "Fix the Widget!"},
        created_by="planner",
    )
    assert other_role != first
    assert count_requests(migrated) == 2

    # Same objective and role with a different request kind is allowed.
    other_kind = create_request(
        migrated,
        role="devops",
        kind="attestation",
        title="Different request kind",
        description="Compare list and detail payloads.",
        context={"objective": "Fix the Widget!"},
        created_by="planner",
    )
    assert other_kind != first
    assert count_requests(migrated) == 3

    # Description normalization also detects duplicates when no objective exists.
    desc_first = create_request(
        migrated,
        role="devops",
        kind="decision",
        title="Description fingerprint subject",
        description="Compare list and detail payloads.",
        context={},
        created_by="planner",
    )
    err = create_fails(
        migrated,
        role="devops",
        kind="decision",
        title="Description fingerprint subject",
        description="  compare   list and detail payloads!! ",
        context={},
        created_by="planner",
    )
    assert "duplicate_request" in err
    assert count_requests(migrated) == 4

    # A completed/consumed request does not block a later create.
    psql(
        migrated,
        f"update resolution.work_request set business_status='COMPLETED', consumed_at=now() where id='{first}'",
    )
    replacement = create_request(
        migrated,
        role="devops",
        kind="build",
        title="Duplicate normalization subject",
        description="Compare list and detail payloads.",
        context={"objective": "Fix the Widget!"},
        created_by="planner",
    )
    assert replacement != first
    assert count_requests(migrated) == 5


# ── independent-root cap ----------------------------------------------------

def test_independent_root_cap_counts_only_open_roots(migrated):
    set_root_limit(migrated, 2, enabled=True)
    first = create_request(migrated, role="devops", title="Root one")
    second = create_request(migrated, role="builder", title="Root two")

    err = create_fails(migrated, role="architect", title="Root three")
    assert "root_limit_reached" in err
    assert count_requests(migrated) == 2

    # A child with an active caused_followup edge is not an independent root.
    child_id = str(uuid.uuid4())
    psql(
        migrated,
        f"""
        insert into resolution.work_request
          (id, title, description, business_status, request_kind, context, created_by)
        values
          ('{child_id}', 'Follow-up child', 'Child request.', 'APPROVED', 'build',
           '{{}}'::jsonb, 'planner');
        insert into resolution.request_role_eligibility (request_id, role)
        values ('{child_id}', 'engineer');
        insert into resolution.work_request_edge
          (parent_work_request_id, child_work_request_id, edge_type)
        values ('{second}', '{child_id}', 'caused_followup');
        """,
    )
    err = create_fails(migrated, role="architect", title="Root three after child")
    assert "root_limit_reached" in err
    assert count_requests(migrated) == 3

    # Cancelling/completing a root frees a slot.
    psql(
        migrated,
        f"update resolution.work_request set business_status='CANCELLED' where id='{first}'",
    )
    third = create_request(migrated, role="architect", title="Root three after cancel")
    assert third not in (first, second, child_id)
    assert count_requests(migrated) == 4


def test_root_cap_zero_rejects_first_root(migrated):
    set_root_limit(migrated, 0, enabled=True)
    err = create_fails(migrated, title="Blocked by zero cap")
    assert "root_limit_reached" in err
    assert count_requests(migrated) == 0


def test_disabled_root_cap_allows_creation_past_max(migrated):
    set_root_limit(migrated, 1, enabled=False)
    ids = [
        create_request(
            migrated,
            role="devops",
            title=f"Root {i}",
            context={"objective": f"Disabled-cap root objective {i}"},
        )
        for i in range(3)
    ]
    assert len(set(ids)) == 3
    assert count_requests(migrated) == 3
