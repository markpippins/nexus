#!/usr/bin/env python3
# topology-inventory: ignore-file - planner build-plan emitter; protected table
# names are plan metadata only, never SQL reads or writes.
"""Planner-side structured build-plan compiler.

Turns a steering record into an inspectable, deterministic build plan. The
output covers the four WorkRequest proof stages in order:

1. one scheduled CLI lane picks up a role-targeted parity check;
2. the claim binds to one harness job;
3. the completing agent records one durable typed outcome;
4. the outcome creates exactly one linked follow-up for another role.

The emitter reads only steering input (a file, text, or one read-only
agent_records row) and validates its integration points against the repository
tree. It never reads or writes nebula.implementation_plans, vision.tickets, or
execution.requests, and it does not change the existing planner grooming run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

SCHEMA = "nexus.planner.build_plan.v1"
PLANNER_CODE = "python/tackle/planner_build_plan.py"
PLAN_ARTIFACT_PATH = "docs/workrequest-first-proof-build-plan.json"

DEFAULT_DSN = (
    "postgresql://pguser:pgpass@localhost:5432/nexus"
)
STEERING_SELECT_SQL = """
    SELECT id::text, role, title, content
      FROM nebula.agent_records
     WHERE id = %s::uuid
"""

PROTECTED_PIPELINE_PATHS = (
    "typescript/conduit-mcp",
    "python/conduit/execution_worker.py",
    "python/conduit/db_adapter.py",
    "python/cascade/admission_subscriber.py",
)
PROTECTED_PIPELINE_TABLES = (
    "nebula.implementation_plans",
    "vision.tickets",
    "execution.requests",
)
PROTECTED_SCHEDULER_SYMBOLS = (
    "python/tackle/agent_scheduler_runner.py:_is_interactive_hosted",
    "python/tackle/agent_scheduler_runner.py:_has_eligible_work",
)
PIPELINE_BASELINE_DIGESTS = (
    {
        "label": "plans",
        "table": "nebula.implementation_plans",
        "rows": 58,
        "md5": "f03b446f9cd23242fa3e4913c41a23d3",
    },
    {
        "label": "tickets",
        "table": "vision.tickets",
        "rows": 868,
        "md5": "0465a83567dfed73936aa8148d2382d1",
    },
    {
        "label": "requests",
        "table": "execution.requests",
        "rows": 449,
        "md5": "bbf34589325fc5fc2d882e151fa0bbf8",
    },
)
BASELINE_DIGEST_SQL = (
    "select 'plans' t, count(*), md5(coalesce(string_agg(x::text,'|' "
    "order by x::text),'')) from nebula.implementation_plans x union all "
    "select 'tickets' t, count(*), md5(coalesce(string_agg(x::text,'|' "
    "order by x::text),'')) from vision.tickets x union all select "
    "'requests' t, count(*), md5(coalesce(string_agg(x::text,'|' "
    "order by x::text),'')) from execution.requests x;"
)

REQUIRED_STEERING_CLAUSES = {
    "scheduled_cli_lane": (r"\bscheduled\b", r"\bcli\s+lane\b|\blane\b"),
    "role_targeted_parity_check": (
        r"\brole[- ]targeted\b",
        r"\bparity[- ]check\b|\bparity check\b",
    ),
    "harness_job_binding": (
        r"\bharness\s+job\b",
        r"\bbind(?:s|ing)?\b|\bbound\b",
    ),
    "durable_outcome": (r"\bdurable\s+outcome\b",),
    "one_linked_followup": (
        r"\b(?:one|exactly one|single)\s+linked\s+follow-up\b|"
        r"\blinked\s+follow-up\b",
    ),
    "existing_pipeline_untouched": (
        r"\bexisting\s+ruling\b|\bplan and ticket pipeline\b",
    ),
}

ROMAN_ROLES = (
    "devops",
    "builder",
    "architect",
    "reviewer",
    "tester",
    "operator",
    "dba",
    "analyst",
    "engineer",
)
ROLE_PATTERN = "|".join(ROMAN_ROLES)

STAGE_IDS = (
    "scheduled_lane_pickup",
    "harness_job_binding",
    "durable_outcome",
    "linked_followup",
)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_steering(steering: str | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(steering, Mapping):
        content = _text(steering.get("content") or steering.get("text"))
        record_id = _text(steering.get("record_id") or steering.get("id"))
        role = _text(steering.get("role"))
        title = _text(steering.get("title"))
    else:
        content = _text(steering)
        record_id = role = title = ""
    if not content:
        raise ValueError("steering input has no text content")
    return {
        "record_id": record_id,
        "role": role,
        "title": title,
        "content": content,
    }


def _missing_clauses(content: str) -> list[str]:
    missing: list[str] = []
    for name, patterns in REQUIRED_STEERING_CLAUSES.items():
        if not all(re.search(pattern, content, re.IGNORECASE) for pattern in patterns):
            missing.append(name)
    return missing


def _request_roles(content: str) -> list[str]:
    found: list[str] = []
    request_re = re.compile(
        rf"\b({ROLE_PATTERN})\s+(?:(?:decision|parity|check|attestation)\s+)?request\b",
        re.IGNORECASE,
    )
    for match in request_re.finditer(content):
        role = match.group(1).lower()
        if role not in found:
            found.append(role)
    explicit_re = re.compile(
        rf"\b(?:for|by|to)\s+(?:the\s+)?(?:role\s+)?({ROLE_PATTERN})\b",
        re.IGNORECASE,
    )
    for match in explicit_re.finditer(content):
        role = match.group(1).lower()
        if role not in found:
            found.append(role)
    return found


def _extract_roles(
    content: str,
    target_override: str | None,
    followup_override: str | None,
) -> tuple[str, str]:
    roles = _request_roles(content)
    target = _text(target_override).lower()
    if not target:
        target = roles[0] if roles else ""
    if not target:
        raise ValueError(
            "steering does not name the role targeted by the scheduled lane"
        )
    followup = _text(followup_override).lower()
    if not followup:
        for role in roles:
            if role != target:
                followup = role
                break
    if not followup:
        raise ValueError(
            "steering does not name a different role for the linked follow-up"
        )
    if followup == target:
        raise ValueError(
            "linked follow-up role must differ from the lane's targeted role"
        )
    return target, followup


def _parity_check(target_role: str, content: str) -> dict[str, Any]:
    kind = (
        "REST payload parity check"
        if re.search(r"\brest parity\b", content, re.IGNORECASE)
        else "role-targeted parity check"
    )
    return {
        "kind": "role_targeted_parity_check",
        "name": f"WorkRequest execution-read list/detail {kind}",
        "target_role": target_role,
        "request_kind": "attestation",
        "mode": "read-only",
        "list_url": "http://localhost:3101/api/work-requests?limit=100&offset=0",
        "detail_url": "http://localhost:3101/api/work-requests/<target-work-request-id>",
        "compared_fields": ["id", "title", "description", "business_status"],
        "normalization": (
            "accept camelCase and snake_case aliases "
            "(businessStatus -> business_status) before comparison"
        ),
        "result_fields": [
            "matched",
            "mismatched",
            "unreadable",
            "compared_fields",
            "list_url",
            "detail_url",
            "list_status",
            "detail_status",
            "target_work_request_id",
        ],
        "test_file": "python/tackle/tests/test_execution_read_payload_parity.py",
    }


def _point(path: str, symbols: Sequence[str], use: str) -> dict[str, Any]:
    return {"path": path, "symbols": list(symbols), "use": use}


def _stage_one(target: str, parity: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "scheduled_lane_pickup",
        "ordinal": 1,
        "name": "One scheduled CLI lane picks up the role-targeted parity check",
        "actor": f"scheduled WorkRequest CLI lane for role {target}",
        "depends_on": [],
        "consumes": [],
        "inputs": [parity],
        "produces": [
            "one open APPROVED resolution.work_request consumed by the lane",
            "one resolution.request_role_eligibility row for the target role",
            "one ACTIVE resolution.work_request_claim row",
        ],
        "integration_points": [
            _point(
                "python/tackle/workrequest_lane.py",
                [
                    "tick",
                    "recover_claims",
                    "load_enabled_lanes",
                    "claim_next",
                    "dispatch_claim",
                    "build_prompt",
                ],
                "single scheduled lane implementation; tick claims at most one request",
            ),
            _point(
                "python/tackle/agent_scheduler_runner.py",
                ["run_workrequest_lane_tick"],
                "secondary invocation path for the same lane tick",
            ),
            _point(
                "systemd-user/nexus-workrequest-lane.service",
                ["ExecStart"],
                "service unit that runs python3 -m tackle.workrequest_lane tick",
            ),
            _point(
                "systemd-user/nexus-workrequest-lane.timer",
                ["OnCalendar", "OnUnitActiveSec"],
                "once-per-minute schedule for the lane service",
            ),
            _point(
                "bin/workrequest-create.py",
                ["create_work_request"],
                "seed the single role-targeted parity-check request via SQL authority",
            ),
            _point(
                "python/tackle/tests/test_execution_read_payload_parity.py",
                ["compare_list_vs_detail", "assert_parity"],
                "existing read-only parity check logic and field contract",
            ),
            _point(
                "sql/V232__work_request_create_role_targeted.sql",
                ["resolution.work_request_create"],
                "atomic role-targeted request plus eligibility creation",
            ),
        ],
        "repository_paths": [
            "python/tackle/workrequest_lane.py",
            "python/tackle/agent_scheduler_runner.py",
            "systemd-user/nexus-workrequest-lane.service",
            "systemd-user/nexus-workrequest-lane.timer",
            "bin/workrequest-create.py",
            "python/tackle/tests/test_execution_read_payload_parity.py",
            "sql/V232__work_request_create_role_targeted.sql",
        ],
        "database_objects": [
            "tackle.workrequest_lane",
            "resolution.request_kind_registry",
            "resolution.work_request",
            "resolution.request_role_eligibility",
            "resolution.work_request_claim",
        ],
        "commands": [
            (
                "enable one tackle.workrequest_lane row for role "
                f"{target} (enabled=true, timeout_ms=600000, lease_seconds=900, "
                "max_attempts=3)"
            ),
            (
                "python3 bin/workrequest-create.py --role "
                f"{target} --request-kind attestation --title "
                "\"WorkRequest list/detail parity check\" --description "
                "\"Compare list and detail WorkRequest payloads after field "
                "normalization and report matched/mismatched/unreadable counts\" "
                "--acceptance-criteria-json '[\"Compare id, title, description, "
                "business_status\", \"Record both URLs and status codes\", "
                "\"Record matched/mismatched/unreadable counts\"]' --created-by planner"
            ),
            "python3 -m tackle.workrequest_lane tick",
        ],
        "data_shapes": {
            "resolution.work_request": {
                "required": [
                    "business_status = 'APPROVED'",
                    "request_kind = 'attestation'",
                    "consumed_at is null",
                ],
                "count": 1,
            },
            "resolution.request_role_eligibility": {
                "role": target,
                "count": 1,
            },
            "resolution.work_request_edge": {
                "blocked_by_edges": 0,
            },
        },
        "failure_recovery": [
            (
                "recover_claims releases expired leases and claims bound to "
                "terminal harness jobs via resolution.work_request_claim_release "
                "(launch_failed, job_failed, job_timed_out, job_cancelled, "
                "no_outcome, lease_expired)"
            ),
            (
                "dispatch failures release the claim with launch_failed so the "
                "next tick can reclaim the same request"
            ),
            (
                "repeated failure reaches resolution.work_request_dead_letter "
                "and resolution.work_request_requeue through bin/workrequest-dead-letter.py"
            ),
        ],
        "idempotency": [
            (
                "resolution.work_request_claim_next filters by role eligibility "
                "and uses FOR UPDATE OF wr SKIP LOCKED plus the partial unique "
                "index uq_work_request_claim_active_request"
            ),
            (
                "one tick claims at most one request; a second tick or runner "
                "claims zero while the claim is ACTIVE"
            ),
            (
                "a released claim can be reclaimed without creating a duplicate "
                "ACTIVE claim"
            ),
        ],
        "verification": [
            (
                "seed one request and run tick: exactly one ACTIVE claim exists "
                f"for role {target}; a second tick reports claimed=0"
            ),
            (
                "assert exactly one scheduled lane surface is configured and the "
                "claim carries the role-targeted parity check request id"
            ),
            (
                "run python3 -m pytest python/tackle/tests/test_workrequest_lane.py "
                "python/tackle/tests/test_execution_read_payload_parity.py "
                "bin/tests/test_v232_workrequest_create.py -q"
            ),
        ],
    }


def _stage_two(target: str) -> dict[str, Any]:
    return {
        "id": "harness_job_binding",
        "ordinal": 2,
        "name": "Bind the claimed request to exactly one harness job",
        "actor": "harness-srv dispatch with the claim id",
        "depends_on": ["scheduled_lane_pickup"],
        "consumes": [
            "ACTIVE resolution.work_request_claim id and role from stage 1",
        ],
        "produces": [
            "resolution.work_request_claim.harness_job_id bound to one job",
            "one durable nebula.harness_jobs row",
            "child environment HARNESS_JOB_ID and HARNESS_ROLE",
        ],
        "integration_points": [
            _point(
                "typescript/harness-srv/src/workrequest-claims.ts",
                ["bindWorkRequestClaim", "claimErrorCode", "classifyClaimError"],
                "dispatch-side validation that calls the SQL binding authority",
            ),
            _point(
                "typescript/harness-srv/src/app.ts",
                ["POST /run-direct", "work_request_claim_id"],
                "run-direct accepts work_request_claim_id and binds before child spawn",
            ),
            _point(
                "typescript/harness-srv/src/job-registry.ts",
                ["recordJobStart", "recordJobFinish"],
                "durable job registration in nebula.harness_jobs",
            ),
            _point(
                "typescript/harness-srv/src/child-env.ts",
                ["buildChildEnv", "HARNESS_JOB_ID", "HARNESS_ROLE"],
                "exports the bound job and role identity to the child",
            ),
            _point(
                "sql/V228__workrequest_lane_claim_outcome.sql",
                [
                    "resolution.work_request_claim_bind_job",
                    "uq_work_request_claim_job",
                ],
                "SQL authority for one-to-one claim/job/role binding",
            ),
        ],
        "repository_paths": [
            "typescript/harness-srv/src/workrequest-claims.ts",
            "typescript/harness-srv/src/app.ts",
            "typescript/harness-srv/src/job-registry.ts",
            "typescript/harness-srv/src/child-env.ts",
            "sql/V228__workrequest_lane_claim_outcome.sql",
        ],
        "database_objects": [
            "resolution.work_request_claim",
            "resolution.request_role_eligibility",
            "nebula.harness_jobs",
        ],
        "commands": [
            (
                "POST http://localhost:3420/run-direct with "
                f"work_request_claim_id and role={target} (issued by the lane)"
            ),
            "SELECT resolution.work_request_claim_bind_job(claim_id, job_id, role);",
        ],
        "data_shapes": {
            "resolution.work_request_claim": {
                "state": "ACTIVE",
                "harness_job_id": "nullable text bound once before child spawn",
                "bound_at": "timestamptz set by bind_job",
            },
            "nebula.harness_jobs": {
                "count": 1,
                "key": "job_id",
                "role": target,
            },
        },
        "failure_recovery": [
            (
                "bind_job rejects missing, inactive, expired, unbound-mismatched, "
                "or already-bound claims and maps conflicts to HTTP 409 codes"
            ),
            (
                "failed dispatch releases the claim; expired lease or terminal "
                "job is recovered by the lane's recover_claims path"
            ),
            (
                "a stale job cannot settle the request after lease expiry or "
                "rebinding because outcome validation requires the active claim's "
                "bound harness_job_id"
            ),
        ],
        "idempotency": [
            (
                "uq_work_request_claim_active_request enforces one ACTIVE claim "
                "per request"
            ),
            (
                "uq_work_request_claim_job enforces one bound job per claim and "
                "rejects a reused job id"
            ),
            (
                "repeated dispatch of an already-bound claim returns "
                "claim_already_bound (409) without spawning another child"
            ),
        ],
        "verification": [
            (
                "assert the claim's harness_job_id is non-null and matches exactly "
                "one nebula.harness_jobs row for the role"
            ),
            (
                "assert the child environment exposes HARNESS_JOB_ID and "
                "HARNESS_ROLE and rejects mismatched or expired claim dispatch"
            ),
            (
                "run the harness-srv claim tests "
                "typescript/harness-srv/src/__tests__/run-direct-workrequest-claim.test.ts "
                "and run-direct-claim-route.test.ts"
            ),
        ],
    }


def _stage_three(target: str, followup_role: str) -> dict[str, Any]:
    return {
        "id": "durable_outcome",
        "ordinal": 3,
        "name": "Record one durable typed outcome for the bound job",
        "actor": f"completing {target} agent",
        "depends_on": ["harness_job_binding"],
        "consumes": [
            "request id, claim id, HARNESS_JOB_ID, HARNESS_ROLE from stages 1-2",
            "role-targeted parity check result fields",
        ],
        "produces": [
            "one resolution.work_request_outcome row keyed by claim_id",
            "settled COMPLETED claim with released_at",
            "settled COMPLETED source request with consumed_at",
        ],
        "integration_points": [
            _point(
                "bin/workrequest-outcome.py",
                ["normalize_evidence_keys", "main", "_post_json"],
                "completing agent CLI with typed outcome and evidence JSON",
            ),
            _point(
                "typescript/nebula-srv/src/routes.ts",
                ["POST /api/work-requests/:id/outcome"],
                "outcome write route calling the atomic SQL function",
            ),
            _point(
                "typescript/nebula-srv/src/workrequest-lane.ts",
                ["recordWorkRequestOutcome"],
                "server-side request/response mapping for the outcome route",
            ),
            _point(
                "moleculer/nebula/src/routes.ts",
                ["POST /api/work-requests/:id/outcome"],
                "moleculer route parity for the same outcome surface",
            ),
            _point(
                "moleculer/nebula/src/workrequest-lane.ts",
                ["recordWorkRequestOutcome"],
                "moleculer outcome handler parity",
            ),
            _point(
                "sql/V228__workrequest_lane_claim_outcome.sql",
                [
                    "resolution.work_request_outcome",
                    "resolution.work_request_outcome_type",
                    "resolution.work_request_outcome_record",
                    "resolution.work_request_outcome_record_with_followup",
                ],
                "outcome table, registry, and atomic write authority",
            ),
        ],
        "repository_paths": [
            "bin/workrequest-outcome.py",
            "typescript/nebula-srv/src/routes.ts",
            "typescript/nebula-srv/src/workrequest-lane.ts",
            "moleculer/nebula/src/routes.ts",
            "moleculer/nebula/src/workrequest-lane.ts",
            "sql/V228__workrequest_lane_claim_outcome.sql",
        ],
        "database_objects": [
            "resolution.work_request_outcome",
            "resolution.work_request_outcome_type",
            "resolution.work_request_claim",
            "resolution.work_request",
        ],
        "commands": [
            (
                "python3 bin/workrequest-outcome.py --request-id <request-id> "
                "--claim-id <claim-id> --outcome-type completed --summary "
                "\"Parity check completed: <counts>\" --evidence-json "
                "'{\"matched\":N,\"mismatched\":0,\"unreadable\":0,"
                "\"list_url\":\"...\",\"detail_url\":\"...\","
                "\"list_status\":200,\"detail_status\":200}' --suggested-role "
                f"{followup_role}"
            ),
            (
                "POST http://localhost:3101/api/work-requests/<request-id>/outcome "
                "with request_id, claim_id, harness_job_id, role, outcome_type, "
                "summary, evidence, suggested_role"
            ),
        ],
        "data_shapes": {
            "resolution.work_request_outcome": {
                "columns": [
                    "id",
                    "request_id",
                    "claim_id",
                    "harness_job_id",
                    "role",
                    "outcome_type",
                    "summary",
                    "evidence",
                    "suggested_role",
                    "created_at",
                ],
                "unique": ["claim_id"],
                "outcome_types": ["completed", "blocked", "failed"],
            },
            "outcome_evidence": {
                "matched": "integer count",
                "mismatched": "integer count",
                "unreadable": "integer count",
                "compared_fields": ["id", "title", "description", "business_status"],
                "list_url": "string",
                "detail_url": "string",
                "list_status": "integer HTTP status",
                "detail_status": "integer HTTP status",
                "target_work_request_id": "uuid",
            },
        },
        "failure_recovery": [
            (
                "validation maps missing outcome to 404 outcome_not_found, unsettled "
                "source to 409 source_not_settled, duplicate follow-up to 409 "
                "followup_exists, and malformed input to 422"
            ),
            (
                "the outcome plus follow-up transaction rolls back on any error, "
                "so the request remains retryable and no partial outcome persists"
            ),
            (
                "failed or blocked outcomes do not create a completed follow-up; "
                "release/dead-letter/requeue paths recover the claim"
            ),
        ],
        "idempotency": [
            (
                "UNIQUE(claim_id) on resolution.work_request_outcome ensures one "
                "durable outcome per claim"
            ),
            (
                "a duplicate outcome write is rejected and rolls back without "
                "changing the settled request or claim"
            ),
            (
                "the supplied harness_job_id must equal the ACTIVE claim's bound "
                "job id and the claim must be unexpired, so a stale job loses "
                "settlement authority"
            ),
        ],
        "verification": [
            (
                "read the outcome back by outcome_id, request_id, and claim_id and "
                "assert request_id, claim_id, harness_job_id, role, outcome_type, "
                "summary, evidence, and suggested_role match"
            ),
            (
                "assert claim state COMPLETED with released_at and source request "
                "business_status COMPLETED with consumed_at"
            ),
            (
                "run python3 -m pytest bin/tests/test_v229_workrequest_atomic_outcome.py "
                "python/tackle/tests/test_workrequest_lane.py -q"
            ),
        ],
    }


def _stage_four(target: str, followup_role: str) -> dict[str, Any]:
    return {
        "id": "linked_followup",
        "ordinal": 4,
        "name": "Create exactly one linked follow-up from the durable outcome",
        "actor": "resolution.work_request_outcome_record_with_followup / Planner",
        "depends_on": ["durable_outcome"],
        "consumes": [
            "one durable outcome id, summary, evidence, and suggested_role from stage 3",
        ],
        "produces": [
            f"one APPROVED follow-up resolution.work_request for role {followup_role}",
            "one resolution.request_role_eligibility row for the follow-up role",
            "one resolution.work_request_edge row with edge_type='caused_followup'",
        ],
        "integration_points": [
            _point(
                "sql/V229__workrequest_outcome_atomic_followup.sql",
                ["resolution.work_request_outcome_record_with_followup"],
                "atomic outcome plus single follow-up transaction",
            ),
            _point(
                "sql/V230__workrequest_no_self_followup.sql",
                ["work_request_followup_create"],
                "suppresses same-role or omitted-suggestion self loops",
            ),
            _point(
                "sql/V231__workrequest_followup_prompt_context.sql",
                [
                    "source_outcome_id",
                    "source_outcome_summary",
                    "source_outcome_evidence",
                    "live_urls",
                ],
                "copies outcome context into the follow-up request prompt",
            ),
            _point(
                "bin/workrequest-followup.py",
                ["main"],
                "standalone follow-up helper; not required by the atomic outcome path",
            ),
            _point(
                "python/tackle/workrequest_lane.py",
                ["build_prompt"],
                "renders the source outcome evidence and live URLs for the next lane run",
            ),
        ],
        "repository_paths": [
            "sql/V229__workrequest_outcome_atomic_followup.sql",
            "sql/V230__workrequest_no_self_followup.sql",
            "sql/V231__workrequest_followup_prompt_context.sql",
            "bin/workrequest-followup.py",
            "python/tackle/workrequest_lane.py",
        ],
        "database_objects": [
            "resolution.work_request",
            "resolution.request_role_eligibility",
            "resolution.work_request_edge",
            "resolution.work_request_outcome",
        ],
        "commands": [
            (
                "the POST /api/work-requests/<id>/outcome call atomically creates "
                "the follow-up; no separate follow-up command is required"
            ),
            (
                "SELECT parent_work_request_id, child_work_request_id, edge_type, "
                "metadata->>'outcome_id' FROM resolution.work_request_edge WHERE "
                "edge_type='caused_followup' AND metadata->>'outcome_id'='<outcome-id>';"
            ),
        ],
        "data_shapes": {
            "resolution.work_request": {
                "role": followup_role,
                "business_status": "APPROVED",
                "request_kind": "build",
                "count": 1,
            },
            "resolution.request_role_eligibility": {
                "role": followup_role,
                "count": 1,
            },
            "resolution.work_request_edge": {
                "edge_type": "caused_followup",
                "parent_work_request_id": "<source request id>",
                "child_work_request_id": "<follow-up request id>",
                "metadata": {
                    "outcome_id": "<outcome id>",
                    "created_by": target,
                },
                "unique_index": "uq_work_request_edge_caused_outcome",
                "max_per_outcome": 1,
            },
            "followup_context": [
                "source_outcome_id",
                "source_outcome_summary",
                "source_outcome_evidence",
                "live_urls",
            ],
        },
        "failure_recovery": [
            (
                "no exception handler in V229/V230: any follow-up error propagates "
                "and rolls back the whole outcome plus follow-up transaction"
            ),
            (
                "same-role or omitted suggested_role is suppressed by the V230 "
                "loop guard so the lane does not create a self-loop"
            ),
            (
                "a repeat request returns 409 followup_exists and leaves the "
                "single outcome, request, and edge unchanged"
            ),
        ],
        "idempotency": [
            (
                "uq_work_request_edge_caused_outcome is a unique partial index on "
                "metadata->>'outcome_id' WHERE edge_type='caused_followup'"
            ),
            (
                "exactly one linked follow-up is created per outcome; causal edge "
                "is separate from blocked_by and does not block the source request"
            ),
            (
                "blocked or failed outcomes never create a follow-up"
            ),
        ],
        "verification": [
            (
                "assert exactly one caused_followup edge references the outcome id, "
                "the child request is APPROVED for the follow-up role, and its "
                "eligibility row exists"
            ),
            (
                "assert zero blocked_by edges connect source and follow-up and a "
                "repeat outcome/follow-up attempt returns 409 with counts unchanged"
            ),
            (
                "run python3 -m pytest bin/tests/test_v229_workrequest_atomic_outcome.py "
                "bin/tests/test_v228_workrequest_lane_schema.py "
                "python/tackle/tests/test_workrequest_lane.py -q"
            ),
        ],
    }


def compile_build_plan(
    steering: str | Mapping[str, Any],
    *,
    source_record_id: str | None = None,
    source_title: str | None = None,
    source_role: str | None = None,
    target_role: str | None = None,
    followup_role: str | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Compile steering text into a validated structured build plan."""
    normalized = _normalize_steering(steering)
    content = normalized["content"]
    missing = _missing_clauses(content)
    if missing:
        raise ValueError(
            "steering is insufficient for a WorkRequest build plan; missing: "
            + ", ".join(missing)
        )

    record_id = _text(source_record_id) or normalized["record_id"]
    title = _text(source_title) or normalized["title"]
    role = _text(source_role) or normalized["role"]
    target, followup = _extract_roles(content, target_role, followup_role)
    parity = _parity_check(target, content)
    stages = [
        _stage_one(target, parity),
        _stage_two(target),
        _stage_three(target, followup),
        _stage_four(target, followup),
    ]
    proof_label = (
        "First proof build plan"
        if re.search(r"\bfirst proof\b", content, re.IGNORECASE)
        else "Build plan"
    )
    plan: dict[str, Any] = {
        "schema": SCHEMA,
        "artifact_type": "planner_build_plan",
        "artifact_path": PLAN_ARTIFACT_PATH,
        "generated_by": {
            "planner_code": PLANNER_CODE,
            "planner_entrypoint": (
                "python3 python/tackle/planner.py --emit-build-plan "
                "--steering-record <record-id> --build-plan-output <path>"
            ),
        },
        "title": (
            f"{proof_label}: {target} role-targeted parity check -> "
            f"harness-bound durable outcome -> one linked {followup} follow-up"
        ),
        "source_steering": {
            "record_id": record_id,
            "role": role,
            "title": title,
            "content_sha256": _sha256(content),
            "content_chars": len(content),
            "content": content,
        },
        "proof_contract": {
            "scheduled_cli_lanes": 1,
            "lane_inputs": ["role_targeted_parity_check"],
            "parity_check_inputs": 1,
            "harness_job_bindings": 1,
            "durable_outcomes": 1,
            "linked_followups": 1,
            "max_followups_per_outcome": 1,
            "target_role": target,
            "follow_up_role": followup,
        },
        "stages": stages,
        "pipeline_boundary": {
            "existing_pipeline_changed": False,
            "protected_paths": list(PROTECTED_PIPELINE_PATHS),
            "protected_tables": list(PROTECTED_PIPELINE_TABLES),
            "protected_scheduler_symbols": list(PROTECTED_SCHEDULER_SYMBOLS),
            "baseline_digests": [dict(item) for item in PIPELINE_BASELINE_DIGESTS],
            "baseline_digest_sql": BASELINE_DIGEST_SQL,
            "verification": [
                (
                    "git diff --exit-code -- typescript/conduit-mcp "
                    "python/conduit/execution_worker.py python/conduit/db_adapter.py "
                    "python/cascade/admission_subscriber.py "
                    "python/tackle/agent_scheduler_runner.py"
                ),
                (
                    "run the baseline digest SQL before and after the proof; "
                    "digests must equal the baseline_digests entries"
                ),
                (
                    "run python3 -m pytest bin/tests/test_v228_workrequest_lane_schema.py "
                    "bin/tests/test_v229_workrequest_atomic_outcome.py "
                    "python/tackle/tests/test_scheduler_runner.py -q"
                ),
            ],
        },
    }
    validate_build_plan(plan, repo_root=repo_root)
    return plan


