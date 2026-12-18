"""Hermetic tests for Tackle task binding in tackle.workrequest_lane.

No database or psycopg2 is used. The fake connection answers the task
resolution query with controlled rows, so unknown, inactive, wrong-role,
and stale-persona tasks are pinned to fail closed without dispatching.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from tackle import workrequest_lane as lane


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._rows: list[tuple] = []

    def execute(self, sql, params=()):
        self.conn.executed.append((sql, params))
        rows, names = self.conn.handler(sql, params)
        self._rows = rows
        self.description = [SimpleNamespace(name=n) for n in names] if names else None

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class FakeConn:
    def __init__(self, handler):
        self.handler = handler
        self.executed: list[tuple[str, tuple]] = []

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass


def claim_row(**overrides):
    row = {
        "claim_id": "11111111-1111-4111-8111-111111111111",
        "request_id": "22222222-2222-4222-8222-222222222222",
        "role": "architect",
        "title": "Decide the rollout order for Campaign 1",
        "description": "Decide whether the lane should fail closed on a stale persona.",
        "context": json.dumps({
            "objective": "Decide the fail-closed rollout order.",
            "tackle_task_slug": "decide-architecture",
            "acceptance_criteria": ["Record the decision and rationale"],
        }),
        "constraints": {},
        "request_kind": None,
        "prior_business_status": "APPROVED",
        "lease_expires_at": "2026-12-18T03:00:00+00:00",
    }
    row.update(overrides)
    return row


TASK_NAMES = [
    "task_slug", "role", "active", "acceptance_criteria",
    "prompt_id", "prompt_slug", "prompt_version", "prompt_title",
    "prompt_body", "latest_prompt_version",
]


def task_row(**overrides):
    row = {
        "task_slug": "decide-architecture",
        "role": "architect",
        "active": True,
        "acceptance_criteria": [
            "Architecture decision is recorded in peb.decisions",
            "Decision includes rationale and trade-offs",
            "If decision requires more analysis, questions are raised",
            "Output: decision (approved / rejected / deferred)",
        ],
        "prompt_id": "5b2b242e-334c-49fc-b5a7-88f4d2b9fbf9",
        "prompt_slug": "opencode-persona",
        "prompt_version": 4,
        "prompt_title": "Architect (opencode persona) — decisions, governance, ratification",
        "prompt_body": "# Architect persona v4 body",
        "latest_prompt_version": 4,
    }
    row.update(overrides)
    return row


def make_conn(task=None):
    def handler(sql, params):
        if "FROM tackle.tasks" in sql:
            rows = [tuple(task.values())] if task is not None else []
            return rows, TASK_NAMES
        if "work_request_claim_release" in sql:
            return [], []
        return [], []

    return FakeConn(handler)


def test_task_slug_of_reads_context_slug():
    assert lane.task_slug_of(claim_row()) == "decide-architecture"
    assert lane.task_slug_of(claim_row(context={"task_slug": " review-change "})) == "review-change"
    assert lane.task_slug_of(claim_row(context={"objective": "no task"})) is None
    assert lane.task_slug_of(claim_row(context={})) is None


def test_build_prompt_without_task_has_no_task_section():
    prompt = lane.build_prompt("architect", claim_row(context={"objective": "x"}))
    assert "Tackle task:" not in prompt
    assert "Task acceptance criteria" not in prompt


def test_build_prompt_with_task_uses_task_contract_first():
    prompt = lane.build_prompt("architect", claim_row(), task=task_row())

    assert "Tackle task: decide-architecture" in prompt
    assert "prompt version 4" in prompt
    assert "current version 4" in prompt
    assert "# Architect persona v4 body" in prompt
    assert "Architecture decision is recorded in peb.decisions" in prompt
    # Resolution order: task contract wins, WorkRequest supplies subject.
    assert "take precedence over the WorkRequest" in prompt
    assert "this WorkRequest supplies" in prompt
    # Decision output contract is rendered for the agent.
    assert "Decision output:" in prompt
    assert "approved / rejected / deferred" in prompt
    assert "trade_offs" in prompt
    # Prompt resolution order: the task contract is rendered before the
    # subject-specific WorkRequest acceptance criteria.
    assert prompt.index("Architecture decision is recorded") < prompt.index(
        "\nAcceptance criteria:"
    )
    assert "Record the decision and rationale" in prompt


def test_resolve_task_happy_path():
    conn = make_conn(task_row())
    task, reason = lane.resolve_task(conn, "architect", "decide-architecture")
    assert reason is None
    assert task["task_slug"] == "decide-architecture"
    assert task["prompt_version"] == 4


def test_resolve_task_unknown_fails_closed():
    task, reason = lane.resolve_task(make_conn(None), "architect", "no-such-task")
    assert task is None
    assert reason == "task_unknown"


def test_resolve_task_inactive_fails_closed():
    task, reason = lane.resolve_task(make_conn(task_row(active=False)), "architect", "decide-architecture")
    assert task is None
    assert reason == "task_inactive"


def test_resolve_task_role_mismatch_fails_closed():
    task, reason = lane.resolve_task(make_conn(task_row(role="builder")), "architect", "decide-architecture")
    assert task is None
    assert reason == "task_role_mismatch"


def test_resolve_task_stale_persona_fails_closed():
    task, reason = lane.resolve_task(
        make_conn(task_row(prompt_version=1, latest_prompt_version=4)),
        "architect",
        "decide-architecture",
    )
    assert task is None
    assert reason == "stale_prompt"


def test_dispatch_with_unresolved_task_releases_claim_and_never_calls_harness():
    conn = make_conn(None)
    calls = []

    def fake_post(url, payload):
        calls.append((url, payload))
        return 202, {"job_id": "job-1"}

    result = lane.dispatch_claim(
        conn, {"role": "architect"}, claim_row(), http_post=fake_post
    )

    assert result["status"] == "error"
    assert "task 'decide-architecture' unresolved" in result["error"]
    assert calls == []
    release_params = [
        params for sql, params in conn.executed if "work_request_claim_release" in sql
    ]
    assert release_params and release_params[0][1] == "task_unresolved"


def test_dispatch_with_resolved_task_sends_task_prompt_to_harness():
    conn = make_conn(task_row())
    calls = []

    def fake_post(url, payload):
        calls.append((url, payload))
        return 202, {"job_id": "job-9"}

    result = lane.dispatch_claim(
        conn, {"role": "architect"}, claim_row(), http_post=fake_post
    )

    assert result == {
        "status": "dispatched",
        "claim_id": "11111111-1111-4111-8111-111111111111",
        "request_id": "22222222-2222-4222-8222-222222222222",
        "job_id": "job-9",
    }
    assert len(calls) == 1
    prompt = calls[0][1]["prompt"]
    assert "Tackle task: decide-architecture" in prompt
    assert "Architecture decision is recorded in peb.decisions" in prompt
    assert calls[0][1]["work_request_claim_id"] == "11111111-1111-4111-8111-111111111111"


def test_dispatch_without_task_slug_keeps_existing_behavior():
    conn = make_conn(None)
    calls = []

    def fake_post(url, payload):
        calls.append((url, payload))
        return 202, {"job_id": "job-7"}

    result = lane.dispatch_claim(
        conn,
        {"role": "architect"},
        claim_row(context={"objective": "no task named"}),
        http_post=fake_post,
    )

    assert result["status"] == "dispatched"
    assert "Tackle task:" not in calls[0][1]["prompt"]
