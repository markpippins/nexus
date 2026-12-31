"""Hermetic tests for tackle.workrequest_lane.

These tests do not import psycopg2 and do not touch a database. The fake
connection implements the small cursor surface the lane uses, so the claim,
dispatch, recovery, and stale-claim paths are pinned without a live server.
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
        "role": "devops",
        "title": "Parity check: helium and thallium execution-read payloads",
        "description": "Compare the read-only payloads and report the result.",
        "context": json.dumps({
            "objective": "Establish whether the two payloads differ.",
            "acceptance_criteria": ["Record matched/mismatched counts", "Record evidence"],
        }),
        "constraints": {},
        "request_kind": "attestation",
        "prior_business_status": "APPROVED",
        "lease_expires_at": "2026-12-16T03:00:00+00:00",
    }
    row.update(overrides)
    return row


def names_for(sql: str) -> list[str]:
    if "work_request_claim_next" in sql:
        return [
            "claim_id", "request_id", "role", "title", "description", "context",
            "constraints", "request_kind", "prior_business_status", "lease_expires_at",
        ]
    if "FROM tackle.workrequest_lane" in sql:
        return ["id", "role", "enabled", "project_dir", "timeout_ms", "lease_seconds"]
    if "lease_expires_at <=" in sql or "nebula.harness_jobs" in sql:
        return ["claim_id", "request_id", "reason"]
    return []


def make_conn(*, claim=None, expired=None, terminal=None, release_error=None):
    def handler(sql, params):
        if "work_request_claim_next" in sql:
            return ([tuple(claim.values())] if claim else []), names_for(sql)
        if "FROM tackle.workrequest_lane" in sql:
            return [], names_for(sql)
        if "lease_expires_at <=" in sql:
            rows = [tuple(r.values()) for r in (expired or [])]
            return rows, names_for(sql)
        if "nebula.harness_jobs" in sql:
            rows = [tuple(r.values()) for r in (terminal or [])]
            return rows, names_for(sql)
        if "work_request_claim_release" in sql:
            if release_error:
                raise RuntimeError(release_error)
            return [], []
        return [], []

    return FakeConn(handler)


def test_role_lease_helpers_bind_scope_for_isolation():
    conn = make_conn()
    lane.check_role_lease_available(conn, "engineer", scope="private")
    lane.consume_role_lease(conn, "engineer", lease_id="99999999-9999-4999-8999-999999999999", scope="private")

    lease_calls = [
        (sql, params) for sql, params in conn.executed
        if "tackle.role_leases" in sql
    ]
    assert lease_calls[0][1] == ("engineer", "private")
    assert lease_calls[1][1] == ("99999999-9999-4999-8999-999999999999", "engineer", "private")


def test_build_prompt_names_request_claim_acceptance_and_outcome_command():
    prompt = lane.build_prompt("devops", claim_row())

    assert "WorkRequest id: 22222222-2222-4222-8222-222222222222" in prompt
    assert "Claim id: 11111111-1111-4111-8111-111111111111" in prompt
    assert "Record matched/mismatched counts" in prompt
    assert "bin/workrequest-outcome.py" in prompt
    assert "--claim-id 11111111-1111-4111-8111-111111111111" in prompt
    assert "Do not edit nebula.implementation_plans" in prompt


def test_one_shot_boundary_surrounds_the_outcome_command():
    prompt = lane.build_prompt("devops", claim_row())
    assert prompt.startswith("One-shot harness run (AGENTS.md R13)")
    assert "Skip interactive session routines" in prompt
    assert "inbox and forum checks" in prompt
    assert prompt.index("bin/workrequest-outcome.py") < prompt.index("stop immediately")
    assert "No further tool calls" in prompt


def test_build_prompt_requires_a_different_role_for_followup_suggestion():
    prompt = lane.build_prompt("reviewer", claim_row(role="reviewer"))

    assert "--suggested-role <other-role>" in prompt
    assert "Never suggest the same role" in prompt
    assert "--suggested-role <role>" not in prompt


def test_build_prompt_hands_concrete_suggested_role_and_evidence_contract():
    list_url = "http://localhost:3101/api/work-requests?limit=100&offset=0"
    detail_url = "http://localhost:3101/api/work-requests/468aa85c-8b75-44ea-885f-2d5ca9dfdcf2"
    prompt = lane.build_prompt(
        "devops",
        claim_row(
            context={
                "objective": "Compare list and detail payloads.",
                "suggested_role": "builder",
                "list_url": list_url,
                "detail_url": detail_url,
            }
        ),
    )

    assert "Requested follow-up role: builder" in prompt
    assert "--suggested-role builder" in prompt
    assert "already includes `--suggested-role builder`; do not omit it." in prompt
    assert f'"list_url": "{list_url}"' in prompt
    assert f'"detail_url": "{detail_url}"' in prompt
    assert '"matched": "<int>"' in prompt
    assert '"mismatched": "<int>"' in prompt
    assert '"unreadable": "<int>"' in prompt


def test_build_prompt_ignores_same_role_suggestion_and_accepts_alias():
    same_role = lane.build_prompt(
        "devops",
        claim_row(context={"objective": "x", "suggested_role": "devops"}),
    )
    assert "Requested follow-up role:" not in same_role
    assert "--suggested-role devops" not in same_role

    aliased = lane.build_prompt(
        "devops",
        claim_row(context={"objective": "x", "suggested_followup_role": "builder"}),
    )
    assert "Requested follow-up role: builder" in aliased
    assert "--suggested-role builder" in aliased


def test_assistance_review_command_requires_an_explicit_disposition():
    ctx = {"source_work_request_id": "root", "source_outcome_id": "abc", "source_outcome_type": "blocked"}
    prompt = lane.build_prompt("reviewer", claim_row(role="reviewer", context=ctx))
    template = prompt.split("--evidence-json '", 1)[1].split("'", 1)[0]
    assert json.loads(template)["disposition"] == "<resolved|unresolved>"
    assert "Otherwise use unresolved" in prompt
    assert "A summary alone cannot release the parent" in prompt
    assert "Keep `list_url`" not in prompt


def test_assistance_review_preserves_url_evidence_requirements():
    ctx = {"source_work_request_id": "root", "source_outcome_id": "abc", "source_outcome_type": "blocked",
           "list_url": "https://example.org/list"}
    prompt = lane.build_prompt("reviewer", claim_row(role="reviewer", context=ctx))
    template = json.loads(prompt.split("--evidence-json '", 1)[1].split("'", 1)[0])
    assert {"list_url", "matched", "disposition", "result"} <= template.keys()
    assert "Keep `list_url`" in prompt


def test_ordinary_followups_and_decisions_keep_their_own_evidence_contract():
    ctx = {"source_work_request_id": "root", "source_outcome_id": "abc", "source_outcome_type": "blocked"}
    for role, kind, context in [
        ("reviewer", "attestation", {**ctx, "source_outcome_type": "completed"}),
        ("reviewer", "attestation", {**ctx, "source_outcome_id": ""}),
        ("reviewer", "attestation", {**ctx, "source_work_request_id": ""}),
        ("reviewer", "build", ctx),
        ("architect", "decision", ctx),
        ("tester", "attestation", ctx),
    ]:
        prompt = lane.build_prompt(role, claim_row(role=role, request_kind=kind, context=context))
        assert "--evidence-json '<json object>'" in prompt
        assert "disposition" not in prompt


def test_build_prompt_accepts_dict_context():
    prompt = lane.build_prompt("devops", claim_row(context={"objective": "dict objective"}))
    assert "Objective: dict objective" in prompt


def test_build_prompt_renders_source_outcome_evidence_and_live_urls():
    list_url = "http://localhost:3101/api/work-requests?status=CANCELLED"
    detail_url = "http://localhost:3101/api/work-requests/468aa85c-8b75-44ea-885f-2d5ca9dfdcf2"
    prompt = lane.build_prompt(
        "reviewer",
        claim_row(
            context={
                "objective": "Review parity result from source outcome.",
                "source_outcome_id": "outcome-1",
                "source_outcome_summary": "Parity check clean: 4 matched.",
                "source_outcome_evidence": {
                    "list_url": list_url,
                    "detail_url": detail_url,
                    "counts": {"matched": 4, "mismatched": 0},
                },
                "live_urls": [list_url, detail_url],
            }
        ),
    )

    assert "Source outcome: outcome-1" in prompt
    assert "Source outcome summary: Parity check clean: 4 matched." in prompt
    assert "Source outcome evidence:" in prompt
    assert '"matched": 4' in prompt
    assert "Live URLs:" in prompt
    assert f"- {list_url}" in prompt
    assert f"- {detail_url}" in prompt
    assert prompt.count(f"- {list_url}") == 1


def test_tick_claims_and_dispatches_with_job_binding():
    conn = make_conn(claim=claim_row())
    calls = []

    def fake_post(url, payload):
        calls.append((url, payload))
        return 202, {"job_id": "job-abc", "state": "accepted"}

    summary = lane.tick(
        conn,
        lanes=[{
            "role": "devops", "enabled": True,
            "project_dir": "/home/codex/dev/nexus",
            "timeout_ms": 120000, "lease_seconds": 600,
        }],
        http_post=fake_post,
        harness_url="http://harness.test",
    )

    assert summary["claimed"] == 1
    assert summary["dispatched"] == 1
    assert summary["errors"] == 0
    assert len(calls) == 1
    url, payload = calls[0]
    assert url == "http://harness.test"
    assert payload["role"] == "devops"
    assert payload["work_request_claim_id"] == "11111111-1111-4111-8111-111111111111"
    assert payload["channel"] == "workrequest"
    assert payload["async"] is True
    assert payload["work_dir"] == "/home/codex/dev/nexus"
    assert payload["timeout_ms"] == 120000
    assert "22222222-2222-4222-8222-222222222222" in payload["prompt"]


def test_tick_passes_lane_lease_seconds_to_claim():
    conn = make_conn(claim=None)

    lane.tick(
        conn,
        lanes=[{"role": "devops", "enabled": True, "lease_seconds": 1234}],
        http_post=lambda *_: (202, {"job_id": "unused"}),
    )

    claim_calls = [c for c in conn.executed if "work_request_claim_next" in c[0]]
    assert claim_calls
    assert claim_calls[0][1] == ("devops", 1234)


def test_tick_does_nothing_when_no_claim_is_available():
    conn = make_conn(claim=None)
    calls = []

    summary = lane.tick(
        conn,
        lanes=[{"role": "devops", "enabled": True}],
        http_post=lambda url, payload: calls.append(payload) or (202, {"job_id": "x"}),
    )

    assert summary["claimed"] == 0
    assert summary["dispatched"] == 0
    assert calls == []


def test_dispatch_failure_releases_claim_as_launch_failed():
    conn = make_conn(claim=claim_row())

    summary = lane.tick(
        conn,
        lanes=[{"role": "devops", "enabled": True}],
        http_post=lambda *_: (409, {"error": "claim_validation_failed"}),
    )

    assert summary["claimed"] == 1
    assert summary["dispatched"] == 0
    assert summary["errors"] == 1
    releases = [c for c in conn.executed if "work_request_claim_release" in c[0]]
    assert releases
    assert releases[0][1] == ("11111111-1111-4111-8111-111111111111", "launch_failed")


def test_dispatch_exception_releases_claim():
    conn = make_conn(claim=claim_row())

    def boom(*_):
        raise OSError("harness down")

    summary = lane.tick(
        conn,
        lanes=[{"role": "devops", "enabled": True}],
        http_post=boom,
    )

    assert summary["errors"] == 1
    releases = [c for c in conn.executed if "work_request_claim_release" in c[0]]
    assert releases[0][1][1] == "launch_failed"


def test_recover_expired_and_terminal_job_claims():
    conn = make_conn(
        expired=[{"claim_id": "c-expired", "request_id": "r-expired", "reason": "lease_expired"}],
        terminal=[{"claim_id": "c-failed", "request_id": "r-failed", "reason": "job_failed"}],
    )

    recovered = lane.recover_claims(conn)

    assert [r["claim_id"] for r in recovered] == ["c-expired", "c-failed"]
    releases = [c for c in conn.executed if "work_request_claim_release" in c[0]]
    assert releases[0][1] == ("c-expired", "lease_expired")
    assert releases[1][1] == ("c-failed", "job_failed")


def test_release_of_already_settled_claim_is_not_an_error():
    conn = make_conn(
        expired=[{"claim_id": "c-race", "request_id": "r-race", "reason": "lease_expired"}],
        release_error="work_request_claim_release: claim_not_active",
    )

    assert lane.recover_claims(conn) == []


def test_disabled_lane_is_skipped():
    conn = make_conn(claim=claim_row())
    calls = []

    summary = lane.tick(
        conn,
        lanes=[{"role": "devops", "enabled": False}],
        http_post=lambda url, payload: calls.append(payload) or (202, {"job_id": "x"}),
    )

    assert summary["claimed"] == 0
    assert calls == []


def test_build_prompt_carries_request_kind_and_constraints():
    prompt = lane.build_prompt(
        "devops",
        claim_row(
            request_kind="attestation",
            constraints=json.dumps({"safety_constraints": ["Do not edit the plan pipeline."]}),
        ),
    )

    assert "Request kind: attestation" in prompt
    assert "Constraints:" in prompt
    assert "Do not edit the plan pipeline." in prompt


def test_build_prompt_omits_empty_request_kind_and_constraints():
    prompt = lane.build_prompt(
        "devops",
        claim_row(request_kind="", constraints={}),
    )

    assert "Request kind:" not in prompt
    assert "Constraints:" not in prompt


def test_scheduler_runner_drives_lane_tick_outside_shadow(monkeypatch):
    from tackle import agent_scheduler_runner as asr

    calls = []

    def fake_tick(conn):
        calls.append(conn)
        return {"recovered": 0, "claimed": 1, "dispatched": 1, "errors": 0, "items": []}

    monkeypatch.setattr(lane, "tick", fake_tick)
    sentinel_conn = object()

    summary = asr.run_workrequest_lane_tick(sentinel_conn, shadow=False)

    assert calls == [sentinel_conn]
    assert summary["claimed"] == 1
    assert summary["dispatched"] == 1


def test_scheduler_runner_skips_lane_tick_in_shadow(monkeypatch):
    from tackle import agent_scheduler_runner as asr

    calls = []
    monkeypatch.setattr(lane, "tick", lambda conn: calls.append(conn))

    assert asr.run_workrequest_lane_tick(object(), shadow=True) is None
    assert asr.run_workrequest_lane_tick(None, shadow=False) is None
    assert calls == []


def test_scheduler_runner_isolates_lane_tick_failure(monkeypatch):
    from tackle import agent_scheduler_runner as asr

    def boom(_conn):
        raise RuntimeError("lane unavailable")

    monkeypatch.setattr(lane, "tick", boom)

    summary = asr.run_workrequest_lane_tick(object(), shadow=False)

    assert summary["errors"] == 1
    assert "lane unavailable" in summary["items"][0]["error"]


def test_tick_exits_already_running_when_advisory_lock_is_held():
    def handler(sql, params):
        if "pg_try_advisory_lock" in sql:
            return [(False,)], ["acquired"]
        return [], []

    conn = FakeConn(handler)
    calls = []
    summary = lane.tick(
        conn,
        lanes=[{"role": "devops", "enabled": True}],
        http_post=lambda url, payload: calls.append(payload) or (202, {"job_id": "x"}),
    )

    assert summary["already_running"] is True
    assert summary["claimed"] == 0
    assert calls == []
    assert not any("work_request_claim_next" in c[0] for c in conn.executed)


def test_dispatch_capacity_denied_is_a_queue_outcome_not_an_error():
    conn = make_conn(claim=claim_row())

    summary = lane.tick(
        conn,
        lanes=[{"role": "devops", "enabled": True}],
        http_post=lambda *_: (429, {
            "error": "capacity_denied",
            "outcome": "CAPACITY_DENIED",
            "admission": {"dimension": "global", "limit": 2, "active": 2},
        }),
    )

    assert summary["claimed"] == 1
    assert summary["dispatched"] == 0
    assert summary["queued"] == 1
    assert summary["errors"] == 0
    releases = [c for c in conn.executed if "work_request_claim_release" in c[0]]
    assert releases
    assert releases[0][1] == ("11111111-1111-4111-8111-111111111111", "capacity_denied")
