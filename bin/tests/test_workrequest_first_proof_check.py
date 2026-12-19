#!/usr/bin/env python3
# topology-inventory: ignore-file - test fixture SQL strings are not live reads.
"""Hermetic tests for the read-only first-proof verifier.

No database is required. A fake fetch supplies the query rows and the real
committed plan artifact supplies the proof contract. The tests pin the passing
receipt with record IDs, every failure mode, SELECT-only SQL, the read-only
session setting, and the CLI's one-JSON-receipt output.
"""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

BIN = Path(__file__).resolve().parents[1]
REPO = BIN.parent
MODULE_PATH = BIN / "verify-workrequest-first-proof.py"
ARTIFACT = REPO / "docs" / "workrequest-first-proof-build-plan.json"

_spec = importlib.util.spec_from_file_location(
    "verify_workrequest_first_proof", MODULE_PATH
)
assert _spec and _spec.loader
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)

SOURCE_ID = "11111111-1111-4111-8111-111111111111"
CLAIM_ID = "22222222-2222-4222-8222-222222222222"
JOB_ID = "job-first-proof-1"
OUTCOME_ID = "33333333-3333-4333-8333-333333333333"
EDGE_ID = "44444444-4444-4444-8444-444444444444"
FOLLOWUP_ID = "55555555-5555-4555-8555-555555555555"
OTHER_EDGE_ID = "66666666-6666-4666-8666-666666666666"
OTHER_CHILD_ID = "77777777-7777-4777-8777-777777777777"

EVIDENCE = {
    "matched": 4,
    "mismatched": 0,
    "unreadable": 0,
    "compared_fields": ["id", "title", "description", "business_status"],
    "list_url": "http://localhost:3101/api/work-requests?limit=100&offset=0",
    "detail_url": "http://localhost:3101/api/work-requests/468aa85c-8b75-44ea-885f-2d5ca9dfdcf2",
    "list_status": 200,
    "detail_status": 200,
    "target_work_request_id": "468aa85c-8b75-44ea-885f-2d5ca9dfdcf2",
}


def _plan() -> dict:
    return mod.load_plan(ARTIFACT)