def validate_build_plan(
    plan: Mapping[str, Any],
    *,
    repo_root: str | Path | None = None,
) -> None:
    """Fail closed when a compiled plan violates the proof contract."""
    if plan.get("schema") != SCHEMA:
        raise ValueError(f"unsupported build plan schema: {plan.get('schema')!r}")
    stages = plan.get("stages")
    if not isinstance(stages, list) or len(stages) != 4:
        raise ValueError("build plan must contain exactly four proof stages")
    ids = tuple(stage.get("id") for stage in stages)
    if ids != STAGE_IDS:
        raise ValueError(f"build plan stage order mismatch: {ids!r}")
    contract = plan.get("proof_contract") or {}
    expected_counts = {
        "scheduled_cli_lanes": 1,
        "parity_check_inputs": 1,
        "harness_job_bindings": 1,
        "durable_outcomes": 1,
        "linked_followups": 1,
        "max_followups_per_outcome": 1,
    }
    for key, expected in expected_counts.items():
        if contract.get(key) != expected:
            raise ValueError(f"proof contract {key} must equal {expected}")
    lane_inputs = stages[0].get("inputs") or []
    if len(lane_inputs) != 1 or lane_inputs[0].get("kind") != "role_targeted_parity_check":
        raise ValueError("stage 1 must take exactly one role-targeted parity check input")
    for index, stage in enumerate(stages):
        expected_deps = [] if index == 0 else [STAGE_IDS[index - 1]]
        if stage.get("depends_on") != expected_deps:
            raise ValueError(f"stage {stage.get('id')} has wrong dependency chain")
        for key in ("integration_points", "failure_recovery", "idempotency", "verification"):
            if not stage.get(key):
                raise ValueError(f"stage {stage.get('id')} is missing {key}")
    boundary = plan.get("pipeline_boundary") or {}
    if boundary.get("existing_pipeline_changed") is not False:
        raise ValueError("build plan must keep the existing pipeline unchanged")
    for key in ("protected_paths", "protected_tables"):
        if not boundary.get(key):
            raise ValueError(f"pipeline boundary is missing {key}")

    root = Path(repo_root) if repo_root is not None else _repo_root()
    for stage in stages:
        for rel_path in stage.get("repository_paths") or []:
            if not (root / rel_path).exists():
                raise ValueError(
                    f"stage {stage.get('id')} references missing repo path: {rel_path}"
                )


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_steering_file(path: str | Path) -> dict[str, Any]:
    """Load steering JSON (record shape) or plain steering text from a file."""
    raw = Path(path).read_text(encoding="utf-8")
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    return {"content": stripped}


