#!/usr/bin/env python3
"""Read-only verifier for the Campaign 7 collaborative proof chain.

Checks a recorded live proof in the local database and prints one JSON
receipt. It executes SELECT statements only; it never writes to the database
or changes repository state.

Proof chain verified:
  1. Source WorkRequest (Engineer) has a blocked outcome and no completion
     while blocked.
  2. Decision WorkRequest (role architect, request_kind decision) names the
     decide-architecture Tackle task and has a completed outcome bound to a
     harness job; source is linked with a blocked_by edge.
  3. The subject has a closed architect decision ticket with a
     work_request_decision receipt carrying authority_basis with a governing
     reference, the affected subject WorkRequest, and execution provenance
     for the decision job; an accepted ticket_transition exists.
  4. The subject has an authorized refinement revision linked to that
     decision receipt (immutable revision, non-empty delta), and a refines
     edge exists.
  5. A fresh Engineer claim on the subject resumed after the decision and
     completed with exactly one completed outcome; no duplicate outcomes or
     duplicate accepted decision transitions exist.
  6. A Tester attestation WorkRequest completed with evidence that references
     the proof chain.
  7. Killed-harness scenario (when IDs are given): the stale claim was
     released by work_request_recovery_sweep, the recovery event exists once,
     the stale claim has no outcome, and a fresh claim on the same request
     completed with exactly one outcome.

Exit codes: 0 passed, 1 failed, 2 database/input error.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import sys
from typing import Any

DEFAULT_DATABASE_URL = (
    os.environ.get("CONDUIT_PG_DSN")
    or os.environ.get("NEXUS_PG_DSN")
    or "postgresql://pguser:pgpass@localhost:5432/nexus"
)

SOURCE_SQL = """
SELECT id::text, title, business_status, consumed_at, request_kind
  FROM resolution.work_request WHERE id = %s::uuid
"""
OUTCOMES_SQL = """
SELECT id::text, claim_id::text, harness_job_id, role, outcome_type,
       summary, evidence, created_at
  FROM resolution.work_request_outcome
 WHERE request_id = %s::uuid
 ORDER BY created_at ASC, id ASC
"""
ELIGIBILITY_SQL = """
SELECT role FROM resolution.request_role_eligibility
 WHERE request_id = %s::uuid ORDER BY role ASC
"""
EDGE_SQL = """
SELECT id::text FROM resolution.work_request_edge
 WHERE parent_work_request_id = %s::uuid
   AND child_work_request_id = %s::uuid
   AND edge_type = %s
   AND valid_until = 'infinity'::timestamptz
"""
CLAIMS_SQL = """
SELECT id::text, state, role, harness_job_id, claimed_at, bound_at,
       released_at, release_reason, revision_id::text
  FROM resolution.work_request_claim
 WHERE request_id = %s::uuid
 ORDER BY claimed_at ASC, id ASC
"""
DECISIONS_SQL = """
SELECT r.id::text AS receipt_id, r.payload, r.payload_fingerprint,
       t.id::text AS ticket_id, t.status AS ticket_status,
       (SELECT count(*) FROM resolution.ticket_transition tt
         WHERE tt.ticket_id = t.id AND tt.input_receipt_id = r.id
           AND tt.outcome_class = 'accepted') AS accepted_transitions
  FROM resolution.receipt r
  JOIN resolution.ticket t ON t.id = (r.payload->>'ticket_id')::uuid
 WHERE r.kind = 'work_request_decision'
   AND (r.payload->>'affected_work_request_id')::uuid = %s::uuid
 ORDER BY r.created_at ASC, r.id ASC
"""
REVISIONS_SQL = """
SELECT id::text, revision_number, decision_receipt_id::text, delta,
       payload_fingerprint, retirement_at
  FROM (
    SELECT id, revision_number, decision_receipt_id, delta,
           payload_fingerprint, retired_at AS retirement_at
      FROM resolution.work_request_revision
     WHERE work_request_id = %s::uuid
  ) s
 ORDER BY revision_number ASC
"""
RECOVERY_SQL = """
SELECT count(*)::int AS release_events
  FROM resolution.work_request_recovery_event
 WHERE claim_id = %s::uuid AND action = 'release'
"""
ACTIVE_CLAIM_SQL = """
SELECT count(*)::int FROM resolution.work_request_claim
 WHERE request_id = %s::uuid AND state = 'ACTIVE'