def _fixture(plan: dict) -> dict:
    contract = plan["proof_contract"]
    target_role = contract["target_role"]
    follow_up_role = contract["follow_up_role"]
    summary = (
        "Parity check completed: list and detail payloads match on id, title, "
        "description, and business_status (4 matched, 0 mismatched, 0 unreadable)."
    )
    return {
        "lanes": [
            {
                "id": 7,
                "role": target_role,
                "enabled": True,
                "timeout_ms": 600000,
                "lease_seconds": 900,
                "max_attempts": 3,
            }
        ],
        "chains": [
            {
                "outcome_id": OUTCOME_ID,
                "source_request_id": SOURCE_ID,
                "claim_id": CLAIM_ID,
                "harness_job_id": JOB_ID,
                "outcome_role": target_role,
                "outcome_type": "completed",
                "outcome_summary": summary,
                "outcome_evidence": copy.deepcopy(EVIDENCE),
                "suggested_role": follow_up_role,
                "outcome_created_at": "2026-12-17T21:25:18Z",
                "edge_id": EDGE_ID,
                "edge_parent_request_id": SOURCE_ID,
                "edge_child_request_id": FOLLOWUP_ID,
                "edge_type": "caused_followup",
                "edge_metadata": {
                    "created_by": target_role,
                    "outcome_id": OUTCOME_ID,
                },
                "edge_created_at": "2026-12-17T21:25:18Z",
                "source_request_kind": "attestation",
            }
        ],
        "requests": {
            SOURCE_ID: [
                {
                    "id": SOURCE_ID,
                    "title": "First WorkRequest proof - timer-atomic follow-up",
                    "description": "Perform a read-only parity check.",
                    "request_kind": "attestation",
                    "business_status": "COMPLETED",
                    "created_by": "planner",
                    "consumed_at": "2026-12-17T21:25:18Z",
                    "created_at": "2026-12-17T21:23:46Z",
                }
            ],
            FOLLOWUP_ID: [
                {
                    "id": FOLLOWUP_ID,
                    "title": "Follow-up: Parity check completed",
                    "description": "Follow-up from the parity check outcome.",
                    "request_kind": "build",
                    "business_status": "APPROVED",
                    "created_by": target_role,
                    "consumed_at": None,
                    "created_at": "2026-12-17T21:25:18Z",
                }
            ],
        },
        "eligibility": {
            SOURCE_ID: [{"role": target_role}],
            FOLLOWUP_ID: [{"role": follow_up_role}],
        },
        "claims": [
            {
                "id": CLAIM_ID,
                "request_id": SOURCE_ID,
                "role": target_role,
                "state": "COMPLETED",
                "harness_job_id": JOB_ID,
                "claimed_at": "2026-12-17T21:24:04Z",
                "bound_at": "2026-12-17T21:24:04Z",
                "lease_expires_at": "2026-12-17T21:39:04Z",
                "released_at": "2026-12-17T21:25:18Z",
                "release_reason": None,
            }
        ],
        "outcomes": [
            {
                "id": OUTCOME_ID,
                "request_id": SOURCE_ID,
                "claim_id": CLAIM_ID,
                "harness_job_id": JOB_ID,
                "role": target_role,
                "outcome_type": "completed",
                "summary": summary,
                "evidence": copy.deepcopy(EVIDENCE),
                "suggested_role": follow_up_role,
                "created_at": "2026-12-17T21:25:18Z",
            }
        ],
        "caused_edges": [
            {
                "id": EDGE_ID,
                "parent_work_request_id": SOURCE_ID,
                "child_work_request_id": FOLLOWUP_ID,
                "edge_type": "caused_followup",
                "metadata": {"created_by": target_role, "outcome_id": OUTCOME_ID},
                "created_at": "2026-12-17T21:25:18Z",
            }
        ],
        "blocked_edges": [{"count": 0}],
        "jobs": [
            {
                "job_id": JOB_ID,
                "role": target_role,
                "state": "completed",
                "exit_code": 0,
                "started_at": "2026-12-17T21:24:04Z",
                "finished_at": "2026-12-17T21:25:42Z",
            }
        ],
        "digests": [
            {"t": entry["label"], "count": entry["rows"], "md5": entry["md5"]}
            for entry in plan["pipeline_boundary"]["baseline_digests"]
        ],
    }


class FakeFetch:
    def __init__(self, db: dict, digest_sql: str):
        self.db = db
        self.digest_sql = digest_sql
        self.calls: list[tuple[str, tuple]] = []

    def __call__(self, sql: str, params: tuple | list = ()):
        params = tuple(params)
        self.calls.append((sql, params))
        if sql == mod.LANE_SQL:
            return copy.deepcopy(self.db["lanes"])
        if sql in (mod.CHAIN_SQL_LATEST, mod.CHAIN_SQL_PINNED):
            return copy.deepcopy(self.db["chains"])
        if sql == mod.REQUEST_SQL:
            return copy.deepcopy(self.db["requests"].get(str(params[0]), []))
        if sql == mod.ELIGIBILITY_SQL:
            return copy.deepcopy(self.db["eligibility"].get(str(params[0]), []))
        if sql == mod.CLAIMS_SQL:
            return copy.deepcopy(self.db["claims"])
        if sql == mod.OUTCOMES_SQL:
            return copy.deepcopy(self.db["outcomes"])
        if sql == mod.CAUSED_EDGES_SQL:
            return copy.deepcopy(self.db["caused_edges"])
        if sql == mod.BLOCKED_EDGES_SQL:
            return copy.deepcopy(self.db["blocked_edges"])
        if sql == mod.JOB_SQL:
            return copy.deepcopy(
                [job for job in self.db["jobs"] if job["job_id"] == str(params[0])]
            )
        if sql == self.digest_sql:
            return copy.deepcopy(self.db["digests"])
        raise AssertionError(f"unexpected SQL: {sql[:100]!r}")