def _connect_readonly(dsn: str | None = None):
    import psycopg2  # lazy: compiler and hermetic tests do not need psycopg2

    conn = psycopg2.connect(dsn or os.environ.get("PLANNER_PG_DSN") or DEFAULT_DSN)
    conn.set_session(readonly=True, autocommit=True)
    return conn


def load_steering_record(record_id: str, dsn: str | None = None) -> dict[str, Any]:
    """Read one steering agent record without writing to the database."""
    key = _text(record_id)
    if not key:
        raise ValueError("steering record id is required")
    conn = _connect_readonly(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(STEERING_SELECT_SQL, (key,))
            row = cur.fetchone()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if not row:
        raise ValueError(f"steering record not found: {key}")
    return {
        "record_id": _text(row[0]),
        "role": _text(row[1]),
        "title": _text(row[2]),
        "content": _text(row[3]),
    }


def _write_output(payload: str, output: str | None) -> None:
    if output:
        out_path = Path(output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8")
    else:
        sys.stdout.write(payload)


def build_plan_main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Emit an inspectable planner build plan from steering input"
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--steering-record", help="Steering agent_records UUID")
    source.add_argument("--steering-file", help="Steering JSON or text file")
    source.add_argument("--steering-text", help="Steering text inline")
    parser.add_argument("--output", "-o", help="Write JSON plan to this path")
    parser.add_argument("--target-role", help="Override target role for the lane")
    parser.add_argument("--follow-up-role", help="Override follow-up role")
    args = parser.parse_args(argv)

    try:
        if args.steering_record:
            steering: Any = load_steering_record(args.steering_record)
        elif args.steering_file:
            steering = load_steering_file(args.steering_file)
        else:
            steering = args.steering_text
        plan = compile_build_plan(
            steering,
            target_role=args.target_role,
            followup_role=args.follow_up_role,
        )
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"planner_build_plan: {exc}", file=sys.stderr)
        return 2

    payload = json.dumps(plan, indent=2, sort_keys=True) + "\n"
    _write_output(payload, args.output)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return build_plan_main(argv)


if __name__ == "__main__":
    sys.exit(main())
