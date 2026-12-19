#!/usr/bin/env python3
"""Read-only check of the live database against the first-proof build plan.

Reads docs/workrequest-first-proof-build-plan.json and checks the live
PostgreSQL database against its proof_contract:

* one enabled scheduled CLI lane for the target role (devops);
* one role-targeted parity check input (attestation request plus parity
  evidence);
* one claim bound to exactly one durable harness job;
* one durable completed outcome for that claim;
* one caused_followup edge to an APPROVED follow-up request for the follow-up
  role (builder), with zero blocked_by edges between source and follow-up;
* at most one follow-up edge per outcome;
* the pipeline-boundary baseline digests still match the plan.

The check prints ONE JSON receipt to stdout with the selected record IDs and
a pass/fail result for every contract item. It opens a read-only database
session and executes SELECT statements only. It never writes to the database
or to the plan file.

Expected values come from the plan artifact, not from constants in this file:
the target role, follow-up role, counts, request kinds, baseline digests, and
baseline digest SQL are all read from the plan.

Exit codes
----------
0  proof contract passed
1  proof contract failed (receipt has passed=false)
2  plan or database error (receipt has status=FAIL and an error field)

Usage
-----
    python3 bin/verify-workrequest-first-proof.py
    python3 bin/verify-workrequest-first-proof.py --request-id <source-request-uuid>
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

REPO = Path(__file__).resolve().parents[1]
DEFAULT_PLAN = REPO / "docs" / "workrequest-first-proof-build-plan.json"
DEFAULT_DATABASE_URL = (
    os.environ.get("CONDUIT_PG_DSN")
    or os.environ.get("NEXUS_PG_DSN")
    or "postgresql://pguser:pgpass@localhost:5432/nexus"
)

PLAN_SCHEMA = "nexus.planner.build_plan.v1"
RECEIPT_SCHEMA = "nexus.workrequest_first_proof_check.v1"

CONTRACT_KEYS = (
    "scheduled_cli_lanes",
    "lane_inputs",
    "parity_check_inputs",
    "harness_job_bindings",
    "durable_outcomes",
    "linked_followups",
    "max_followups_per_outcome",
    "target_role",
    "follow_up_role",
)

_MUTATING_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|COPY|CALL|VACUUM|ANALYZE)\b",
    re.IGNORECASE,
)

LANE_SQL = """
SELECT id, role, enabled, timeout_ms, lease_seconds, max_attempts
  FROM tackle.workrequest_lane
 WHERE role = %s
 ORDER BY id ASC
"""

_CHAIN_SQL_BASE = """
SELECT o.id::text AS outcome_id,
       o.request_id::text AS source_request_id,
       o.claim_id::text AS claim_id,
       o.harness_job_id AS harness_job_id,
       o.role AS outcome_role,
       o.outcome_type AS outcome_type,
       o.summary AS outcome_summary,
       o.evidence AS outcome_evidence,
       o.suggested_role AS suggested_role,
       o.created_at AS outcome_created_at,
       e.id::text AS edge_id,
       e.parent_work_request_id::text AS edge_parent_request_id,
       e.child_work_request_id::text AS edge_child_request_id,
       e.edge_type AS edge_type,
       e.metadata AS edge_metadata,
       e.created_at AS edge_created_at,
       sw.request_kind AS source_request_kind
  FROM resolution.work_request_outcome o
  JOIN resolution.work_request sw
    ON sw.id = o.request_id
   AND sw.request_kind = %s
  JOIN resolution.work_request_edge e
    ON e.edge_type = 'caused_followup'
   AND e.parent_work_request_id = o.request_id
   AND e.metadata->>'outcome_id' = o.id::text
  JOIN resolution.request_role_eligibility fe
    ON fe.request_id = e.child_work_request_id
   AND fe.role = %s
 WHERE o.role = %s
   AND o.outcome_type = 'completed'
   AND o.suggested_role = %s
   AND EXISTS (
       SELECT 1
         FROM resolution.request_role_eligibility se
        WHERE se.request_id = o.request_id
          AND se.role = %s
   )
"""

CHAIN_SQL_LATEST = _CHAIN_SQL_BASE + """
 ORDER BY o.created_at DESC, o.id DESC
 LIMIT 1