def _run(db: dict | None = None, **kwargs):
    plan = _plan()
    database = db if db is not None else _fixture(plan)
    fetch = FakeFetch(database, mod._digest_sql(plan))
    receipt = mod.run_check(
        plan,
        fetch,
        plan_path=str(ARTIFACT),
        checked_at="2026-12-18T00:00:00Z",
        **kwargs,
    )
    return receipt, fetch


def _check(receipt: dict, check_id: str) -> dict:
    return next(item for item in receipt["checks"] if item["id"] == check_id)


def test_valid_live_shape_passes_with_record_ids():
    plan = _plan()
    receipt, fetch = _run()
    assert receipt["passed"] is True
    assert receipt["status"] == "PASS"
    assert receipt["receipt_type"] == "workrequest_first_proof_check"
    assert receipt["schema"] == mod.RECEIPT_SCHEMA
    assert receipt["checked_at"] == "2026-12-18T00:00:00Z"
    assert receipt["plan"]["path"] == str(ARTIFACT)
    assert receipt["plan"]["schema"] == plan["schema"]
    assert receipt["plan"]["source_steering_record_id"] == (
        plan["source_steering"]["record_id"]
    )
    assert receipt["plan"]["proof_contract"] == plan["proof_contract"]
    assert receipt["selection"] == {
        "mode": "latest_matching_chain",
        "source_request_id": SOURCE_ID,
    }
    assert receipt["record_ids"] == {
        "lane_id": 7,
        "source_request_id": SOURCE_ID,
        "claim_id": CLAIM_ID,
        "harness_job_id": JOB_ID,
        "outcome_id": OUTCOME_ID,
        "followup_request_id": FOLLOWUP_ID,
        "followup_edge_id": EDGE_ID,
    }
    assert [item["id"] for item in receipt["checks"]] == list(
        mod.READ_ONLY_CHECK_IDS
    )
    assert all(item["passed"] for item in receipt["checks"])
    assert any(sql == mod.CHAIN_SQL_LATEST for sql, _ in fetch.calls)
    assert not any(sql == mod.CHAIN_SQL_PINNED for sql, _ in fetch.calls)


def test_pinned_request_id_uses_pinned_query_and_mode():
    receipt, fetch = _run(request_id=SOURCE_ID)
    assert receipt["passed"] is True
    assert receipt["selection"]["mode"] == "pinned_request"
    assert receipt["selection"]["source_request_id"] == SOURCE_ID
    pinned = [(sql, params) for sql, params in fetch.calls if sql == mod.CHAIN_SQL_PINNED]
    assert len(pinned) == 1
    assert pinned[0][1][-1] == SOURCE_ID


def test_missing_proof_chain_fails_and_keeps_all_checks():
    plan = _plan()
    db = _fixture(plan)
    db["chains"] = []
    receipt, _ = _run(db)
    assert receipt["passed"] is False
    assert receipt["status"] == "FAIL"
    assert [item["id"] for item in receipt["checks"]] == list(
        mod.READ_ONLY_CHECK_IDS
    )
    chain_check = _check(receipt, "proof_chain")
    assert chain_check["passed"] is False
    assert chain_check["actual"] is None
    assert receipt["record_ids"]["lane_id"] == 7
    assert all(
        value is None
        for key, value in receipt["record_ids"].items()
        if key != "lane_id"
    )
    assert _check(receipt, "scheduled_cli_lanes")["passed"] is True
    assert _check(receipt, "pipeline_boundary_baseline_digests")["passed"] is True


def test_disabled_lane_fails_scheduled_cli_lanes():
    plan = _plan()
    db = _fixture(plan)
    db["lanes"][0]["enabled"] = False
    receipt, _ = _run(db)
    assert receipt["passed"] is False
    lane_check = _check(receipt, "scheduled_cli_lanes")
    assert lane_check["passed"] is False
    assert lane_check["expected"] == 1
    assert lane_check["actual"] == 0
    assert receipt["record_ids"]["lane_id"] is None