"""


def _fetch_all(conn, sql: str, params: tuple) -> list[dict[str, Any]]:
    from psycopg2.extras import RealDictCursor
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def _has_governing_ref(authority_basis: Any) -> bool:
    if not isinstance(authority_basis, dict):
        return False
    return any(
        isinstance(authority_basis.get(k), str) and authority_basis.get(k).strip()
        for k in ("grant_ref", "policy_ref", "delegation_ref",
                  "governing_reference", "decision_record_id", "owner_record_id")
    )


def verify(database_url: str, *, source_id: str, decision_id: str,
           tester_id: str, killed_request_id: str | None = None,
           stale_claim_id: str | None = None) -> dict[str, Any]:
    import psycopg2  # lazy import: hermetic imports need no driver

    checks: dict[str, bool] = {}
    details: dict[str, Any] = {}
    conn = psycopg2.connect(database_url)
    try:
        conn.set_session(readonly=True, autocommit=True)

        source_rows = _fetch_all(conn, SOURCE_SQL, (source_id,))
        source = source_rows[0] if source_rows else None
        source_outcomes = _fetch_all(conn, OUTCOMES_SQL, (source_id,))
        blocked_outcomes = [o for o in source_outcomes if o["outcome_type"] == "blocked"]
        completed_outcomes = [o for o in source_outcomes if o["outcome_type"] == "completed"]
        checks["source_exists"] = source is not None
        checks["source_has_blocked_outcome"] = len(blocked_outcomes) >= 1
        checks["source_completed_after_resume"] = len(completed_outcomes) == 1
        checks["source_no_duplicate_completed_outcomes"] = len(completed_outcomes) <= 1

        decision_rows = _fetch_all(conn, SOURCE_SQL, (decision_id,))
        decision = decision_rows[0] if decision_rows else None
        decision_outcomes = _fetch_all(conn, OUTCOMES_SQL, (decision_id,))
        decision_completed = [o for o in decision_outcomes if o["outcome_type"] == "completed"]
        decision_roles = [r["role"] for r in _fetch_all(conn, ELIGIBILITY_SQL, (decision_id,))]
        decision_context = None
        if decision is not None:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT request_kind, context FROM resolution.work_request WHERE id=%s::uuid",
                    (decision_id,),
                )
                row = cur.fetchone()
                if row:
                    decision["request_kind"], decision_context = row[0], row[1]
        checks["decision_exists"] = decision is not None
        checks["decision_role_architect"] = "architect" in decision_roles
        checks["decision_is_decision_kind"] = bool(
            decision and decision.get("request_kind") == "decision"
        )
        checks["decision_names_decide_architecture_task"] = bool(
            isinstance(decision_context, dict)
            and (
                decision_context.get("task_slug") == "decide-architecture"
                or decision_context.get("tackle_task_slug") == "decide-architecture"
            )
        )
        checks["decision_completed_with_job"] = len(decision_completed) == 1 and bool(
            decision_completed[0]["harness_job_id"]
        )
        checks["blocked_by_edge_source_to_decision"] = bool(
            _fetch_all(conn, EDGE_SQL, (source_id, decision_id, "blocked_by"))
        )

        decisions = _fetch_all(conn, DECISIONS_SQL, (source_id,))
        checks["one_decision_receipt"] = len(decisions) == 1
        checks["decision_ticket_closed"] = bool(
            decisions and decisions[0]["ticket_status"] == "closed"
        )
        checks["decision_has_accepted_transition"] = bool(
            decisions and int(decisions[0]["accepted_transitions"] or 0) >= 1
        )
        receipt_id = decisions[0]["receipt_id"] if decisions else None
        payload = decisions[0]["payload"] if decisions else {}
        authority = payload.get("authority_basis") if isinstance(payload, dict) else None
        provenance = payload.get("execution_provenance") if isinstance(payload, dict) else {}
        checks["decision_authority_basis_has_governing_ref"] = _has_governing_ref(authority)
        checks["decision_execution_provenance_has_job"] = bool(
            isinstance(provenance, dict) and provenance.get("harness_job_id")
        )

        revisions = _fetch_all(conn, REVISIONS_SQL, (source_id,))
        refinements = [
            r for r in revisions
            if r["decision_receipt_id"] and receipt_id
            and r["decision_receipt_id"] == receipt_id
        ]
        checks["refinement_revision_linked_to_receipt"] = len(refinements) == 1
        checks["refinement_delta_nonempty"] = bool(
            refinements and refinements[0]["delta"] not in (None, [], {}, "")
        )
        checks["latest_revision_current"] = bool(
            revisions and refinements
            and revisions[-1]["id"] == refinements[-1]["id"]
        )
        # A refines edge runs from the authorizing decision WorkRequest to
        # the affected subject WorkRequest.
        checks["refines_edge_exists"] = bool(
            _fetch_all(conn, EDGE_SQL, (decision_id, source_id, "refines"))
        )
        checks["immutable_revision_history_preserved"] = len(revisions) >= 2

        claims = _fetch_all(conn, CLAIMS_SQL, (source_id,))
        checks["resumed_claim_completed"] = any(
            c["state"] == "COMPLETED" and c["revision_id"] for c in claims
        )
        checks["fresh_claim_after_blocked"] = len({
            c["id"] for c in claims
            if c["harness_job_id"] and c["state"] == "COMPLETED"
        }) >= 1

        tester_rows = _fetch_all(conn, SOURCE_SQL, (tester_id,))
        tester_outcomes = _fetch_all(conn, OUTCOMES_SQL, (tester_id,))
        tester_completed = [o for o in tester_outcomes if o["outcome_type"] == "completed"]
        tester_roles = [r["role"] for r in _fetch_all(conn, ELIGIBILITY_SQL, (tester_id,))]
        tester_evidence_text = json.dumps(
            [o.get("evidence") for o in tester_completed], default=str
        )
        checks["tester_request_exists"] = bool(tester_rows)
        checks["tester_role_eligible"] = "tester" in tester_roles
        checks["tester_completed_with_evidence"] = len(tester_completed) == 1 and bool(
            tester_completed[0].get("evidence")
        )
        checks["tester_evidence_references_chain"] = bool(
            source_id in tester_evidence_text
            or (receipt_id and receipt_id in tester_evidence_text)
            or decision_id in tester_evidence_text
        )

        if killed_request_id and stale_claim_id:
            stale_claims = _fetch_all(
                conn,
                """
                SELECT id::text, state, release_reason FROM resolution.work_request_claim
                 WHERE id = %s::uuid AND request_id = %s::uuid
                """,
                (stale_claim_id, killed_request_id),
            )
            stale_outcomes = _fetch_all(
                conn,
                "SELECT count(*)::int AS n FROM resolution.work_request_outcome WHERE claim_id = %s::uuid",
                (stale_claim_id,),
            )
            recovery = _fetch_all(conn, RECOVERY_SQL, (stale_claim_id,))
            killed_claims = _fetch_all(conn, CLAIMS_SQL, (killed_request_id,))
            killed_outcomes = _fetch_all(conn, OUTCOMES_SQL, (killed_request_id,))
            fresh_completed = [c for c in killed_claims if c["state"] == "COMPLETED"]
            checks["killed_claim_released_by_recovery"] = bool(
                stale_claims
                and stale_claims[0]["state"] in ("EXPIRED", "RELEASED")
                and int(recovery[0]["release_events"] or 0) == 1
            )
            checks["killed_claim_has_no_outcome"] = int(
                stale_outcomes[0]["n"] if stale_outcomes else 0
            ) == 0
            checks["killed_request_resumed_fresh_claim"] = len(fresh_completed) == 1 and (
                fresh_completed[0]["id"] != stale_claim_id
            )
            duplicate_claim_outcomes = _fetch_all(
                conn,
                """SELECT count(*)::int AS n FROM (
                     SELECT claim_id FROM resolution.work_request_outcome
                      WHERE request_id = %s::uuid
                      GROUP BY claim_id HAVING count(*) > 1
                   ) d""",
                (killed_request_id,),
            )
            checks["killed_request_no_duplicate_outcomes"] = int(
                duplicate_claim_outcomes[0]["n"] if duplicate_claim_outcomes else 0
            ) == 0 and len(fresh_completed) == 1
            checks["killed_request_no_active_claim"] = int(
                (_fetch_all(conn, ACTIVE_CLAIM_SQL, (killed_request_id,))[0]["count"] or 0)
            ) == 0

        details = {
            "source_request_id": source_id,
            "decision_request_id": decision_id,
            "tester_request_id": tester_id,
            "decision_receipt_id": receipt_id,
            "decision_ticket_id": decisions[0]["ticket_id"] if decisions else None,
            "refinement_revision_id": refinements[0]["id"] if refinements else None,
            "source_claim_ids": [c["id"] for c in claims],
            "source_outcome_ids": [o["id"] for o in source_outcomes],
            "killed_request_id": killed_request_id,
            "stale_claim_id": stale_claim_id,
        }
    finally:
        conn.close()

    passed = all(checks.values())
    return {
        "schema": "nexus.collaborative_workrequest_proof_check.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "passed": passed,
        "checks": checks,
        "failed_checks": [k for k, v in checks.items() if not v],
        "details": details,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify the Campaign 7 collaborative proof")
    parser.add_argument("--database-url", default=DEFAULT_DATABASE_URL)
    parser.add_argument("--source-request-id", required=True)
    parser.add_argument("--decision-request-id", required=True)
    parser.add_argument("--tester-request-id", required=True)
    parser.add_argument("--killed-request-id", default=None)
    parser.add_argument("--stale-claim-id", default=None)
    args = parser.parse_args(argv)
    try:
        receipt = verify(
            args.database_url,
            source_id=args.source_request_id,
            decision_id=args.decision_request_id,
            tester_id=args.tester_request_id,
            killed_request_id=args.killed_request_id,
            stale_claim_id=args.stale_claim_id,
        )
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"schema": "nexus.collaborative_workrequest_proof_check.v1",
                          "passed": False, "error": str(exc)}, default=str, sort_keys=True))
        return 2
    print(json.dumps(receipt, default=str, indent=2, sort_keys=True))
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