"""

CHAIN_SQL_PINNED = _CHAIN_SQL_BASE + """
   AND o.request_id = %s::uuid
 ORDER BY o.created_at DESC, o.id DESC
 LIMIT 1
"""

REQUEST_SQL = """
SELECT id::text AS id, title, description, request_kind, business_status,
       created_by, consumed_at, created_at
  FROM resolution.work_request
 WHERE id = %s::uuid
"""

ELIGIBILITY_SQL = """
SELECT role
  FROM resolution.request_role_eligibility
 WHERE request_id = %s::uuid
 ORDER BY role ASC
"""

CLAIMS_SQL = """
SELECT id::text AS id, request_id::text AS request_id, role, state,
       harness_job_id, claimed_at, bound_at, lease_expires_at,
       released_at, release_reason
  FROM resolution.work_request_claim
 WHERE request_id = %s::uuid
 ORDER BY claimed_at ASC, id ASC
"""

OUTCOMES_SQL = """
SELECT id::text AS id, request_id::text AS request_id,
       claim_id::text AS claim_id, harness_job_id, role, outcome_type,
       summary, evidence, suggested_role, created_at
  FROM resolution.work_request_outcome
 WHERE request_id = %s::uuid
 ORDER BY created_at ASC, id ASC
"""

CAUSED_EDGES_SQL = """
SELECT id::text AS id, parent_work_request_id::text AS parent_work_request_id,
       child_work_request_id::text AS child_work_request_id, edge_type,
       metadata, created_at
  FROM resolution.work_request_edge
 WHERE edge_type = 'caused_followup'
   AND metadata->>'outcome_id' = %s
 ORDER BY created_at ASC, id ASC
"""

BLOCKED_EDGES_SQL = """
SELECT count(*)::int AS count
  FROM resolution.work_request_edge
 WHERE edge_type = 'blocked_by'
   AND ((parent_work_request_id = %s::uuid AND child_work_request_id = %s::uuid)
     OR (parent_work_request_id = %s::uuid AND child_work_request_id = %s::uuid))
"""

JOB_SQL = """
SELECT job_id, role, state, exit_code, started_at, finished_at
  FROM nebula.harness_jobs
 WHERE job_id = %s
"""

ALL_SQL_CONSTANTS = (
    LANE_SQL,
    CHAIN_SQL_LATEST,
    CHAIN_SQL_PINNED,
    REQUEST_SQL,
    ELIGIBILITY_SQL,
    CLAIMS_SQL,
    OUTCOMES_SQL,
    CAUSED_EDGES_SQL,
    BLOCKED_EDGES_SQL,
    JOB_SQL,
)

READ_ONLY_CHECK_IDS = (
    "proof_chain",
    "scheduled_cli_lanes",
    "target_role",
    "lane_inputs",
    "parity_check_inputs",
    "harness_job_bindings",
    "durable_outcomes",
    "linked_followups",
    "max_followups_per_outcome",
    "follow_up_role",
    "pipeline_boundary_baseline_digests",
)


class PlanError(ValueError):
    """The build plan is missing, malformed, or outside this verifier's contract."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _digest_sql(plan: Mapping[str, Any]) -> str:
    boundary = plan.get("pipeline_boundary")
    if not isinstance(boundary, Mapping):
        raise PlanError("plan has no pipeline_boundary object")
    raw = boundary.get("baseline_digest_sql")
    if not isinstance(raw, str) or not raw.strip():
        raise PlanError("pipeline_boundary.baseline_digest_sql must be a SQL SELECT")
    body = raw.strip().rstrip(";").strip()
    if not re.match(r"(?is)^select\b", body):
        raise PlanError("pipeline_boundary.baseline_digest_sql must start with SELECT")
    if ";" in body or _MUTATING_SQL_RE.search(body):
        raise PlanError("pipeline_boundary.baseline_digest_sql must be one read-only SELECT")
    return body


