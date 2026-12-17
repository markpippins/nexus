#!/usr/bin/env python3
"""Guards and functional tests for V233 WorkRequest retry limit / dead letter.

V233 adds tackle.workrequest_lane.max_attempts (default 3) and
resolution.work_request_dead_letter. A claim release below the limit restores
the prior business_status as before. At or above the limit it records one
dead-letter row and cancels the request so workrequest_claim_next (and the
scheduled lane) cannot re-claim it.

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
V229 = REPO_ROOT / "sql" / "V229__workrequest_outcome_atomic_followup.sql"
V230 = REPO_ROOT / "sql" / "V230__workrequest_no_self_followup.sql"
V231 = REPO_ROOT / "sql" / "V231__workrequest_followup_prompt_context.sql"
V232 = REPO_ROOT / "sql" / "V232__work_request_create_role_targeted.sql"
V233 = REPO_ROOT / "sql" / "V233__workrequest_dead_letter.sql"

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
    name = f"e2e_wr_deadletter_v233_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    created = subprocess.run(
        ["createdb", "-w", name], env=ENV, capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    assert created.returncode == 0, "cannot create throwaway DB"
    seeded = apply_script(name, SKELETON)
    assert seeded.returncode == 0, f"skeleton failed: {seeded.stderr}"
    try:
        for path in (V228, V229, V230, V231, V232, V233):
            result = apply_script(name, path.read_text(encoding="utf-8"))
            assert result.returncode == 0, f"apply {path.name} failed: {result.stderr}"
        yield name
    finally:
        subprocess.run(
            ["dropdb", "-w", name], env=ENV, capture_output=True,
            stdin=subprocess.DEVNULL,
        )


def insert_request(db: str, role: str = "devops", title: str = "Retry proof") -> str:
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


def claim_next(db: str, role: str = "devops", lease: int = 60):
    row = psql(db, f"""
        select claim_id || '|' || request_id
          from resolution.work_request_claim_next('{role}', {lease})
    """)
    if not row:
        return None
    claim_id, request_id = row.split("|")
    return {"claim_id": claim_id, "request_id": request_id}


def release(db: str, claim_id: str, reason: str) -> None:
    psql(db, f"""
        select resolution.work_request_claim_release('{claim_id}', '{reason}')
    """)


def bind(db: str, claim_id: str, job_id: str, role: str = "devops") -> None:
    psql(db, f"""
        select resolution.work_request_claim_bind_job(
          '{claim_id}', '{job_id}', '{role}'
        )
    """)


def set_lane_max(db: str, role: str, max_attempts: int, enabled: bool = False) -> None:
    psql(db, f"""
        insert into tackle.workrequest_lane (role, enabled, max_attempts)
        values ('{role}', {'true' if enabled else 'false'}, {max_attempts})
        on conflict (role) do update
           set enabled = excluded.enabled,
               max_attempts = excluded.max_attempts
    """)


# ── static guards ───────────────────────────────────────────────────────────

def test_v233_is_additive_and_defines_dead_letter_surfaces():
    assert V233.is_file(), f"missing {V233}"
    code = code_of(V233.read_text(encoding="utf-8"))
    assert "V233" in V233.name
    assert not re.search(r"\b(DROP|TRUNCATE)\b", code, re.IGNORECASE)
    assert not re.search(r"(?im)^\s*DELETE\b|\bDELETE\s+FROM\b", code)
    assert "resolution.work_request_dead_letter" in code
    assert "tackle.workrequest_lane" in code
    assert "max_attempts" in code
    assert "resolution.work_request_claim_next" in code
    assert "resolution.work_request_claim_release" in code
    assert "work_request_dead_letter dl" in code
    assert "'CANCELLED'" in code


def test_v233_touches_no_protected_pipeline_surface():
    code = code_of(V233.read_text(encoding="utf-8")).lower()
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
    result = apply_script(migrated, V233.read_text(encoding="utf-8"))
    assert result.returncode == 0, f"double apply failed: {result.stderr}"
    assert psql(migrated, """
        select count(*)
          from information_schema.tables
         where table_schema = 'resolution'
           and table_name = 'work_request_dead_letter'
    """) == "1"


# ── retry limit boundary and dead-letter record ───────────────────────────

def test_retry_limit_defaults_to_three_and_fourth_claim_is_blocked(migrated):
    psql(migrated, """
        insert into tackle.workrequest_lane (role, enabled)
        values ('devops', false)
    """)
    assert psql(migrated, """
        select max_attempts from tackle.workrequest_lane where role='devops'
    """) == "3"

    request_id = insert_request(migrated)
    for attempt in (1, 2):
        c = claim_next(migrated)
        assert c and c["request_id"] == request_id
        bind(migrated, c["claim_id"], f"job-{attempt}")
        release(migrated, c["claim_id"], "job_failed")
        assert psql(migrated, f"""
            select business_status from resolution.work_request where id='{request_id}'
        """) == "APPROVED"
        assert psql(migrated, """
            select count(*) from resolution.work_request_dead_letter
        """) == "0"

    third = claim_next(migrated)
    assert third and third["request_id"] == request_id
    bind(migrated, third["claim_id"], "job-3")
    release(migrated, third["claim_id"], "job_failed")

    assert psql(migrated, f"""
        select state || '|' || release_reason
          from resolution.work_request_claim where id='{third["claim_id"]}'
    """) == "RELEASED|job_failed"
    assert psql(migrated, f"""
        select business_status || '|' || (consumed_at is null)
          from resolution.work_request where id='{request_id}'
    """) == "CANCELLED|true"
    assert psql(migrated, f"""
        select role || '|' || attempts || '|' || max_attempts || '|'
               || last_claim_id || '|' || coalesce(last_harness_job_id, '') || '|'
               || last_reason
          from resolution.work_request_dead_letter where request_id='{request_id}'
    """) == f"devops|3|3|{third['claim_id']}|job-3|job_failed"
    assert psql(migrated, f"""
        select count(*) from resolution.work_request_claim where request_id='{request_id}'
    """) == "3"
    assert claim_next(migrated) is None


@pytest.mark.parametrize("reason", [
    "job_failed", "job_timed_out", "job_cancelled",
    "no_outcome", "lease_expired", "launch_failed",
])
def test_each_release_reason_dead_letters_at_lane_max_attempts(migrated, reason):
    set_lane_max(migrated, "devops", 2)
    request_id = insert_request(migrated, role="devops", title=f"Reason {reason}")
    job_id = f"job-{reason}"

    first = claim_next(migrated)
    assert first and first["request_id"] == request_id
    bind(migrated, first["claim_id"], job_id)
    release(migrated, first["claim_id"], reason)
    assert psql(migrated, f"""
        select business_status from resolution.work_request where id='{request_id}'
    """) == "APPROVED"
    assert psql(migrated, """
        select count(*) from resolution.work_request_dead_letter
    """) == "0"

    second = claim_next(migrated)
    assert second and second["request_id"] == request_id
    bind(migrated, second["claim_id"], job_id + "-2")
    release(migrated, second["claim_id"], reason)

    expected_claim_state = "EXPIRED" if reason == "lease_expired" else "RELEASED"
    assert psql(migrated, f"""
        select state || '|' || release_reason
          from resolution.work_request_claim where id='{second["claim_id"]}'
    """) == f"{expected_claim_state}|{reason}"
    assert psql(migrated, f"""
        select business_status from resolution.work_request where id='{request_id}'
    """) == "CANCELLED"
    assert psql(migrated, f"""
        select role || '|' || attempts || '|' || max_attempts || '|'
               || last_reason
          from resolution.work_request_dead_letter where request_id='{request_id}'
    """) == f"devops|2|2|{reason}"
    assert claim_next(migrated) is None


def test_dead_letter_does_not_block_another_request(migrated):
    set_lane_max(migrated, "devops", 1)
    first_id = insert_request(migrated, role="devops", title="First to dead-letter")
    second_id = insert_request(migrated, role="devops", title="Second still claimable")

    c = claim_next(migrated)
    assert c and c["request_id"] == first_id
    release(migrated, c["claim_id"], "no_outcome")
    assert psql(migrated, f"""
        select business_status from resolution.work_request where id='{first_id}'
    """) == "CANCELLED"

    # The dead-letter row keeps the request out of claim_next even if someone
    # restores the status without clearing the dead letter.
    psql(migrated, f"""
        update resolution.work_request
           set business_status = 'APPROVED'
         where id = '{first_id}'
    """)
    c2 = claim_next(migrated)
    assert c2 and c2["request_id"] == second_id


def test_max_attempts_must_be_positive(migrated):
    message = psql(migrated, """
        insert into tackle.workrequest_lane (role, enabled, max_attempts)
        values ('devops', false, 0)
    """, expect_fail=True)
    assert "max_attempts" in message or "check constraint" in message.lower()


# ── scheduled lane loop stops after dead-letter ─────────────────────────────

def test_lane_tick_loop_stops_reclaiming_after_retry_limit(migrated):
    set_lane_max(migrated, "devops", 3, enabled=True)
    request_id = insert_request(migrated, role="devops", title="No outcome loop")
    dsn = dsn_for(migrated)

    sys.path.insert(0, str(REPO_ROOT / "python"))
    from tackle import workrequest_lane as lane

    import psycopg2

    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    posts: list[tuple[str, dict, str]] = []

    def fake_post(url: str, payload: dict) -> tuple[int, dict]:
        job_id = f"job-tick-{len(posts) + 1}"
        posts.append((url, payload, job_id))
        return 202, {"job_id": job_id}

    def dispatched(summary: dict) -> dict:
        return next(i for i in summary["items"] if i["action"] == "dispatched")

    try:
        first = lane.tick(conn, http_post=fake_post)
        assert (first["recovered"], first["claimed"],
                first["dispatched"], first["errors"]) == (0, 1, 1, 0)
        item1 = dispatched(first)
        job1 = f"job-tick-1"
        assert posts[-1][1]["work_request_claim_id"] == item1["claim_id"]
        assert request_id in posts[-1][1]["prompt"]
        bind(migrated, item1["claim_id"], job1)
        psql(migrated, f"""
            insert into nebula.harness_jobs (job_id, state)
            values ('{job1}', 'completed')
        """)

        second = lane.tick(conn, http_post=fake_post)
        assert (second["recovered"], second["claimed"],
                second["dispatched"], second["errors"]) == (1, 1, 1, 0)
        assert [i["reason"] for i in second["items"]
                if i["action"] == "recovered"] == ["no_outcome"]
        item2 = dispatched(second)
        job2 = "job-tick-2"
        bind(migrated, item2["claim_id"], job2)
        psql(migrated, f"""
            insert into nebula.harness_jobs (job_id, state)
            values ('{job2}', 'completed')
        """)

        third = lane.tick(conn, http_post=fake_post)
        assert (third["recovered"], third["claimed"],
                third["dispatched"], third["errors"]) == (1, 1, 1, 0)
        assert [i["reason"] for i in third["items"]
                if i["action"] == "recovered"] == ["no_outcome"]
        item3 = dispatched(third)
        job3 = "job-tick-3"
        bind(migrated, item3["claim_id"], job3)
        psql(migrated, f"""
            insert into nebula.harness_jobs (job_id, state)
            values ('{job3}', 'timed_out')
        """)

        fourth = lane.tick(conn, http_post=fake_post)
        assert (fourth["recovered"], fourth["claimed"],
                fourth["dispatched"], fourth["errors"]) == (1, 0, 0, 0)
        assert [i["reason"] for i in fourth["items"]
                if i["action"] == "recovered"] == ["job_timed_out"]
        assert len(posts) == 3

        assert psql(migrated, f"""
            select business_status from resolution.work_request where id='{request_id}'
        """) == "CANCELLED"
        assert psql(migrated, f"""
            select attempts || '|' || max_attempts || '|' || last_reason || '|'
                   || coalesce(last_harness_job_id, '')
              from resolution.work_request_dead_letter where request_id='{request_id}'
        """) == "3|3|job_timed_out|job-tick-3"
        assert psql(migrated, f"""
            select count(*) from resolution.work_request_claim where request_id='{request_id}'
        """) == "3"

        fifth = lane.tick(conn, http_post=fake_post)
        assert (fifth["recovered"], fifth["claimed"],
                fifth["dispatched"], fifth["errors"]) == (0, 0, 0, 0)
        assert len(posts) == 3
    finally:
        conn.close()
