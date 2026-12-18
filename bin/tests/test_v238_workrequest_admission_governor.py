#!/usr/bin/env python3
"""Guards and functional tests for V238 (Campaign 5 admission governor).

V238 adds one shared admission decision in SQL:
  * resolution.admission_limit — per-dimension configuration, read on every
    check so limit changes apply without restarting services.
  * resolution.work_request_admission_check(...) — global, role,
    provider_model, campaign, resource, writer, lineage, time, and priority
    limits over active claims plus non-terminal harness jobs (claim + job
    counted once).
  * capacity denial is a queue outcome, not a failed attempt: no claim, no
    attempt consumption, no dead-letter row; the request stays eligible.
  * admission events are append-only and metrics expose queue latency,
    completion rate, provider refusals, cost, retries, and dependency wait.
  * work_request_claim_next is admission-aware; claim_release accepts the
    non-attempt reason capacity_denied.

The fixtures apply V228–V235 in order, then V238. Every client call passes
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

V238 = REPO_ROOT / "sql" / "V238__workrequest_admission_governor.sql"
PREREQUISITES = [
    REPO_ROOT / "sql" / "V228__workrequest_lane_claim_outcome.sql",
    REPO_ROOT / "sql" / "V229__workrequest_outcome_atomic_followup.sql",
    REPO_ROOT / "sql" / "V230__workrequest_no_self_followup.sql",
    REPO_ROOT / "sql" / "V233__workrequest_dead_letter.sql",
    REPO_ROOT / "sql" / "V234__workrequest_requeue_support.sql",
    REPO_ROOT / "sql" / "V235__workrequest_durable_blocking.sql",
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
CREATE UNIQUE INDEX IF NOT EXISTS idx_work_request_edge_active_pair
    ON resolution.work_request_edge (parent_work_request_id, child_work_request_id)
    WHERE edge_type IN ('caused_followup', 'blocked_by')
      AND valid_until = 'infinity'::timestamptz;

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

def test_migration_is_v238_and_additive():
    assert V238.is_file(), f"missing {V238}"
    code = code_of(V238.read_text(encoding="utf-8"))
    assert "V238" in V238.name
    assert not re.search(r"\b(DROP\s+TABLE|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)


def test_protected_surfaces_are_untouched():
    code = code_of(V238.read_text(encoding="utf-8"))
    for surface in (
        "nebula.implementation_plans",
        "vision.tickets",
        "execution.requests",
        "execution_claim",
        "conduit-mcp/src",
        "execution_worker",
        "db_adapter",
        "admission_subscriber",
        "work_request_dead_letter",  # no schema change to retry/dead-letter tables
    ):
        # The release function keeps the existing dead-letter upsert; only the
        # capacity_denied branch skips it. The table definition itself is not
        # altered by V238.
        if surface == "work_request_dead_letter":
            assert "ALTER TABLE resolution.work_request_dead_letter" not in code
            continue
        assert surface not in code, f"migration touches protected surface: {surface}"


def test_admission_vocabulary_is_present():
    code = code_of(V238.read_text(encoding="utf-8"))
    for token in (
        "admission_limit",
        "work_request_admission_active",
        "work_request_admission_check",
        "work_request_admission_event",
        "work_request_admission_metrics",
        "forbid_work_request_admission_event_mutation",
        "capacity_denied",
        "global",
        "role",
        "provider_model",
        "campaign",
        "resource",
        "writer",
        "lineage",
        "time",
        "priority",
        "queue_latency_seconds",
        "completion_rate",
        "provider_refusals",
        "total_cost",
        "retries",
        "dependency_wait_seconds",
    ):
        assert token in code, f"missing vocabulary: {token}"


def test_limits_are_configuration_not_hardcoded_caps():
    code = code_of(V238.read_text(encoding="utf-8"))
    assert "resolution.admission_limit" in code
    # Seed rows are the only literal cap values; checks read the table.
    assert "INSERT INTO resolution.admission_limit" in code
    assert re.search(r"FROM\s+resolution\.admission_limit", code)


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
    name = f"e2e_wr_admission_v238_{os.getpid()}_{uuid.uuid4().hex[:6]}"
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
    for script in PREREQUISITES + [V238]:
        result = apply_script(db, script.read_text(encoding="utf-8"))
        assert result.returncode == 0, f"apply {script.name} failed: {result.stderr}"
    return db


def insert_request(db: str, *, status: str = "APPROVED", role: str = "devops",
                   title: str = "Admission subject", context: dict | None = None) -> str:
    request_id = str(uuid.uuid4())
    ctx = context or {}
    import json as _json
    ctx_sql = _json.dumps(ctx).replace("'", "''")
    psql(db, f"""
        insert into resolution.work_request
          (id, title, description, business_status, request_kind, context)
        values
          ('{request_id}', '{title}', 'Admission test.', '{status}', 'build',
           '{ctx_sql}'::jsonb);
        insert into resolution.request_role_eligibility (request_id, role)
        values ('{request_id}', '{role}');
    """)
    return request_id


def set_limit(db: str, dimension: str, key: str, max_active: int, reserved: int = 0):
    psql(db, f"""
        insert into resolution.admission_limit
          (dimension, dimension_key, max_active, reserved, enabled)
        values ('{dimension}', '{key}', {max_active}, {reserved}, true)
        on conflict (dimension, dimension_key) do update
          set max_active = excluded.max_active,
              reserved = excluded.reserved,
              enabled = true,
              updated_at = now();
    """)


def disable_all(db: str):
    psql(db, "update resolution.admission_limit set enabled = false")


def check(db: str, *, role: str = "devops", request_id: str | None = None,
          provider_model: str | None = None, campaign: str | None = None,
          resource: str | None = None, lineage: str | None = None,
          priority: str | None = None, writer: str | None = None,
          time_window: str | None = None, claim_id: str | None = None) -> str:
    def lit(value):
        return "null" if value is None else "'" + str(value).replace("'", "''") + "'"
    rid = f"'{request_id}'::uuid" if request_id else "null"
    cid = f"'{claim_id}'::uuid" if claim_id else "null"
    return psql(db, f"""
        select allowed || '|' || coalesce(denied_dimension, '') || '|' ||
               coalesce(denied_key, '') || '|' || coalesce(reason, '')
          from resolution.work_request_admission_check(
            {lit(role)}, {rid}, {lit(provider_model)}, {lit(campaign)},
            {lit(resource)}, {lit(lineage)}, {lit(priority)},
            {lit(writer)}, {lit(time_window)}, {cid}
          )
    """)


def insert_active_claim(db: str, *, role: str = "devops", request_id: str | None = None,
                        job_id: str | None = None, context: dict | None = None) -> str:
    request_id = request_id or insert_request(db, role=role, context=context)
    claim_id = str(uuid.uuid4())
    psql(db, f"""
        insert into resolution.work_request_claim
          (id, request_id, role, state, prior_business_status, harness_job_id,
           lease_expires_at)
        values
          ('{claim_id}', '{request_id}', '{role}', 'ACTIVE', 'APPROVED',
           {f"'{job_id}'" if job_id else 'null'},
           now() + interval '900 seconds');
    """)
    return claim_id


# ── apply / idempotence ─────────────────────────────────────────────────────

def test_double_apply_is_idempotent(migrated):
    body = without_transaction(V238.read_text(encoding="utf-8"))
    rolled = apply_script(migrated, f"BEGIN;\n{body}\nROLLBACK;\n")
    assert rolled.returncode == 0, f"re-apply failed: {rolled.stderr}"


def test_seeded_limits_are_configuration_rows(migrated):
    rows = psql(migrated, """
        select dimension || ':' || dimension_key || ':' || max_active || ':' || reserved
          from resolution.admission_limit order by dimension
    """)
    assert "global:*:6:2" in rows
    assert "campaign:*:3:0" in rows
    assert "role:*:4:0" in rows
    assert "writer:*:1:0" in rows


# ── per-dimension limits (AC1) ──────────────────────────────────────────────

def test_global_limit_enforced_claim_and_exposes_queue_outcome(migrated):
    disable_all(migrated)
    set_limit(migrated, "global", "*", 2, 0)
    r1 = insert_request(migrated, title="one")
    r2 = insert_request(migrated, title="two")
    r3 = insert_request(migrated, title="three")

    c1 = psql(migrated, "select claim_id || '|' || request_id from resolution.work_request_claim_next('devops', 60)")
    assert c1.split("|")[1] == r1
    c2 = psql(migrated, "select claim_id || '|' || request_id from resolution.work_request_claim_next('devops', 60)")
    assert c2.split("|")[1] == r2

    # Saturated: capacity rejection is a queue outcome. Request stays APPROVED.
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{r3}'") == "APPROVED"
    assert psql(migrated, f"select count(*) from resolution.work_request_claim where request_id='{r3}'") == "0"
    assert psql(migrated, f"select count(*) from resolution.work_request_dead_letter where request_id='{r3}'") == "0"
    assert psql(migrated, f"select count(*) from resolution.work_request_admission_event where request_id='{r3}' and allowed=false and dimension='global'") == "1"


def test_role_limit_is_a_separate_dimension(migrated):
    disable_all(migrated)
    set_limit(migrated, "role", "devops", 1, 0)
    insert_active_claim(migrated, role="devops")
    # Another role is unaffected: no single global limit is the sole control.
    assert check(migrated, role="builder").startswith("true|")
    assert check(migrated, role="devops").startswith("false|role|devops|")


def test_provider_model_resource_lineage_time_priority_limits(migrated):
    disable_all(migrated)
    cid = insert_active_claim(migrated, role="devops", context={
        "campaign": "camp-1",
        "resource": "gpu",
        "lineage": "root-1",
        "priority": "normal",
        "provider_model": "provider/model-a",
        "time_window": "2026-12-18T10",
        "writer": "writer-1",
    })

    cases = [
        ("provider_model", "provider/model-a", {"provider_model": "provider/model-a"}),
        ("campaign", "camp-1", {"campaign": "camp-1"}),
        ("resource", "gpu", {"resource": "gpu"}),
        ("writer", "writer-1", {"writer": "writer-1"}),
        ("lineage", "root-1", {"lineage": "root-1"}),
        ("time", "2026-12-18T10", {"time_window": "2026-12-18T10"}),
        ("priority", "normal", {"priority": "normal"}),
    ]
    for dimension, key, kwargs in cases:
        set_limit(migrated, dimension, key, 1, 0)
        result = check(migrated, **kwargs)
        assert result == f"false|{dimension}|{key}|capacity_denied", (dimension, result)
        # A different key on the same dimension remains admissible.
        other = dict(kwargs)
        for field in other:
            other[field] = key + "-other"
        assert check(migrated, **other).startswith("true|"), (dimension, other)

    # Excluding the subject claim (harness /run-direct path) admits its own claim.
    assert check(migrated, claim_id=cid, provider_model="provider/model-a", campaign="camp-1").startswith("true|")


def test_reserved_capacity_is_used_by_priority_only(migrated):
    disable_all(migrated)
    set_limit(migrated, "global", "*", 2, 1)
    insert_active_claim(migrated, role="devops")
    # Normal work sees 1 usable slot (2 - 1 reserved) and is now denied.
    assert check(migrated, role="devops", priority="normal").startswith("false|global|")
    # High-priority work may use the reserved slot and is admitted.
    assert check(migrated, role="devops", priority="high").startswith("true|")


def test_active_count_combines_claims_and_running_jobs_once(migrated):
    disable_all(migrated)
    set_limit(migrated, "global", "*", 2, 0)
    # One ACTIVE claim bound to one running job counts once.
    job1 = f"job-{uuid.uuid4()}"
    insert_active_claim(migrated, role="devops", job_id=job1)
    psql(migrated, f"insert into nebula.harness_jobs (job_id, role, model, state, started_at) values ('{job1}', 'devops', 'p/m', 'accepted', now())")
    assert psql(migrated, "select count(*) from resolution.work_request_admission_active()") == "1"
    assert check(migrated, role="devops").startswith("true|")

    # A running job with no ACTIVE claim adds one more active unit -> saturated.
    job2 = f"job-{uuid.uuid4()}"
    psql(migrated, f"insert into nebula.harness_jobs (job_id, role, model, state, started_at) values ('{job2}', 'builder', 'p/m', 'accepted', now())")
    assert psql(migrated, "select count(*) from resolution.work_request_admission_active()") == "2"
    assert check(migrated, role="devops").startswith("false|global|")

    # A terminal job is not active.
    psql(migrated, f"update nebula.harness_jobs set state='completed' where job_id='{job2}'")
    assert check(migrated, role="devops").startswith("true|")


# ── saturation / queue-not-dead-letter (AC2) ────────────────────────────────

def test_capacity_denied_release_is_non_attempt_and_no_dead_letter(migrated):
    disable_all(migrated)
    set_limit(migrated, "role", "devops", 1, 0)
    request_id = insert_request(migrated)
    claim_id = insert_active_claim(migrated, role="devops", request_id=request_id)
    psql(migrated, f"update resolution.work_request set business_status='DISPATCHED' where id='{request_id}'")
    psql(migrated, f"select resolution.work_request_claim_release('{claim_id}'::uuid, 'capacity_denied')")
    assert psql(migrated, f"select business_status from resolution.work_request where id='{request_id}'") == "APPROVED"
    assert psql(migrated, f"select state || '|' || release_reason from resolution.work_request_claim where id='{claim_id}'") == "RELEASED|capacity_denied"
    assert psql(migrated, f"select count(*) from resolution.work_request_dead_letter where request_id='{request_id}'") == "0"

    # Repeated capacity denials never consume the retry budget (max_attempts=3).
    for _ in range(5):
        row = psql(migrated, "select claim_id from resolution.work_request_claim_next('devops', 60)")
        assert row
        psql(migrated, f"select resolution.work_request_claim_release('{row}'::uuid, 'capacity_denied')")
    assert psql(migrated, f"select count(*) from resolution.work_request_dead_letter where request_id='{request_id}'") == "0"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{request_id}'") == "APPROVED"
    # Capacity-denied rows are excluded from attempt counts.
    assert psql(migrated, f"select count(*) from resolution.work_request_claim where request_id='{request_id}' and release_reason='capacity_denied'") == "6"


def test_saturation_leaves_request_queued_and_recovers_when_limit_rises(migrated):
    disable_all(migrated)
    set_limit(migrated, "global", "*", 1, 0)
    request_id = insert_request(migrated)
    other = insert_active_claim(migrated, role="builder")

    # Saturated by another active unit.
    assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"
    assert psql(migrated, f"select business_status from resolution.work_request where id='{request_id}'") == "APPROVED"
    assert psql(migrated, f"select count(*) from resolution.work_request_claim where request_id='{request_id}'") == "0"

    # Change the limit through configuration only; no restart.
    set_limit(migrated, "global", "*", 2, 0)
    claimed = psql(migrated, "select request_id from resolution.work_request_claim_next('devops', 60)")
    assert claimed == request_id
    assert psql(migrated, f"select count(*) from resolution.work_request_claim where request_id='{request_id}' and state='ACTIVE'") == "1"


# ── duplicate tick protection (AC3) ─────────────────────────────────────────

def test_repeated_claim_tick_cannot_create_duplicate_claims(migrated):
    disable_all(migrated)
    request_id = insert_request(migrated)
    first = psql(migrated, "select request_id from resolution.work_request_claim_next('devops', 60)")
    assert first == request_id
    # Repeated tick invocation sees the ACTIVE claim and creates nothing.
    for _ in range(3):
        assert psql(migrated, "select count(*) from resolution.work_request_claim_next('devops', 60)") == "0"
    assert psql(migrated, f"select count(*) from resolution.work_request_claim where request_id='{request_id}'") == "1"


def test_duplicate_tick_race_creates_only_one_claim(migrated):
    disable_all(migrated)
    set_limit(migrated, "global", "*", 10, 0)
    request_id = insert_request(migrated)
    procs = []
    for _ in range(4):
        procs.append(subprocess.Popen(
            [*PSQL, "-d", migrated, "-v", "ON_ERROR_STOP=1", "-Atc",
             "select count(*) from resolution.work_request_claim_next('devops', 60)"],
            env=ENV, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            stdin=subprocess.DEVNULL,
        ))
    outputs = [p.communicate(timeout=60) for p in procs]
    for proc, (out, err) in zip(procs, outputs):
        assert proc.returncode == 0, err
    assert sum(1 for out, _ in outputs if out.strip() == "1") == 1
    assert psql(migrated, f"select count(*) from resolution.work_request_claim where request_id='{request_id}'") == "1"


# ── immutability + metrics (AC3) ────────────────────────────────────────────

def test_admission_event_is_append_only(migrated):
    disable_all(migrated)
    set_limit(migrated, "role", "devops", 0, 0)
    result = check(migrated, role="devops")
    assert result.startswith("false|role|")
    event_id = psql(migrated, "select id from resolution.work_request_admission_event limit 1")
    message = psql(migrated, f"update resolution.work_request_admission_event set reason='x' where id='{event_id}'", expect_fail=True)
    assert "append-only" in message
    message = psql(migrated, f"delete from resolution.work_request_admission_event where id='{event_id}'", expect_fail=True)
    assert "append-only" in message


def test_metrics_view_exposes_required_readouts(migrated):
    disable_all(migrated)
    set_limit(migrated, "provider_model", "p/m", 0, 0)
    # Provider-model refusal event.
    assert check(migrated, role="devops", provider_model="p/m").startswith("false|provider_model|")

    child = insert_request(migrated, role="builder", title="blocker")
    parent = insert_request(migrated, role="devops", title="blocked")
    psql(migrated, f"""
        insert into resolution.work_request_edge
          (parent_work_request_id, child_work_request_id, edge_type, created_at)
        values ('{parent}', '{child}', 'blocked_by', now() - interval '10 seconds');
    """)
    claim_id = psql(migrated, f"""
        insert into resolution.work_request_claim
          (request_id, role, state, prior_business_status, claimed_at,
           lease_expires_at, release_reason)
        values ('{parent}', 'devops', 'COMPLETED', 'APPROVED',
                now() + interval '5 seconds', now() + interval '900 seconds', null)
        returning id
    """).splitlines()[0]
    # One retry claim row on the same request (non-capacity release).
    psql(migrated, f"""
        insert into resolution.work_request_claim
          (request_id, role, state, prior_business_status, claimed_at,
           lease_expires_at, released_at, release_reason)
        values ('{parent}', 'devops', 'RELEASED', 'APPROVED', now(),
                now() + interval '900 seconds', now(), 'job_failed');
        insert into resolution.work_request_outcome
          (request_id, claim_id, harness_job_id, role, outcome_type, summary, evidence)
        values ('{parent}', '{claim_id}'::uuid, 'job-1', 'devops', 'completed',
                'done', '{{"cost_usd": 1.25}}'::jsonb);
    """)
    row = psql(migrated, """
        select (queue_latency_seconds is not null) || '|' ||
               (completion_rate is not null) || '|' ||
               provider_refusals || '|' || total_cost || '|' ||
               retries || '|' || (dependency_wait_seconds is not null)
          from resolution.work_request_admission_metrics
    """)
    parts = row.split("|")
    assert parts[0] == "true"
    assert parts[1] == "true"
    assert int(parts[2]) >= 1
    assert abs(float(parts[3]) - 1.25) < 1e-6
    assert int(parts[4]) == 1
    assert parts[5] == "true"