def validate_plan(plan: Any) -> None:
    if not isinstance(plan, dict):
        raise PlanError("plan must be a JSON object")
    if plan.get("schema") != PLAN_SCHEMA:
        raise PlanError(f"unsupported build plan schema: {plan.get('schema')!r}")
    contract = plan.get("proof_contract")
    if not isinstance(contract, dict):
        raise PlanError("plan has no proof_contract object")
    missing = [key for key in CONTRACT_KEYS if key not in contract]
    if missing:
        raise PlanError("proof_contract is missing: " + ", ".join(missing))
    for key in (
        "scheduled_cli_lanes",
        "parity_check_inputs",
        "harness_job_bindings",
        "durable_outcomes",
        "linked_followups",
        "max_followups_per_outcome",
    ):
        if not _is_int(contract[key]) or contract[key] < 1:
            raise PlanError(f"proof_contract.{key} must be a positive integer")
    for key in ("target_role", "follow_up_role"):
        if not isinstance(contract[key], str) or not contract[key].strip():
            raise PlanError(f"proof_contract.{key} must be a non-empty string")
    if contract["lane_inputs"] != ["role_targeted_parity_check"]:
        raise PlanError(
            "this verifier supports proof_contract.lane_inputs == "
            "['role_targeted_parity_check']"
        )
    boundary = plan.get("pipeline_boundary")
    if not isinstance(boundary, dict):
        raise PlanError("plan has no pipeline_boundary object")
    digests = boundary.get("baseline_digests")
    if not isinstance(digests, list) or not digests:
        raise PlanError("pipeline_boundary.baseline_digests must be a non-empty list")
    for entry in digests:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("label"), str)
            or not entry.get("label")
            or not _is_int(entry.get("rows"))
            or not isinstance(entry.get("md5"), str)
        ):
            raise PlanError("each baseline digest must carry label, rows, and md5")
    _digest_sql(plan)


def load_plan(path: str | Path) -> dict[str, Any]:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise PlanError(f"cannot read plan {path}: {exc}") from exc
    try:
        plan = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PlanError(f"plan is not valid JSON: {exc}") from exc
    validate_plan(plan)
    return plan


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _source_request_kind(plan: Mapping[str, Any]) -> str:
    stages = plan.get("stages") or []
    if stages and isinstance(stages[0], Mapping):
        inputs = stages[0].get("inputs") or []
        if inputs and isinstance(inputs[0], Mapping):
            kind = inputs[0].get("request_kind")
            if isinstance(kind, str) and kind.strip():
                return kind.strip()
    return "attestation"


def _followup_request_kind(plan: Mapping[str, Any]) -> str:
    stages = plan.get("stages") or []
    if len(stages) >= 4 and isinstance(stages[3], Mapping):
        shapes = stages[3].get("data_shapes") or {}
        shape = shapes.get("resolution.work_request") if isinstance(shapes, Mapping) else {}
        if isinstance(shape, Mapping):
            kind = shape.get("request_kind")
            if isinstance(kind, str) and kind.strip():
                return kind.strip()
    return "build"


def _parity_evidence_issues(evidence: Any) -> list[str]:
    ev = _as_dict(evidence)
    if not ev:
        return ["outcome evidence is not a JSON object"]
    issues: list[str] = []
    for key in ("matched", "mismatched", "unreadable"):
        if key not in ev:
            issues.append(f"evidence.{key} missing")
        elif not _is_int(ev[key]) or ev[key] < 0:
            issues.append(f"evidence.{key} must be a non-negative integer")
    for key in ("list_status", "detail_status"):
        if key not in ev:
            issues.append(f"evidence.{key} missing")
        elif not _is_int(ev[key]):
            issues.append(f"evidence.{key} must be an integer HTTP status")
    for key in ("list_url", "detail_url"):
        value = ev.get(key)
        if not isinstance(value, str) or not value.strip():
            issues.append(f"evidence.{key} must be a non-empty string")
    if "compared_fields" in ev:
        value = ev["compared_fields"]
        if not isinstance(value, list) or not value:
            issues.append("evidence.compared_fields must be a non-empty list when present")
    if "target_work_request_id" in ev and not isinstance(ev["target_work_request_id"], str):
        issues.append("evidence.target_work_request_id must be a string when present")
    return issues


def _check(
    check_id: str,
    expected: Any,
    actual: Any,
    issues: list[str],
    pass_detail: str = "",
) -> dict[str, Any]:
    passed = not issues
    return {
        "id": check_id,
        "passed": passed,
        "expected": expected,
        "actual": actual,
        "detail": pass_detail if passed else "; ".join(issues),
    }


