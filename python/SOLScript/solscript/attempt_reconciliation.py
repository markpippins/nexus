"""Read-only advisory NX-02 attempt reconciliation and failure responsibility proofs.

Partitions ``resolution.work_request_claim`` by ``(request_id, revision_number,
claim_id, harness_job_id)``, joins outcomes, release reasons, typed handoff edges,
and harness job state within an explicit ``ProofFrame``. Distinguishes proven
authorized settlement, outcome-backed adverse termination, reason-only adverse
termination, recovery awaiting an accountable owner (or explicit routing gap),
and missing/conflicting evidence. Strictly advisory: zero DDL, zero mutations,
no retries or WorkRequests issued.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .events import stable_digest
from .evidence_gate import (
    PopulationWitness,
    ProofFrame,
    ProofReceipt,
    SourceRecordRef,
    Verdict,
    build_conjunction_proposition,
    evaluate_evidence_gate,
)
from .interpreter import ResolutionInterpreter

SPEC_NX02 = "NX-02"
STATE_ACTIVE = "ACTIVE"
STATE_COMPLETED = "COMPLETED"
STATE_RELEASED = "RELEASED"
STATE_EXPIRED = "EXPIRED"

STATUS_COMPLETED = "COMPLETED"
STATUS_CANCELLED = "CANCELLED"
OUTCOME_COMPLETED = "completed"
OUTCOME_BLOCKED = "blocked"

TERMINAL_RELEASE_REASONS = frozenset(
    {
        "lease_expired",
        "job_cancelled",
        "job_failed",
        "job_timed_out",
        "outcome_blocked",
        "capacity_denied",
        "launch_failed",
    }
)
REASON_ONLY_ADVERSE_REASONS = frozenset(
    {"lease_expired", "job_cancelled", "job_failed", "job_timed_out"}
)
RETRYABLE_REASONS = frozenset({"lease_expired", "job_failed", "job_timed_out"})
HANDOFF_EDGE_TYPES = frozenset({"supersedes", "caused_followup"})

NX02_PREDICATE: Tuple[Tuple[str, str, Any], ...] = (
    ("terminalWitnesses", "=", 1),
    ("matchingJob", "=", 1),
    ("unexplainedTransitions", "=", 0),
    ("responsibilityAccounted", "=", 1),
)

_DEFAULT_VALID_FROM = "0001-01-01T00:00:00+00:00"
_DEFAULT_RECORDED_AT = "1970-01-01T00:00:00+00:00"
_OPEN_UNTIL = "infinity"


@dataclass(frozen=True)
class AttemptRequestRow:
    id: str
    title: str
    business_status: str
    intent: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT
    recorded_until: Optional[str] = _OPEN_UNTIL


@dataclass(frozen=True)
class AttemptClaimRow:
    id: str
    request_id: str
    role: str
    state: str
    harness_job_id: Optional[str]
    claimed_at: str = _DEFAULT_RECORDED_AT
    released_at: Optional[str] = None
    release_reason: Optional[str] = None
    revision_id: Optional[str] = None
    revision_number: int = 1
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT


@dataclass(frozen=True)
class AttemptOutcomeRow:
    id: str
    request_id: str
    claim_id: str
    harness_job_id: str
    role: str
    outcome_type: str
    suggested_role: Optional[str] = None
    created_at: str = _DEFAULT_RECORDED_AT
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT


@dataclass(frozen=True)
class AttemptEdgeRow:
    id: str
    parent_work_request_id: str
    child_work_request_id: str
    edge_type: str
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT


@dataclass(frozen=True)
class HarnessJobRow:
    id: str
    role: str
    state: str
    recorded_at: str = _DEFAULT_RECORDED_AT


@dataclass(frozen=True)
class AttemptSnapshot:
    requests: Tuple[AttemptRequestRow, ...] = ()
    claims: Tuple[AttemptClaimRow, ...] = ()
    outcomes: Tuple[AttemptOutcomeRow, ...] = ()
    edges: Tuple[AttemptEdgeRow, ...] = ()
    jobs: Tuple[HarnessJobRow, ...] = ()
    eligible_roles: Tuple[Tuple[str, str], ...] = ()  # (request_id, role)
    reader_error: Optional[str] = None


@dataclass(frozen=True)
class AttemptAudit:
    partition_key: str
    claim_id: str
    request_id: str
    revision_number: int
    harness_job_id: Optional[str]
    bucket: str
    accountable_owner: Optional[str]
    routing_gap: Optional[str]
    retry_eligible: bool
    next_permissible_decision: str
    obligation_discharged: bool
    replacement_request_id: Optional[str]
    path_a_verdict: Verdict
    path_b_verdict: Verdict
    witness_key: str
    key_difference: Optional[str] = None
    receipt: Optional[ProofReceipt] = None


@dataclass(frozen=True)
class NX02SuiteReport:
    verdict: Verdict
    audits: Tuple[AttemptAudit, ...]
    population: PopulationWitness
    receipt: ProofReceipt
    key_differences: Tuple[str, ...] = ()
    settled_authorized: Tuple[str, ...] = ()
    adverse_outcome_backed: Tuple[str, ...] = ()
    adverse_reason_only: Tuple[str, ...] = ()
    recovery_awaiting_owner: Tuple[str, ...] = ()
    missing_or_conflicting: Tuple[str, ...] = ()
    reason_only_breakdown: Tuple[Tuple[str, int], ...] = ()


@dataclass(frozen=True)
class NX02ReplayVerification:
    matches: bool
    first: NX02SuiteReport
    second: NX02SuiteReport
    reason: str = ""


@dataclass(frozen=True)
class NX02PerturbationReport:
    target_claim_id: str
    dependent_invalidated: bool
    independent_unchanged: bool
    original: NX02SuiteReport
    perturbed: NX02SuiteReport


def _iso(value: Any) -> str:
    if value is None:
        return _OPEN_UNTIL
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _in_frame(frame: ProofFrame, row: Any) -> bool:
    rec_until = getattr(row, "recorded_until", _OPEN_UNTIL)
    return frame.is_valid_in_frame(row.valid_from, row.valid_until, row.recorded_at, rec_until)


def _snapshot_to_dict(snapshot: AttemptSnapshot) -> Dict[str, Any]:
    return {
        "requests": [asdict(r) for r in snapshot.requests],
        "claims": [asdict(c) for c in snapshot.claims],
        "outcomes": [asdict(o) for o in snapshot.outcomes],
        "edges": [asdict(e) for e in snapshot.edges],
        "jobs": [asdict(j) for j in snapshot.jobs],
        "eligible_roles": [list(pair) for pair in snapshot.eligible_roles],
        "reader_error": snapshot.reader_error,
    }


def _snapshot_from_dict(data: Dict[str, Any]) -> AttemptSnapshot:
    return AttemptSnapshot(
        requests=tuple(AttemptRequestRow(**r) for r in data.get("requests", ())),
        claims=tuple(AttemptClaimRow(**c) for c in data.get("claims", ())),
        outcomes=tuple(AttemptOutcomeRow(**o) for o in data.get("outcomes", ())),
        edges=tuple(AttemptEdgeRow(**e) for e in data.get("edges", ())),
        jobs=tuple(HarnessJobRow(**j) for j in data.get("jobs", ())),
        eligible_roles=tuple((pair[0], pair[1]) for pair in data.get("eligible_roles", ())),
        reader_error=data.get("reader_error"),
    )


def _frame_from_dict(data: Dict[str, Any]) -> ProofFrame:
    normalized = dict(data)
    normalized["source_ids"] = tuple(normalized.get("source_ids", ()))
    normalized["representation_ids"] = tuple(normalized.get("representation_ids", ()))
    return ProofFrame(**normalized)


def _deduplicate_outcomes(outcomes: Sequence[AttemptOutcomeRow]) -> Tuple[AttemptOutcomeRow, ...]:
    """Deduplicate identical deliveries by immutable outcome ID."""
    by_id: Dict[str, AttemptOutcomeRow] = {}
    for outcome in outcomes:
        if outcome.id not in by_id:
            by_id[outcome.id] = outcome
    return tuple(by_id.values())


def _find_typed_replacement(
    request_id: str,
    edges: Sequence[AttemptEdgeRow],
    requests_by_id: Dict[str, AttemptRequestRow],
) -> Optional[str]:
    """Locate a replacement request strictly via typed edge (never title match)."""
    for edge in edges:
        if edge.edge_type == "supersedes" and edge.child_work_request_id == request_id:
            if edge.parent_work_request_id != request_id and edge.parent_work_request_id in requests_by_id:
                return edge.parent_work_request_id
        if edge.edge_type == "supersedes" and edge.parent_work_request_id == request_id:
            if edge.child_work_request_id != request_id and edge.child_work_request_id in requests_by_id:
                return edge.child_work_request_id
        if edge.edge_type == "caused_followup" and edge.parent_work_request_id == request_id:
            if edge.child_work_request_id != request_id and edge.child_work_request_id in requests_by_id:
                return edge.child_work_request_id
    return None


def _has_later_retry_claim(claim: AttemptClaimRow, all_claims: Sequence[AttemptClaimRow]) -> bool:
    return any(
        other.id != claim.id
        and other.request_id == claim.request_id
        and other.claimed_at > claim.claimed_at
        for other in all_claims
    )


def _resolve_owner_and_recovery(
    claim: AttemptClaimRow,
    request: Optional[AttemptRequestRow],
    claim_outcomes: Sequence[AttemptOutcomeRow],
    eligible_for_request: Sequence[str],
    replacement_id: Optional[str],
    has_later_retry: bool,
) -> Tuple[Optional[str], Optional[str], bool, str]:
    """Determine accountable owner or explicit routing gap + advisory next step."""
    if (
        claim.state == STATE_COMPLETED
        and len(claim_outcomes) == 1
        and claim_outcomes[0].outcome_type == OUTCOME_COMPLETED
    ):
        return claim.role or None, None if claim.role else "missing_settled_role", False, "settled_no_action"

    if replacement_id is not None:
        return claim.role, None, False, f"superseded_by_typed_edge:{replacement_id}"
    if has_later_retry:
        return claim.role, None, False, "retried_preserving_original_request"

    suggested = next((o.suggested_role for o in claim_outcomes if o.suggested_role), None)
    if suggested:
        return suggested, None, False, f"handoff_to_suggested_role:{suggested}"

    if claim.release_reason == "job_cancelled" or (request and request.business_status == STATUS_CANCELLED):
        owner = claim.role or (eligible_for_request[0] if eligible_for_request else None)
        gap = None if owner else "no_accountable_owner_for_cancelled_obligation"
        return owner, gap, False, "reaffirm_or_close_with_authorized_waiver"

    if claim.release_reason in RETRYABLE_REASONS or claim.state == STATE_EXPIRED:
        if eligible_for_request:
            owner = claim.role if claim.role in eligible_for_request else eligible_for_request[0]
            return owner, None, True, f"advisory_retry_preserving_request:{claim.request_id}"
        if claim.role:
            return claim.role, None, True, f"advisory_retry_preserving_request:{claim.request_id}"
        return None, "missing_eligible_role_routing_gap", True, "assign_eligible_role_before_retry"

    if claim.state == STATE_ACTIVE:
        return claim.role or None, None if claim.role else "missing_active_claim_owner", False, "await_in_flight_attempt"

    if claim_outcomes and claim_outcomes[0].outcome_type == OUTCOME_BLOCKED:
        return claim.role or "planner", None, False, "planner_remediation_or_typed_handoff"

    return None, "unresolved_responsibility_routing_gap", False, "investigate_missing_transition_evidence"


def _evaluate_attempt_projection(
    claim: AttemptClaimRow,
    request: Optional[AttemptRequestRow],
    claim_outcomes: Sequence[AttemptOutcomeRow],
    job: Optional[HarnessJobRow],
    *,
    accountable_owner: Optional[str],
    routing_gap: Optional[str],
    replacement_id: Optional[str],
    has_later_retry: bool,
    eligible_roles_for_request: Sequence[str] = (),
) -> Tuple[Dict[str, Any], str, bool, Tuple[str, ...]]:
    """Compute NX-02 predicate attributes, bucket classification, and conflicts."""
    conflicts: List[str] = []
    reason_witness = 1 if (claim.release_reason in REASON_ONLY_ADVERSE_REASONS and claim.state in (STATE_RELEASED, STATE_EXPIRED)) else 0
    outcome_count = len(claim_outcomes)

    # Detect timeout/cancel/fail followed by late outcome OR duplicate distinct outcomes for same claim
    if outcome_count > 1:
        conflicts.append(f"multiple_distinct_outcomes:{claim.id}:{outcome_count}")
    if outcome_count > 0 and reason_witness == 1:
        conflicts.append(f"timeout_or_adverse_release_with_late_outcome:{claim.id}:{claim.release_reason}")
    if job is not None and job.state in ("timed_out", "cancelled", "failed") and outcome_count > 0:
        if any(o.outcome_type == OUTCOME_COMPLETED for o in claim_outcomes):
            conflicts.append(f"late_completed_outcome_for_{job.state}_job:{claim.id}:{job.id}")

    # Enforce standalone role alignment between claim, outcome, and eligible roles (Architect 76eeb88c)
    eligible_set = set(eligible_roles_for_request)
    if eligible_set and claim.role and claim.role not in eligible_set:
        conflicts.append(f"ineligible_claim_role:{claim.id}:{claim.role}")
    for outcome in claim_outcomes:
        if claim.role and outcome.role != claim.role:
            conflicts.append(f"outcome_role_mismatch:{claim.id}:{claim.role}!={outcome.role}")
        elif eligible_set and outcome.role not in eligible_set:
            conflicts.append(f"ineligible_outcome_role:{claim.id}:{outcome.role}")

    terminal_witnesses = outcome_count + reason_witness

    matching_job = 1
    if not claim.harness_job_id:
        matching_job = 0
    elif outcome_count > 0:
        if any(o.harness_job_id != claim.harness_job_id or o.request_id != claim.request_id for o in claim_outcomes):
            matching_job = 0
    elif job is not None and job.id != claim.harness_job_id:
        matching_job = 0

    unexplained = 0
    if claim.state in (STATE_RELEASED, STATE_EXPIRED) and terminal_witnesses == 0:
        unexplained += 1
    if claim.state == STATE_COMPLETED and (outcome_count != 1 or claim_outcomes[0].outcome_type != OUTCOME_COMPLETED):
        unexplained += 1
    if request is None:
        unexplained += 1

    # Responsibility is accounted iff settled, or has a single accountable owner/typed handoff/retry with no routing gap
    settled = (
        claim.state == STATE_COMPLETED
        and outcome_count == 1
        and claim_outcomes[0].outcome_type == OUTCOME_COMPLETED
        and matching_job == 1
        and not conflicts
        and (request is not None and request.business_status == STATUS_COMPLETED)
    )
    responsibility_accounted = 1 if (settled or (accountable_owner is not None and routing_gap is None)) else 0

    # Cancellation NEVER discharges an obligation on its own
    obligation_discharged = bool(settled)

    if conflicts or unexplained > 0 or matching_job == 0 or (claim.state == STATE_ACTIVE and terminal_witnesses == 0):
        bucket = "missing_or_conflicting"
    elif settled:
        bucket = "settled_authorized"
    elif outcome_count == 1 and claim_outcomes[0].outcome_type == OUTCOME_BLOCKED:
        bucket = "adverse_outcome_backed"
    elif reason_witness == 1:
        bucket = "adverse_reason_only"
    else:
        bucket = "recovery_awaiting_owner"

    attrs = {
        "terminalWitnesses": terminal_witnesses,
        "matchingJob": matching_job,
        "unexplainedTransitions": unexplained,
        "responsibilityAccounted": responsibility_accounted,
    }
    return attrs, bucket, obligation_discharged, tuple(conflicts)


def _eval_nx02_sql_projection(
    attrs: Dict[str, Any],
    *,
    conflicts: Sequence[str],
    frame: ProofFrame,
) -> Verdict:
    if frame.validate() is not None:
        return Verdict.INAPPLICABLE
    if conflicts:
        return Verdict.CONFLICTING
    has_missing = False
    for lhs, op_symbol, rhs in NX02_PREDICATE:
        val = attrs.get(lhs)
        if val is None:
            has_missing = True
            continue
        if op_symbol == "=" and val != rhs:
            return Verdict.REFUTED
    return Verdict.UNDETERMINED if has_missing else Verdict.SUPPORTED


def _eval_nx02_solscript(
    claim: AttemptClaimRow,
    partition_key: str,
    attrs: Dict[str, Any],
    *,
    conflicts: Sequence[str],
    frame: ProofFrame,
    source_refs: Sequence[SourceRecordRef],
) -> ProofReceipt:
    claim_frame = ProofFrame(
        spec_key=SPEC_NX02,
        spec_revision=frame.spec_revision,
        subject_id=partition_key,
        valid_at=frame.valid_at,
        recorded_cutoff=frame.recorded_cutoff,
        observer=frame.observer,
        authority=frame.authority,
        policy_version=frame.policy_version,
        subject_revision=str(claim.revision_number),
        source_ids=frame.source_ids,
        representation_ids=frame.representation_ids,
    )
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="WorkRequestAttempt",
        subject_id=partition_key,
        attributes=attrs,
        predicate_triples=NX02_PREDICATE,
    )
    return evaluate_evidence_gate(
        interp,
        prop,
        claim_frame,
        population=PopulationWitness(1, (partition_key,), (), (), True),
        source_refs=source_refs,
        authoritative_conflicts=conflicts,
        frozen_inputs={"partition_key": partition_key, "attributes": attrs, "conflicts": list(conflicts)},
    )


def evaluate_nx02_synthetic(attributes: Dict[str, Any], frame: ProofFrame) -> ProofReceipt:
    """Evaluate a synthetic NX-02 attribute dictionary through SOLScript + Evidence Gate."""
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="NX02Synthetic",
        subject_id=frame.subject_id,
        attributes=attributes,
        predicate_triples=NX02_PREDICATE,
    )
    return evaluate_evidence_gate(
        interp,
        prop,
        frame,
        population=PopulationWitness(1, (frame.subject_id,), (), (), True),
        frozen_inputs={"attributes": dict(attributes)},
    )


def evaluate_nx02_attempts(snapshot: AttemptSnapshot, frame: ProofFrame) -> NX02SuiteReport:
    """Reconcile every attempt in ``snapshot`` under ``frame`` (read-only advisory)."""
    frozen = {"frame": asdict(frame), "snapshot": _snapshot_to_dict(snapshot)}

    if snapshot.reader_error:
        pop = PopulationWitness(0, (), (), (), False)
        err = evaluate_evidence_gate(
            ResolutionInterpreter(), None, frame, population=pop, reader_error=snapshot.reader_error, frozen_inputs=frozen
        )
        return NX02SuiteReport(verdict=Verdict.EVALUATION_FAILURE, audits=(), population=pop, receipt=err)

    frame_err = frame.validate()
    if frame_err:
        pop = PopulationWitness(0, (), (), (), False)
        inapp = evaluate_evidence_gate(
            ResolutionInterpreter(), None, frame, population=pop, inapplicable_reason=frame_err, frozen_inputs=frozen
        )
        return NX02SuiteReport(verdict=Verdict.INAPPLICABLE, audits=(), population=pop, receipt=inapp)

    valid_requests = {r.id: r for r in snapshot.requests if _in_frame(frame, r)}
    valid_claims = tuple(c for c in snapshot.claims if _in_frame(frame, c))
    valid_outcomes = _deduplicate_outcomes(tuple(o for o in snapshot.outcomes if _in_frame(frame, o)))
    valid_edges = tuple(e for e in snapshot.edges if _in_frame(frame, e))
    jobs_by_id = {j.id: j for j in snapshot.jobs}

    eligible_by_request: Dict[str, List[str]] = {}
    for req_id, role in snapshot.eligible_roles:
        eligible_by_request.setdefault(req_id, []).append(role)

    seen_claims: set[str] = set()
    included: List[str] = []
    unresolved: List[str] = []
    audits: List[AttemptAudit] = []
    differences: List[str] = []
    all_refs: List[SourceRecordRef] = []

    buckets: Dict[str, List[str]] = {
        "settled_authorized": [],
        "adverse_outcome_backed": [],
        "adverse_reason_only": [],
        "recovery_awaiting_owner": [],
        "missing_or_conflicting": [],
    }
    reason_only_counts: Dict[str, int] = {}

    for claim in valid_claims:
        if claim.id in seen_claims:
            continue
        seen_claims.add(claim.id)

        partition_key = f"{claim.request_id}|rev:{claim.revision_number}|{claim.id}|{claim.harness_job_id or 'none'}"
        included.append(claim.id)

        req = valid_requests.get(claim.request_id)
        claim_outcomes = tuple(o for o in valid_outcomes if o.claim_id == claim.id)
        job = jobs_by_id.get(claim.harness_job_id or "")
        replacement_id = _find_typed_replacement(claim.request_id, valid_edges, valid_requests)
        has_retry = _has_later_retry_claim(claim, valid_claims)

        owner, routing_gap, retry_eligible, next_decision = _resolve_owner_and_recovery(
            claim, req, claim_outcomes, eligible_by_request.get(claim.request_id, ()), replacement_id, has_retry
        )
        attrs, bucket, discharged, conflicts = _evaluate_attempt_projection(
            claim,
            req,
            claim_outcomes,
            job,
            accountable_owner=owner,
            routing_gap=routing_gap,
            replacement_id=replacement_id,
            has_later_retry=has_retry,
            eligible_roles_for_request=eligible_by_request.get(claim.request_id, ()),
        )

        refs = [SourceRecordRef("resolution.work_request_claim", claim.id, claim.claimed_at, stable_digest(asdict(claim)))]
        if req is not None:
            refs.append(SourceRecordRef("resolution.work_request", req.id, req.valid_from, stable_digest(asdict(req))))
        for out in claim_outcomes:
            refs.append(SourceRecordRef("resolution.work_request_outcome", out.id, out.recorded_at, stable_digest(asdict(out))))
        all_refs.extend(refs)

        path_a = _eval_nx02_sql_projection(attrs, conflicts=conflicts, frame=frame)
        path_b_receipt = _eval_nx02_solscript(claim, partition_key, attrs, conflicts=conflicts, frame=frame, source_refs=refs)
        path_b = path_b_receipt.verdict

        diff = f"{claim.id}:{path_a.value}!={path_b.value}" if path_a != path_b else None
        if diff is not None:
            differences.append(diff)

        buckets[bucket].append(claim.id)
        if bucket == "adverse_reason_only":
            reason_key = claim.release_reason or "unknown_reason"
            reason_only_counts[reason_key] = reason_only_counts.get(reason_key, 0) + 1
            if replacement_id is None and not has_retry:
                buckets["recovery_awaiting_owner"].append(claim.id)
        elif bucket == "adverse_outcome_backed" and replacement_id is None and not has_retry:
            buckets["recovery_awaiting_owner"].append(claim.id)

        if req is None or routing_gap is not None:
            unresolved.append(f"{claim.id}:{routing_gap or 'missing_request'}")

        witness_key = f"{partition_key}|{','.join(o.id for o in claim_outcomes)}|{claim.release_reason or ''}"
        audits.append(
            AttemptAudit(
                partition_key=partition_key,
                claim_id=claim.id,
                request_id=claim.request_id,
                revision_number=claim.revision_number,
                harness_job_id=claim.harness_job_id,
                bucket=bucket,
                accountable_owner=owner,
                routing_gap=routing_gap,
                retry_eligible=retry_eligible,
                next_permissible_decision=next_decision,
                obligation_discharged=discharged,
                replacement_request_id=replacement_id,
                path_a_verdict=path_a,
                path_b_verdict=path_b,
                witness_key=witness_key,
                key_difference=diff,
                receipt=path_b_receipt,
            )
        )

    population = PopulationWitness(
        total_observed=len(valid_claims),
        included_ids=tuple(included),
        excluded_ids=(),
        unresolved_ids=tuple(unresolved),
        scope_complete=len(unresolved) == 0,
    )

    if differences or any(a.path_b_verdict == Verdict.CONFLICTING for a in audits):
        suite_verdict = Verdict.CONFLICTING
        suite_reason = "conflicting_attempt_witnesses_or_parity_drift"
    elif not included:
        suite_verdict = Verdict.UNDETERMINED
        suite_reason = "no_attempts_in_frame"
    elif any(a.path_b_verdict == Verdict.REFUTED for a in audits):
        suite_verdict = Verdict.REFUTED
        suite_reason = "one_or_more_attempts_failed_reconciliation"
    elif unresolved or any(a.path_b_verdict == Verdict.UNDETERMINED for a in audits):
        suite_verdict = Verdict.UNDETERMINED
        suite_reason = "one_or_more_attempts_unresolved"
    else:
        suite_verdict = Verdict.SUPPORTED
        suite_reason = "all_attempts_reconciled_with_accounted_responsibility"

    receipt = ProofReceipt(
        spec_key=SPEC_NX02,
        spec_revision=frame.spec_revision,
        subject_id=frame.subject_id,
        frame=frame,
        source_refs=tuple(all_refs),
        population=population,
        verdict=suite_verdict,
        reason=suite_reason,
        contrary_evidence=tuple(differences) + tuple(buckets["missing_or_conflicting"]),
        frozen_inputs=frozen,
    )
    return NX02SuiteReport(
        verdict=suite_verdict,
        audits=tuple(audits),
        population=population,
        receipt=receipt,
        key_differences=tuple(differences),
        settled_authorized=tuple(buckets["settled_authorized"]),
        adverse_outcome_backed=tuple(buckets["adverse_outcome_backed"]),
        adverse_reason_only=tuple(buckets["adverse_reason_only"]),
        recovery_awaiting_owner=tuple(buckets["recovery_awaiting_owner"]),
        missing_or_conflicting=tuple(buckets["missing_or_conflicting"]),
        reason_only_breakdown=tuple(sorted(reason_only_counts.items())),
    )


def replay_frozen_receipt(receipt: ProofReceipt) -> NX02ReplayVerification:
    """Reconstruct frozen inputs from receipt and execute NX-02 reconciliation twice."""
    frozen = receipt.frozen_inputs or {}
    frame = _frame_from_dict(frozen["frame"])
    snapshot = _snapshot_from_dict(frozen["snapshot"])
    first = evaluate_nx02_attempts(snapshot, frame)
    second = evaluate_nx02_attempts(snapshot, frame)
    matches = (
        first.verdict == second.verdict
        and first.receipt.read_set_digest == second.receipt.read_set_digest
        and first.receipt.read_set_digest == receipt.read_set_digest
        and tuple(a.witness_key for a in first.audits) == tuple(a.witness_key for a in second.audits)
        and not first.key_differences
        and not second.key_differences
    )
    return NX02ReplayVerification(
        matches=matches,
        first=first,
        second=second,
        reason="deterministic_double_replay_matched" if matches else "replay_mismatch",
    )


def perturb_single_witness(
    snapshot: AttemptSnapshot,
    frame: ProofFrame,
    target_claim_id: str,
    mutator: Callable[[AttemptSnapshot], AttemptSnapshot],
) -> NX02PerturbationReport:
    """Mutate one claim's witness and confirm only that claim's receipt changes."""
    original = evaluate_nx02_attempts(snapshot, frame)
    perturbed = evaluate_nx02_attempts(mutator(snapshot), frame)
    before = {a.claim_id: a for a in original.audits}
    after = {a.claim_id: a for a in perturbed.audits}

    t_before, t_after = before.get(target_claim_id), after.get(target_claim_id)
    dependent_changed = (
        t_before is not None
        and t_after is not None
        and (
            t_before.path_b_verdict != t_after.path_b_verdict
            or (t_before.receipt is not None and t_after.receipt is not None
                and t_before.receipt.read_set_digest != t_after.receipt.read_set_digest)
        )
    )
    independent_ok = True
    for claim_id, audit_before in before.items():
        if claim_id == target_claim_id:
            continue
        audit_after = after.get(claim_id)
        if audit_after is None:
            independent_ok = False
            break
        b_dig = audit_before.receipt.read_set_digest if audit_before.receipt else None
        a_dig = audit_after.receipt.read_set_digest if audit_after.receipt else None
        if audit_before.path_b_verdict != audit_after.path_b_verdict or b_dig != a_dig:
            independent_ok = False
            break

    return NX02PerturbationReport(
        target_claim_id=target_claim_id,
        dependent_invalidated=dependent_changed,
        independent_unchanged=independent_ok,
        original=original,
        perturbed=perturbed,
    )


def load_nx02_snapshot_from_dsn(dsn: str, frame: ProofFrame) -> AttemptSnapshot:
    """Load an immutable NX-02 attempt snapshot in a PostgreSQL READ ONLY transaction."""
    try:
        import psycopg2
    except ImportError as exc:
        raise RuntimeError("psycopg2 is required to load NX-02 snapshots from PostgreSQL") from exc

    conn = psycopg2.connect(dsn)
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")

            cur.execute(
                """
                SELECT id::text, title, business_status, intent,
                       valid_from, valid_until, recorded_on_dt, recorded_until_dt
                FROM resolution.work_request
                ORDER BY id
                """
            )
            requests = tuple(
                AttemptRequestRow(
                    id=r[0],
                    title=r[1],
                    business_status=r[2],
                    intent=r[3],
                    valid_from=_iso(r[4]),
                    valid_until=_iso(r[5]),
                    recorded_at=_iso(r[6]),
                    recorded_until=_iso(r[7]),
                )
                for r in cur.fetchall()
            )

            cur.execute(
                """
                SELECT c.id::text, c.request_id::text, c.role, c.state, c.harness_job_id,
                       c.claimed_at, c.released_at, c.release_reason, c.revision_id::text,
                       COALESCE(rev.revision_number, 1) AS revision_number
                FROM resolution.work_request_claim c
                LEFT JOIN resolution.work_request_revision rev ON rev.id = c.revision_id
                ORDER BY c.claimed_at, c.id
                """
            )
            claims = tuple(
                AttemptClaimRow(
                    id=r[0],
                    request_id=r[1],
                    role=r[2],
                    state=r[3],
                    harness_job_id=r[4],
                    claimed_at=_iso(r[5]),
                    released_at=_iso(r[6]) if r[6] is not None else None,
                    release_reason=r[7],
                    revision_id=r[8],
                    revision_number=int(r[9]),
                    valid_from=_iso(r[5]),
                    valid_until=_OPEN_UNTIL,
                    recorded_at=_iso(r[5]),
                )
                for r in cur.fetchall()
            )

            cur.execute(
                """
                SELECT id::text, request_id::text, claim_id::text, harness_job_id,
                       role, outcome_type, suggested_role, created_at
                FROM resolution.work_request_outcome
                ORDER BY created_at, id
                """
            )
            outcomes = tuple(
                AttemptOutcomeRow(
                    id=r[0],
                    request_id=r[1],
                    claim_id=r[2],
                    harness_job_id=r[3],
                    role=r[4],
                    outcome_type=r[5],
                    suggested_role=r[6],
                    created_at=_iso(r[7]),
                    valid_from=_iso(r[7]),
                    valid_until=_OPEN_UNTIL,
                    recorded_at=_iso(r[7]),
                )
                for r in cur.fetchall()
            )

            cur.execute(
                """
                SELECT id::text, parent_work_request_id::text, child_work_request_id::text,
                       edge_type, valid_from, valid_until, created_at
                FROM resolution.work_request_edge
                ORDER BY id
                """
            )
            edges = tuple(
                AttemptEdgeRow(
                    id=r[0],
                    parent_work_request_id=r[1],
                    child_work_request_id=r[2],
                    edge_type=r[3],
                    valid_from=_iso(r[4]),
                    valid_until=_iso(r[5]),
                    recorded_at=_iso(r[6]),
                )
                for r in cur.fetchall()
            )

            cur.execute(
                """
                SELECT request_id::text, role
                FROM resolution.request_role_eligibility
                ORDER BY request_id, role
                """
            )
            eligible = tuple((r[0], r[1]) for r in cur.fetchall())
            conn.rollback()
    finally:
        conn.close()

    return AttemptSnapshot(
        requests=requests,
        claims=claims,
        outcomes=outcomes,
        edges=edges,
        eligible_roles=eligible,
    )


def _format_cli_output(report: NX02SuiteReport, replay: Optional[NX02ReplayVerification]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "verdict": report.verdict.value,
        "authority": report.receipt.frame.authority,
        "total_claims": report.population.total_observed,
        "settled_authorized": len(report.settled_authorized),
        "adverse_outcome_backed": len(report.adverse_outcome_backed),
        "adverse_reason_only": len(report.adverse_reason_only),
        "reason_only_breakdown": dict(report.reason_only_breakdown),
        "recovery_awaiting_owner": len(report.recovery_awaiting_owner),
        "missing_or_conflicting": len(report.missing_or_conflicting),
        "key_differences": list(report.key_differences),
        "read_set_digest": report.receipt.read_set_digest,
    }
    if replay is not None:
        payload["replay_matches"] = replay.matches
        payload["replay_reason"] = replay.reason
    return payload


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only NX-02 attempt reconciliation verifier")
    parser.add_argument("--dsn", help="PostgreSQL DSN (read-only transaction)")
    parser.add_argument("--snapshot-json", help="Path to frozen snapshot JSON")
    parser.add_argument("--valid-at", default="2026-12-31T08:00:00+00:00")
    parser.add_argument("--recorded-cutoff", default="2026-12-31T23:59:59+00:00")
    parser.add_argument("--observer", default="attempt_reconciliation_cli")
    parser.add_argument("--replay-check", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    frame = ProofFrame(
        spec_key=SPEC_NX02,
        spec_revision="1",
        subject_id="resolution.work_request_claim",
        valid_at=args.valid_at,
        recorded_cutoff=args.recorded_cutoff,
        observer=args.observer,
    )
    if args.snapshot_json:
        with open(args.snapshot_json, encoding="utf-8") as handle:
            snapshot = _snapshot_from_dict(json.load(handle))
    elif args.dsn:
        snapshot = load_nx02_snapshot_from_dsn(args.dsn, frame)
    else:
        parser.error("one of --dsn or --snapshot-json is required")

    report = evaluate_nx02_attempts(snapshot, frame)
    replay = replay_frozen_receipt(report.receipt) if args.replay_check else None
    summary = _format_cli_output(report, replay)
    if args.as_json:
        print(json.dumps(summary, sort_keys=True))
    else:
        print(f"NX-02={summary['verdict']} claims={summary['total_claims']} diffs={len(report.key_differences)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