def test_followup_role_mismatch_fails_follow_up_role():
    plan = _plan()
    db = _fixture(plan)
    db["eligibility"][FOLLOWUP_ID] = [{"role": "reviewer"}]
    receipt, _ = _run(db)
    assert receipt["passed"] is False
    check = _check(receipt, "follow_up_role")
    assert check["passed"] is False
    assert check["actual"] == "reviewer"


def test_duplicate_outcome_fails_durable_outcomes():
    plan = _plan()
    db = _fixture(plan)
    duplicate = copy.deepcopy(db["outcomes"][0])
    duplicate["id"] = "88888888-8888-4888-8888-888888888888"
    duplicate["claim_id"] = "99999999-9999-4999-8999-999999999999"
    db["outcomes"].append(duplicate)
    receipt, _ = _run(db)
    assert receipt["passed"] is False
    check = _check(receipt, "durable_outcomes")
    assert check["passed"] is False
    assert check["expected"] == 1
    assert check["actual"] == 2


def test_second_followup_edge_fails_linked_and_max_checks():
    plan = _plan()
    db = _fixture(plan)
    duplicate = copy.deepcopy(db["caused_edges"][0])
    duplicate["id"] = OTHER_EDGE_ID
    duplicate["child_work_request_id"] = OTHER_CHILD_ID
    db["caused_edges"].append(duplicate)
    receipt, _ = _run(db)
    assert receipt["passed"] is False
    link_check = _check(receipt, "linked_followups")
    assert link_check["passed"] is False
    assert link_check["expected"] == 1
    assert link_check["actual"] == 2
    max_check = _check(receipt, "max_followups_per_outcome")
    assert max_check["passed"] is False
    assert max_check["expected"] == 1
    assert max_check["actual"] == 2


def test_missing_job_or_unbound_claim_fails_harness_job_bindings():
    plan = _plan()
    db = _fixture(plan)
    db["jobs"] = []
    receipt, _ = _run(db)
    assert receipt["passed"] is False
    assert _check(receipt, "harness_job_bindings")["passed"] is False

    plan = _plan()
    db = _fixture(plan)
    db["claims"][0]["bound_at"] = None
    receipt, _ = _run(db)
    assert receipt["passed"] is False
    check = _check(receipt, "harness_job_bindings")
    assert check["passed"] is False
    assert check["actual"] == 0


def test_parity_evidence_missing_fails_lane_inputs():
    plan = _plan()
    db = _fixture(plan)
    del db["outcomes"][0]["evidence"]["matched"]
    receipt, _ = _run(db)
    assert receipt["passed"] is False
    assert _check(receipt, "lane_inputs")["passed"] is False
    assert _check(receipt, "parity_check_inputs")["passed"] is False
    assert _check(receipt, "parity_check_inputs")["actual"] == 0


def test_blocked_edge_between_source_and_followup_fails():
    plan = _plan()
    db = _fixture(plan)
    db["blocked_edges"] = [{"count": 1}]
    receipt, _ = _run(db)
    assert receipt["passed"] is False
    check = _check(receipt, "linked_followups")
    assert check["passed"] is False
    assert "blocked_by" in check["detail"]


def test_pipeline_digest_drift_fails():
    plan = _plan()
    db = _fixture(plan)
    db["digests"][0]["md5"] = "00000000000000000000000000000000"
    receipt, _ = _run(db)
    assert receipt["passed"] is False
    check = _check(receipt, "pipeline_boundary_baseline_digests")
    assert check["passed"] is False
    assert db["digests"][0]["t"] in check["detail"]


def test_plan_validation_rejects_bad_contract_and_mutating_digest_sql():
    plan = _plan()
    plan["schema"] = "other"
    with pytest.raises(mod.PlanError):
        mod.validate_plan(plan)

    plan = _plan()
    plan["pipeline_boundary"]["baseline_digest_sql"] = "DELETE FROM vision.tickets"
    with pytest.raises(mod.PlanError):
        mod.validate_plan(plan)

    plan = _plan()
    plan["pipeline_boundary"]["baseline_digest_sql"] = (
        "select 1; delete from vision.tickets"
    )
    with pytest.raises(mod.PlanError):
        mod.validate_plan(plan)

    plan = _plan()
    plan["proof_contract"]["target_role"] = ""
    with pytest.raises(mod.PlanError):
        mod.validate_plan(plan)