def _evaluate_lane(
    contract: Mapping[str, Any],
    target_role: str,
    lane_rows: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    enabled_lanes = [row for row in lane_rows if row.get("enabled") is True]
    lane = enabled_lanes[0] if enabled_lanes else None
    expected = contract["scheduled_cli_lanes"]
    issues: list[str] = []
    if len(enabled_lanes) != expected:
        issues.append(
            f"expected {expected} enabled tackle.workrequest_lane row(s) for role "
            f"{target_role}, found {len(enabled_lanes)}"
        )
    if lane is not None and lane.get("role") != target_role:
        issues.append(f"enabled lane role {lane.get('role')!r} != {target_role!r}")
    detail = f"enabled lane {lane.get('id')} for role {target_role}" if lane else ""
    return (
        _check("scheduled_cli_lanes", expected, len(enabled_lanes), issues, detail),
        lane,
    )


def _evaluate_digests(
    plan: Mapping[str, Any],
    fetch: Callable[..., list[dict[str, Any]]],
) -> dict[str, Any]:
    boundary = plan["pipeline_boundary"]
    expected = sorted(
        (
            {
                "label": entry["label"],
                "rows": entry["rows"],
                "md5": entry["md5"],
            }
            for entry in boundary["baseline_digests"]
        ),
        key=lambda entry: entry["label"],
    )
    digest_rows = fetch(_digest_sql(plan), ())
    actual: list[dict[str, Any]] = []
    issues: list[str] = []
    for row in digest_rows:
        label = row.get("t", row.get("label"))
        rows_count = row.get("count", row.get("rows"))
        md5 = row.get("md5")
        if label is None or not _is_int(rows_count) or not isinstance(md5, str):
            issues.append(f"unexpected digest row shape: {row!r}")
            continue
        actual.append({"label": str(label), "rows": rows_count, "md5": md5})
    actual.sort(key=lambda entry: entry["label"])
    expected_map = {entry["label"]: entry for entry in expected}
    actual_map = {entry["label"]: entry for entry in actual}
    if set(expected_map) != set(actual_map):
        issues.append(
            "digest labels differ: expected "
            f"{sorted(expected_map)}, got {sorted(actual_map)}"
        )
    for label in sorted(set(expected_map) & set(actual_map)):
        exp = expected_map[label]
        act = actual_map[label]
        if exp["rows"] != act["rows"] or exp["md5"] != act["md5"]:
            issues.append(
                f"{label}: rows {act['rows']} md5 {act['md5']} != baseline "
                f"rows {exp['rows']} md5 {exp['md5']}"
            )
    return _check(
        "pipeline_boundary_baseline_digests",
        expected,
        actual,
        issues,
        "all baseline digests match the plan",
    )


def run_check(
    plan: Mapping[str, Any],
    fetch: Callable[..., list[dict[str, Any]]],
    *,
    request_id: str | None = None,
    plan_path: str = "",
    checked_at: str | None = None,
) -> dict[str, Any]:
    """Check one proof chain in the live database against the plan contract."""
    validate_plan(plan)
    contract = plan["proof_contract"]
    target_role = contract["target_role"]
    follow_up_role = contract["follow_up_role"]
    source_kind = _source_request_kind(plan)
    followup_kind = _followup_request_kind(plan)
    mode = "pinned_request" if request_id else "latest_matching_chain"

    lane_rows = fetch(LANE_SQL, (target_role,))
    lane_check, lane = _evaluate_lane(contract, target_role, lane_rows)
    digest_check = _evaluate_digests(plan, fetch)

    chain_params: tuple[Any, ...] = (
        source_kind,
        follow_up_role,
        target_role,
        follow_up_role,
        target_role,
    )
    if request_id:
        chain_sql = CHAIN_SQL_PINNED
        chain_params = chain_params + (str(request_id),)
    else:
        chain_sql = CHAIN_SQL_LATEST
    chain_rows = fetch(chain_sql, chain_params)
    chain = chain_rows[0] if chain_rows else None

    if chain is None:
        missing_msg = (
            f"no completed {target_role} outcome with a caused_followup edge to an "
            f"eligible {follow_up_role} request was found"
        )
        if request_id:
            missing_msg += f" for request {request_id}"
        checks = [
            _check(
                "proof_chain",
                {
                    "target_role": target_role,
                    "follow_up_role": follow_up_role,
                    "source_request_kind": source_kind,
                },
                None,
                [missing_msg],
            ),
            lane_check,
            _check("target_role", target_role, None, ["no proof chain found"]),
            _check(
                "lane_inputs",
                list(contract["lane_inputs"]),
                None,
                ["no proof chain found"],
            ),
            _check(
                "parity_check_inputs",
                contract["parity_check_inputs"],
                None,
                ["no proof chain found"],
            ),
            _check(
                "harness_job_bindings",
                contract["harness_job_bindings"],
                None,
                ["no proof chain found"],
            ),
            _check(
                "durable_outcomes",
                contract["durable_outcomes"],
                None,
                ["no proof chain found"],
            ),
            _check(
                "linked_followups",
                contract["linked_followups"],
                None,
                ["no proof chain found"],
            ),
            _check(
                "max_followups_per_outcome",
                contract["max_followups_per_outcome"],
                None,
                ["no proof chain found"],
            ),
            _check("follow_up_role", follow_up_role, None, ["no proof chain found"]),
            digest_check,
        ]
        record_ids = {
            "lane_id": lane.get("id") if lane else None,
            "source_request_id": request_id,
            "claim_id": None,
            "harness_job_id": None,
            "outcome_id": None,
            "followup_request_id": None,
            "followup_edge_id": None,
        }
        return _receipt(
            plan,
            plan_path=plan_path,
            checked_at=checked_at,
            mode=mode,
            source_request_id=request_id,
            record_ids=record_ids,
            checks=checks,
        )

    source_id = str(chain["source_request_id"])
    outcome_id = str(chain["outcome_id"])
    followup_id = str(chain["edge_child_request_id"])
    edge_id = str(chain["edge_id"])
    claim_id = str(chain["claim_id"]) if chain.get("claim_id") else ""
    harness_job_id = str(chain["harness_job_id"]) if chain.get("harness_job_id") else ""

    source_rows = fetch(REQUEST_SQL, (source_id,))
    source = source_rows[0] if source_rows else None
    child_rows = fetch(REQUEST_SQL, (followup_id,))
    child = child_rows[0] if child_rows else None
    source_roles = [str(row["role"]) for row in fetch(ELIGIBILITY_SQL, (source_id,))]
    child_roles = [str(row["role"]) for row in fetch(ELIGIBILITY_SQL, (followup_id,))]
    claims = fetch(CLAIMS_SQL, (source_id,))
    outcomes = fetch(OUTCOMES_SQL, (source_id,))
    caused_edges = fetch(CAUSED_EDGES_SQL, (outcome_id,))
    blocked_rows = fetch(
        BLOCKED_EDGES_SQL, (source_id, followup_id, source_id, followup_id)
    )
    blocked_count = int(blocked_rows[0]["count"]) if blocked_rows else 0
    job_rows = fetch(JOB_SQL, (harness_job_id,)) if harness_job_id else []
    job = job_rows[0] if job_rows else None

    claim = next((row for row in claims if str(row.get("id")) == claim_id), None)
    selected_outcome_row = next(
        (row for row in outcomes if str(row.get("id")) == outcome_id), None
    )
    evidence = (
        selected_outcome_row.get("evidence")
        if selected_outcome_row is not None
        else chain.get("outcome_evidence")
    )

    record_ids = {
        "lane_id": lane.get("id") if lane else None,
        "source_request_id": source_id,
        "claim_id": claim_id or None,
        "harness_job_id": harness_job_id or None,
        "outcome_id": outcome_id,
        "followup_request_id": followup_id,
        "followup_edge_id": edge_id,
    }

    checks: list[dict[str, Any]] = []
    checks.append(
        _check(
            "proof_chain",
            {
                "target_role": target_role,
                "follow_up_role": follow_up_role,
                "source_request_kind": source_kind,
            },
            {
                "source_request_id": source_id,
                "outcome_id": outcome_id,
                "followup_request_id": followup_id,
            },
            [],
            f"{mode}: outcome {outcome_id} caused follow-up {followup_id}",
        )
    )
    checks.append(lane_check)

    role_actual = {
        "source_eligibility": sorted(source_roles),
        "claim_role": claim.get("role") if claim else None,
        "outcome_role": chain.get("outcome_role"),
        "harness_job_role": job.get("role") if job else None,
        "lane_role": lane.get("role") if lane else None,
    }
    role_issues: list[str] = []
    if sorted(source_roles) != [target_role]:
        role_issues.append(
            f"source eligibility roles {sorted(source_roles)!r} != {[target_role]!r}"
        )
    if chain.get("outcome_role") != target_role:
        role_issues.append(
            f"outcome role {chain.get('outcome_role')!r} != {target_role!r}"
        )
    if claim is None:
        role_issues.append("outcome claim not found on source request")
    elif claim.get("role") != target_role:
        role_issues.append(f"claim role {claim.get('role')!r} != {target_role!r}")
    if job is None:
        role_issues.append(f"harness job {harness_job_id or '<missing>'} not found")
    elif job.get("role") != target_role:
        role_issues.append(f"harness job role {job.get('role')!r} != {target_role!r}")
    if lane is None:
        role_issues.append(f"no enabled lane for role {target_role}")
    elif lane.get("role") != target_role:
        role_issues.append(f"lane role {lane.get('role')!r} != {target_role!r}")
    checks.append(
        _check(
            "target_role",
            target_role,
            role_actual,
            role_issues,
            f"all chain roles equal {target_role}",
        )
    )

    parity_issues: list[str] = []
    if source is None:
        parity_issues.append(f"source request {source_id} not found")
    elif source.get("request_kind") != source_kind:
        parity_issues.append(
            f"source request_kind {source.get('request_kind')!r} != {source_kind!r}"
        )
    parity_issues.extend(_parity_evidence_issues(evidence))
    checks.append(
        _check(
            "lane_inputs",
            list(contract["lane_inputs"]),
            ["role_targeted_parity_check"] if not parity_issues else [],
            parity_issues,
            f"source request is a role-targeted parity check ({source_kind})",
        )
    )
    parity_actual = 1 if not parity_issues else 0
    parity_issues_count = list(parity_issues)
    if parity_actual != contract["parity_check_inputs"]:
        parity_issues_count.append(
            f"expected {contract['parity_check_inputs']} parity check input(s), "
            f"found {parity_actual}"
        )
    checks.append(
        _check(
            "parity_check_inputs",
            contract["parity_check_inputs"],
            parity_actual,
            parity_issues_count,
            "one role-targeted parity check input",
        )
    )

    bound_claims = [
        row
        for row in claims
        if harness_job_id
        and str(row.get("harness_job_id") or "") == harness_job_id
        and row.get("bound_at") is not None
    ]
    binding_actual = len(bound_claims)
    binding_issues: list[str] = []
    if binding_actual != contract["harness_job_bindings"]:
        binding_issues.append(
            f"expected {contract['harness_job_bindings']} claim(s) bound to one "
            f"harness job, found {binding_actual}"
        )
    if len(claims) != 1:
        binding_issues.append(
            f"expected 1 claim row for source request, found {len(claims)}"
        )
    if claim is None:
        binding_issues.append("outcome claim not found on source request")
    else:
        if str(claim.get("harness_job_id") or "") != harness_job_id:
            binding_issues.append(
                f"claim harness_job_id {claim.get('harness_job_id')!r} != outcome "
                f"harness_job_id {harness_job_id!r}"
            )
        if claim.get("state") != "COMPLETED":
            binding_issues.append(
                f"claim state {claim.get('state')!r} != 'COMPLETED'"
            )
        if claim.get("bound_at") is None:
            binding_issues.append("claim bound_at is null")
        if claim.get("released_at") is None:
            binding_issues.append("claim released_at is null")
    if not harness_job_id:
        binding_issues.append("outcome harness_job_id is empty")
    elif job is None:
        binding_issues.append(f"harness job {harness_job_id} not found")
    else:
        if job.get("state") != "completed":
            binding_issues.append(
                f"harness job state {job.get('state')!r} != 'completed'"
            )
        if job.get("role") != target_role:
            binding_issues.append(
                f"harness job role {job.get('role')!r} != {target_role!r}"
            )
    checks.append(
        _check(
            "harness_job_bindings",
            contract["harness_job_bindings"],
            binding_actual,
            binding_issues,
            f"claim {claim_id} bound to job {harness_job_id}",
        )
    )

    outcome_actual = len(outcomes)
    outcome_issues: list[str] = []
    if outcome_actual != contract["durable_outcomes"]:
        outcome_issues.append(
            f"expected {contract['durable_outcomes']} outcome row(s) for source "
            f"request, found {outcome_actual}"
        )
    if selected_outcome_row is None:
        outcome_issues.append(
            f"selected outcome {outcome_id} not present in source request outcomes"
        )
    if chain.get("outcome_type") != "completed":
        outcome_issues.append(
            f"outcome_type {chain.get('outcome_type')!r} != 'completed'"
        )
    if chain.get("suggested_role") != follow_up_role:
        outcome_issues.append(
            f"suggested_role {chain.get('suggested_role')!r} != {follow_up_role!r}"
        )
    summary = chain.get("outcome_summary")
    if not isinstance(summary, str) or not summary.strip():
        outcome_issues.append("outcome summary is empty")
    if source is None:
        outcome_issues.append(f"source request {source_id} not found")
    else:
        if source.get("business_status") != "COMPLETED":
            outcome_issues.append(
                f"source business_status {source.get('business_status')!r} != 'COMPLETED'"
            )
        if source.get("consumed_at") is None:
            outcome_issues.append("source consumed_at is null")
    if claim is None:
        outcome_issues.append("outcome claim not found on source request")
    else:
        if claim.get("state") != "COMPLETED":
            outcome_issues.append(
                f"claim state {claim.get('state')!r} != 'COMPLETED'"
            )
        if claim.get("released_at") is None:
            outcome_issues.append("claim released_at is null")
    checks.append(
        _check(
            "durable_outcomes",
            contract["durable_outcomes"],
            outcome_actual,
            outcome_issues,
            f"outcome {outcome_id} recorded for completed source request",
        )
    )

    link_actual = len(caused_edges)
    link_issues: list[str] = []
    if link_actual != contract["linked_followups"]:
        link_issues.append(
            f"expected {contract['linked_followups']} caused_followup edge(s) "
            f"referencing outcome {outcome_id}, found {link_actual}"
        )
    matching_edge = next(
        (row for row in caused_edges if str(row.get("id")) == edge_id), None
    )
    if matching_edge is None:
        link_issues.append(
            f"edge {edge_id} not found in caused_followup edges for outcome"
        )
    else:
        if str(matching_edge.get("parent_work_request_id")) != source_id:
            link_issues.append("follow-up edge parent is not the source request")
        if str(matching_edge.get("child_work_request_id")) != followup_id:
            link_issues.append("follow-up edge child is not the follow-up request")
        edge_meta = _as_dict(matching_edge.get("metadata"))
        if str(edge_meta.get("outcome_id")) != outcome_id:
            link_issues.append("follow-up edge metadata.outcome_id does not match outcome")
    if child is None:
        link_issues.append(f"follow-up request {followup_id} not found")
    else:
        if child.get("request_kind") != followup_kind:
            link_issues.append(
                f"follow-up request_kind {child.get('request_kind')!r} != {followup_kind!r}"
            )
        if child.get("business_status") != "APPROVED":
            link_issues.append(
                f"follow-up business_status {child.get('business_status')!r} != 'APPROVED'"
            )
    if blocked_count != 0:
        link_issues.append(
            f"{blocked_count} blocked_by edge(s) connect source and follow-up"
        )
    checks.append(
        _check(
            "linked_followups",
            contract["linked_followups"],
            link_actual,
            link_issues,
            f"edge {edge_id} links outcome {outcome_id} to follow-up request {followup_id}",
        )
    )

    max_actual = len(caused_edges)
    max_issues: list[str] = []
    if max_actual > contract["max_followups_per_outcome"]:
        max_issues.append(
            f"outcome {outcome_id} has {max_actual} caused_followup edges "
            f"(max {contract['max_followups_per_outcome']})"
        )
    checks.append(
        _check(
            "max_followups_per_outcome",
            contract["max_followups_per_outcome"],
            max_actual,
            max_issues,
            f"outcome {outcome_id} has {max_actual} caused_followup edge(s)",
        )
    )

    followup_role_actual = child_roles[0] if len(child_roles) == 1 else sorted(child_roles)
    followup_role_issues: list[str] = []
    if child is None:
        followup_role_issues.append(f"follow-up request {followup_id} not found")
    if sorted(child_roles) != [follow_up_role]:
        followup_role_issues.append(
            f"follow-up eligibility roles {sorted(child_roles)!r} != {[follow_up_role]!r}"
        )
    checks.append(
        _check(
            "follow_up_role",
            follow_up_role,
            followup_role_actual,
            followup_role_issues,
            f"follow-up eligibility role is {follow_up_role}",
        )
    )

    checks.append(digest_check)
    return _receipt(
        plan,
        plan_path=plan_path,
        checked_at=checked_at,
        mode=mode,
        source_request_id=source_id,
        record_ids=record_ids,
        checks=checks,
    )


def _receipt(
    plan: Mapping[str, Any],
    *,
    plan_path: str,
    checked_at: str | None,
    mode: str,
    source_request_id: str | None,
    record_ids: dict[str, Any],
    checks: list[dict[str, Any]],
) -> dict[str, Any]:
    passed = all(check["passed"] for check in checks)
    source_steering = plan.get("source_steering") or {}
    return {
        "receipt_type": "workrequest_first_proof_check",
        "schema": RECEIPT_SCHEMA,
        "checked_at": checked_at or _now_iso(),
        "status": "PASS" if passed else "FAIL",
        "passed": passed,
        "plan": {
            "path": plan_path,
            "schema": plan.get("schema"),
            "source_steering_record_id": (
                source_steering.get("record_id")
                if isinstance(source_steering, Mapping)
                else None
            ),
            "proof_contract": dict(plan.get("proof_contract") or {}),
        },
        "selection": {
            "mode": mode,
            "source_request_id": source_request_id,
        },
        "record_ids": record_ids,
        "checks": checks,
    }


def _error_receipt(message: str, *, plan_path: str, checked_at: str | None = None) -> dict[str, Any]:
    return {
        "receipt_type": "workrequest_first_proof_check",
        "schema": RECEIPT_SCHEMA,
        "checked_at": checked_at or _now_iso(),
        "status": "FAIL",
        "passed": False,
        "error": message,
        "plan": {"path": plan_path},
        "selection": None,
        "record_ids": {},
        "checks": [],
    }


def _cursor_names(cur: Any) -> list[str]:
    names: list[str] = []
    for desc in cur.description or []:
        if hasattr(desc, "name"):
            names.append(desc.name)
        elif isinstance(desc, (tuple, list)) and desc:
            names.append(str(desc[0]))
        else:
            names.append(str(desc))
    return names


def _query_dicts(conn: Any, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        if not getattr(cur, "description", None):
            return []
        names = _cursor_names(cur)
        return [dict(zip(names, row)) for row in cur.fetchall()]
    finally:
        cur.close()


def make_fetch(conn: Any) -> Callable[..., list[dict[str, Any]]]:
    def fetch(sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
        return _query_dicts(conn, sql, params)

    return fetch


def open_readonly_connection(database_url: str) -> Any:
    """Open a PostgreSQL connection with a read-only session and autocommit."""
    import psycopg2  # local import: hermetic tests do not need the driver

    conn = psycopg2.connect(database_url)
    conn.set_session(readonly=True, autocommit=True)
    return conn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check the live database against the first-proof build plan.",
    )
    parser.add_argument(
        "--plan",
        default=str(DEFAULT_PLAN),
        help="planner build-plan JSON (default: %(default)s)",
    )
    parser.add_argument(
        "--database-url",
        default=DEFAULT_DATABASE_URL,
        help="Postgres DSN; opened read-only with SELECT statements only",
    )
    parser.add_argument(
        "--request-id",
        default=None,
        help="pin the source WorkRequest id instead of selecting the latest matching chain",
    )
    args = parser.parse_args(argv)

    try:
        plan = load_plan(args.plan)
    except PlanError as exc:
        print(json.dumps(_error_receipt(str(exc), plan_path=args.plan), indent=2))
        return 2

    conn = None
    try:
        try:
            conn = open_readonly_connection(args.database_url)
        except Exception as exc:
            print(
                json.dumps(
                    _error_receipt(f"database error: {exc}", plan_path=args.plan),
                    indent=2,
                )
            )
            return 2
        try:
            fetch = make_fetch(conn)
            receipt = run_check(
                plan,
                fetch,
                request_id=args.request_id,
                plan_path=args.plan,
            )
        except PlanError as exc:
            print(json.dumps(_error_receipt(str(exc), plan_path=args.plan), indent=2))
            return 2
        except Exception as exc:
            print(
                json.dumps(
                    _error_receipt(f"database error: {exc}", plan_path=args.plan),
                    indent=2,
                )
            )
            return 2
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    print(json.dumps(receipt, indent=2))
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