def test_sql_constants_are_select_only():
    mutating = re.compile(
        r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE)\b",
        re.IGNORECASE,
    )
    for sql in mod.ALL_SQL_CONSTANTS:
        body = sql.strip()
        assert body.upper().startswith("SELECT"), body[:80]
        assert ";" not in body, body[:80]
        assert not mutating.search(body), body[:80]


def test_query_dicts_and_readonly_connection():
    class FakeCursor:
        description = [
            SimpleNamespace(name="id"),
            SimpleNamespace(name="role"),
        ]

        def __init__(self, conn):
            self.conn = conn
            self.closed = False

        def execute(self, sql, params=()):
            self.conn.executed.append((sql, tuple(params)))

        def fetchall(self):
            return [("x", "devops")]

        def close(self):
            self.closed = True

    class FakeConn:
        def __init__(self):
            self.executed = []
            self.cursors = []

        def cursor(self):
            cursor = FakeCursor(self)
            self.cursors.append(cursor)
            return cursor

    conn = FakeConn()
    rows = mod._query_dicts(conn, "select id, role", ("p",))
    assert rows == [{"id": "x", "role": "devops"}]
    assert conn.executed == [("select id, role", ("p",))]
    assert conn.cursors[0].closed is True

    fake_conn = mock.Mock()
    fake_psycopg2 = SimpleNamespace(connect=mock.Mock(return_value=fake_conn))
    with mock.patch.dict(sys.modules, {"psycopg2": fake_psycopg2}):
        got = mod.open_readonly_connection("postgresql://example/nexus")
    assert got is fake_conn
    fake_psycopg2.connect.assert_called_once_with("postgresql://example/nexus")
    fake_conn.set_session.assert_called_once_with(readonly=True, autocommit=True)


def test_cli_prints_one_json_receipt_and_exit_codes(tmp_path):
    plan = _plan()
    fetch = FakeFetch(_fixture(plan), mod._digest_sql(plan))
    conn = mock.Mock()
    with mock.patch.object(
        mod, "open_readonly_connection", return_value=conn
    ), mock.patch.object(mod, "make_fetch", return_value=fetch):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.main(["--plan", str(ARTIFACT)])
    assert rc == 0
    text = buf.getvalue().strip()
    receipt = json.loads(text)
    assert text.startswith("{") and text.endswith("}")
    assert receipt["passed"] is True
    conn.close.assert_called_once()

    failing_fetch = FakeFetch(
        {**_fixture(plan), "chains": []}, mod._digest_sql(plan)
    )
    conn = mock.Mock()
    with mock.patch.object(
        mod, "open_readonly_connection", return_value=conn
    ), mock.patch.object(mod, "make_fetch", return_value=failing_fetch):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.main(["--plan", str(ARTIFACT)])
    assert rc == 1
    receipt = json.loads(buf.getvalue())
    assert receipt["passed"] is False
    assert receipt["status"] == "FAIL"
    conn.close.assert_called_once()

    bad_plan = tmp_path / "bad-plan.json"
    bad_plan.write_text("{not json", encoding="utf-8")
    with mock.patch.object(mod, "open_readonly_connection") as opener:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.main(["--plan", str(bad_plan)])
    assert rc == 2
    receipt = json.loads(buf.getvalue())
    assert receipt["status"] == "FAIL"
    assert "not valid JSON" in receipt["error"]
    opener.assert_not_called()

    with mock.patch.object(
        mod, "open_readonly_connection", side_effect=RuntimeError("boom")
    ):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mod.main(["--plan", str(ARTIFACT)])
    assert rc == 2
    receipt = json.loads(buf.getvalue())
    assert receipt["status"] == "FAIL"
    assert "database error: boom" in receipt["error"]
