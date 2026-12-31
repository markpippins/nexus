"""Read-only advisory OR-01 follow-up accounting and NX-03 replay verification.

Evaluates direct ``caused_followup`` edges from completed WorkRequests using two
independent paths (relational SQL projection vs SOLScript ``ResolutionInterpreter``
gated by ``solscript.evidence_gate``), checks double-replay determinism, and
supports selective single-witness invalidation. Zero DDL, zero mutations.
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
    parse_iso_timestamp,
)
from .interpreter import ResolutionInterpreter

SPEC_OR01 = "OR-01"
SPEC_NX03 = "NX-03"
CAUSED_FOLLOWUP = "caused_followup"
STATUS_COMPLETED = "COMPLETED"
STATUS_APPROVED = "APPROVED"
STATUS_CANCELLED = "CANCELLED"
OUTCOME_COMPLETED = "completed"
CLAIM_STATE_COMPLETED = "COMPLETED"
CLAIM_STATE_ACTIVE = "ACTIVE"

NON_CAUSAL_EDGE_TYPES = frozenset({"blocked_by", "refines", "verifies", "supersedes"})

OR01_PREDICATE: Tuple[Tuple[str, str, Any], ...] = (
    ("kind", "=", CAUSED_FOLLOWUP),
    ("parent", "=", STATUS_COMPLETED),
    ("child", "=", STATUS_COMPLETED),
    ("outcome", "=", OUTCOME_COMPLETED),
    ("childId", "=", "$requestId"),
    ("claimJob", "=", "$outcomeJob"),
)

NX03_PREDICATE: Tuple[Tuple[str, str, Any], ...] = (
    ("subjectCount", "=", 1),
    ("assertions", ">", 0),
    ("coverage", "=", 1),
    ("keyDifferences", "=", 0),
    ("replayMatches", "=", 1),
)

_DEFAULT_VALID_FROM = "0001-01-01T00:00:00+00:00"
_DEFAULT_RECORDED_AT = "1970-01-01T00:00:00+00:00"
_OPEN_UNTIL = "infinity"


ADVERSE_REVIEW_OUTCOMES = frozenset({"blocked", "rejected", "adverse_review"})
SUPPORTED_OBLIGATION_WITNESSES = frozenset({"work_request_outcome", "signed_adverse_review_only"})


@dataclass(frozen=True)
class WorkRequestRow:
    id: str
    status: str
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT
    recorded_until: Optional[str] = _OPEN_UNTIL
    created_by: Optional[str] = None


@dataclass(frozen=True)
class WorkRequestEdgeRow:
    id: str
    parent_id: Optional[str]
    child_id: Optional[str]
    edge_type: str
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT


@dataclass(frozen=True)
class WorkRequestClaimRow:
    id: str
    request_id: str
    job_id: Optional[str]
    state: str = CLAIM_STATE_ACTIVE
    claimed_at: str = _DEFAULT_RECORDED_AT
    revision_id: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT
    role: Optional[str] = None


@dataclass(frozen=True)
class WorkRequestOutcomeRow:
    id: str
    request_id: str
    job_id: str
    outcome: str
    claim_id: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT


@dataclass(frozen=True)
class AuthorizedObligation:
    """Separate authorized obligation required before assessing duty discharge."""

    obligation_id: str
    obligor: str
    beneficiary: str
    trigger: str
    deadline: str
    admissible_witness: str
    authorized_by: Optional[str] = None
    target_parent_id: Optional[str] = None
    target_child_id: Optional[str] = None
    target_revision: Optional[str] = None

    def is_complete(self) -> bool:
        return all(
            isinstance(getattr(self, field), str) and getattr(self, field).strip()
            for field in ("obligation_id", "obligor", "beneficiary", "trigger", "deadline", "admissible_witness")
        )


@dataclass(frozen=True)
class FollowupSnapshot:
    requests: Tuple[WorkRequestRow, ...] = ()
    edges: Tuple[WorkRequestEdgeRow, ...] = ()
    claims: Tuple[WorkRequestClaimRow, ...] = ()
    outcomes: Tuple[WorkRequestOutcomeRow, ...] = ()
    reader_error: Optional[str] = None
    authorized_obligation_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class FollowupEdgeAudit:
    edge_id: str
    parent_id: Optional[str]
    child_id: Optional[str]
    path_a_verdict: Verdict
    path_b_verdict: Verdict
    category: str
    witness_key: str = ""
    key_difference: Optional[str] = None
    receipt: Optional[ProofReceipt] = None


@dataclass(frozen=True)
class OR01SuiteReport:
    verdict: Verdict
    duty_verdict: Verdict
    audits: Tuple[FollowupEdgeAudit, ...]
    population: PopulationWitness
    or01_receipt: ProofReceipt
    nx03_receipt: ProofReceipt
    key_differences: Tuple[str, ...] = ()
    completed_witnessed: Tuple[str, ...] = ()
    approved_pending: Tuple[str, ...] = ()
    cancelled_without_completion: Tuple[str, ...] = ()
    unwitnessed_wrong_job: Tuple[str, ...] = ()
    unwitnessed_missing_outcome_or_claim: Tuple[str, ...] = ()
    parent_not_completed: Tuple[str, ...] = ()
    conflicting_attempts: Tuple[str, ...] = ()
    excluded_by_edge_type: Tuple[Tuple[str, int], ...] = ()
    duty_reason: str = "no_authorized_obligation"
    duty_receipt: Optional[ProofReceipt] = None


@dataclass(frozen=True)
class ReplayVerification:
    matches: bool
    first: OR01SuiteReport
    second: OR01SuiteReport
    reason: str = ""
    measured_nx03_receipt: Optional[ProofReceipt] = None


@dataclass(frozen=True)
class PerturbationReport:
    target_edge_id: str
    dependent_invalidated: bool
    independent_unchanged: bool
    original: OR01SuiteReport
    perturbed: OR01SuiteReport


def _iso(value: Any) -> str:
    if value is None:
        return _OPEN_UNTIL
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _in_frame(frame: ProofFrame, row: Any) -> bool:
    rec_until = getattr(row, "recorded_until", _OPEN_UNTIL)
    return frame.is_valid_in_frame(row.valid_from, row.valid_until, row.recorded_at, rec_until)


def _snapshot_to_dict(snapshot: FollowupSnapshot) -> Dict[str, Any]:
    return {
        "requests": [asdict(r) for r in snapshot.requests],
        "edges": [asdict(e) for e in snapshot.edges],
        "claims": [asdict(c) for c in snapshot.claims],
        "outcomes": [asdict(o) for o in snapshot.outcomes],
        "reader_error": snapshot.reader_error,
        "authorized_obligation_ids": list(snapshot.authorized_obligation_ids),
    }


def _snapshot_from_dict(data: Dict[str, Any]) -> FollowupSnapshot:
    return FollowupSnapshot(
        requests=tuple(WorkRequestRow(**r) for r in data.get("requests", ())),
        edges=tuple(WorkRequestEdgeRow(**e) for e in data.get("edges", ())),
        claims=tuple(WorkRequestClaimRow(**c) for c in data.get("claims", ())),
        outcomes=tuple(WorkRequestOutcomeRow(**o) for o in data.get("outcomes", ())),
        reader_error=data.get("reader_error"),
        authorized_obligation_ids=tuple(data.get("authorized_obligation_ids", ())),
    )


def _obligation_from_dict(data: Optional[Dict[str, Any]]) -> Optional[AuthorizedObligation]:
    if data is None:
        return None
    return AuthorizedObligation(**data)


def _evaluate_duty_discharge(
    obligation: Optional[AuthorizedObligation],
    *,
    authorized_obligation_ids: Sequence[str],
    scoped_rows: Sequence[
        Tuple[
            FollowupEdgeAudit,
            WorkRequestRow,
            WorkRequestRow,
            Optional[WorkRequestClaimRow],
            Optional[WorkRequestOutcomeRow],
        ]
    ],
) -> Tuple[Verdict, str]:
    """Evaluate duty discharge independently from follow-up causation (fail-closed)."""
    if obligation is None:
        return Verdict.UNDETERMINED, "no_authorized_obligation"
    if not obligation.is_complete():
        return Verdict.UNDETERMINED, "incomplete_obligation_definition"

    deadline_dt = parse_iso_timestamp(obligation.deadline)
    if deadline_dt is None:
        return Verdict.UNDETERMINED, "invalid_deadline_timestamp"

    has_registry = len(authorized_obligation_ids) > 0
    if has_registry and obligation.obligation_id not in authorized_obligation_ids:
        return Verdict.UNDETERMINED, "obligation_not_in_authority_registry"
    if not has_registry and not (obligation.authorized_by and obligation.authorized_by.strip()):
        return Verdict.UNDETERMINED, "obligation_authority_unverified"

    if obligation.admissible_witness not in SUPPORTED_OBLIGATION_WITNESSES:
        return Verdict.UNDETERMINED, "unrecognized_admissible_witness"

    # Scope audited causal edges to optional target parent/child filters
    filtered = [
        row
        for row in scoped_rows
        if (obligation.target_parent_id is None or row[1].id == obligation.target_parent_id)
        and (obligation.target_child_id is None or row[2].id == obligation.target_child_id)
    ]
    if not filtered:
        return Verdict.UNDETERMINED, "no_scoped_causal_edges"

    for audit, parent, _child, claim, outcome in filtered:
        valid_triggers = ("parent_completed", f"parent_completed:{parent.id}")
        if obligation.trigger not in valid_triggers or parent.status != STATUS_COMPLETED:
            return Verdict.UNDETERMINED, "trigger_scope_mismatch"

        if parent.created_by is None or not parent.created_by.strip():
            return Verdict.UNDETERMINED, "beneficiary_unwitnessed"
        if parent.created_by != obligation.beneficiary:
            return Verdict.REFUTED, "beneficiary_mismatch"

        if claim is None or claim.role is None or not claim.role.strip():
            return Verdict.UNDETERMINED, "obligor_unwitnessed"
        if claim.role != obligation.obligor:
            return Verdict.REFUTED, "obligor_mismatch"

        if obligation.target_revision is not None and claim.revision_id != obligation.target_revision:
            return Verdict.UNDETERMINED, "target_revision_mismatch"

        if outcome is None:
            return Verdict.UNDETERMINED, "missing_outcome_witness"
        outcome_dt = parse_iso_timestamp(outcome.recorded_at)
        if outcome_dt is None:
            return Verdict.UNDETERMINED, "outcome_timestamp_missing"
        if outcome_dt > deadline_dt:
            return Verdict.REFUTED, "deadline_missed"

        if obligation.admissible_witness == "work_request_outcome":
            if audit.path_b_verdict == Verdict.CONFLICTING:
                return Verdict.CONFLICTING, "conflicting_delivery_witness"
            if audit.path_b_verdict == Verdict.REFUTED:
                return Verdict.REFUTED, "delivery_not_witnessed"
            if audit.path_b_verdict != Verdict.SUPPORTED:
                return Verdict.UNDETERMINED, "delivery_unwitnessed"
        elif obligation.admissible_witness == "signed_adverse_review_only":
            if not claim.job_id or outcome.job_id != claim.job_id:
                return Verdict.UNDETERMINED, "review_job_mismatch"
            if outcome.outcome not in ADVERSE_REVIEW_OUTCOMES:
                return Verdict.REFUTED, "witness_incompatible_with_obligation"

    if obligation.admissible_witness == "signed_adverse_review_only":
        return Verdict.SUPPORTED, "adverse_review_duty_discharged"
    return Verdict.SUPPORTED, "authorized_obligation_discharged"


def _frame_from_dict(data: Dict[str, Any]) -> ProofFrame:
    normalized = dict(data)
    normalized["source_ids"] = tuple(normalized.get("source_ids", ()))
    normalized["representation_ids"] = tuple(normalized.get("representation_ids", ()))
    return ProofFrame(**normalized)


def _deduplicate_outcomes(outcomes: Sequence[WorkRequestOutcomeRow]) -> Tuple[WorkRequestOutcomeRow, ...]:
    """Deduplicate repeated observations by immutable outcome ID (first-seen order)."""
    by_id: Dict[str, WorkRequestOutcomeRow] = {}
    for outcome in outcomes:
        if outcome.id not in by_id:
            by_id[outcome.id] = outcome
    return tuple(by_id.values())


def _resolve_latest_attempt(
    child_id: str,
    claims: Sequence[WorkRequestClaimRow],
    outcomes: Sequence[WorkRequestOutcomeRow],
) -> Tuple[str, Optional[WorkRequestClaimRow], Optional[WorkRequestOutcomeRow]]:
    """Resolve the single latest claim and its matched outcome for a child request."""
    child_claims = [c for c in claims if c.request_id == child_id]
    if not child_claims:
        return "missing_claim", None, None

    latest_ts = max(c.claimed_at for c in child_claims)
    latest_claims = [c for c in child_claims if c.claimed_at == latest_ts]
    if (
        len(latest_claims) != 1
        or sum(c.state == CLAIM_STATE_ACTIVE for c in child_claims) > 1
        or sum(c.state == CLAIM_STATE_COMPLETED for c in child_claims) > 1
    ):
        return "conflicting_attempts", None, None

    claim = latest_claims[0]
    child_outcomes = [o for o in outcomes if o.request_id == child_id]
    if not child_outcomes:
        return "missing_outcome", claim, None

    # Prefer outcome bound by claim_id if present; otherwise latest for request_id.
    bound_outcomes = [o for o in child_outcomes if o.claim_id == claim.id]
    candidates = bound_outcomes if bound_outcomes else child_outcomes
    if len(candidates) > 1:
        latest_out_ts = max(o.recorded_at for o in candidates)
        tied = [o for o in candidates if o.recorded_at == latest_out_ts]
        if len(tied) != 1:
            return "conflicting_attempts", claim, None
        outcome = tied[0]
    else:
        outcome = candidates[0]

    if not claim.job_id or outcome.job_id != claim.job_id:
        return "wrong_job", claim, outcome
    return "matched", claim, outcome


def _classify_edge(
    parent: WorkRequestRow,
    child: WorkRequestRow,
    attempt_state: str,
    claim: Optional[WorkRequestClaimRow],
    outcome: Optional[WorkRequestOutcomeRow],
) -> str:
    if attempt_state == "conflicting_attempts":
        return "conflicting_attempts"
    if parent.status != STATUS_COMPLETED:
        return "parent_not_completed"
    if attempt_state == "wrong_job":
        return "unwitnessed_wrong_job"
    if (
        attempt_state == "matched"
        and child.status == STATUS_COMPLETED
        and claim is not None
        and claim.state == CLAIM_STATE_COMPLETED
        and outcome is not None
        and outcome.outcome == OUTCOME_COMPLETED
    ):
        return "completed_witnessed"
    if child.status == STATUS_APPROVED and (outcome is None or outcome.outcome != OUTCOME_COMPLETED):
        return "approved_pending"
    if child.status == STATUS_CANCELLED and (outcome is None or outcome.outcome != OUTCOME_COMPLETED):
        return "cancelled_without_completion"
    return "unwitnessed_missing_outcome_or_claim"


def _build_edge_attributes(
    edge: WorkRequestEdgeRow,
    parent: WorkRequestRow,
    child: WorkRequestRow,
    claim: Optional[WorkRequestClaimRow],
    outcome: Optional[WorkRequestOutcomeRow],
) -> Dict[str, Any]:
    return {
        "kind": edge.edge_type,
        "parent": parent.status,
        "child": child.status,
        "outcome": outcome.outcome if outcome is not None else None,
        "childId": child.id,
        "requestId": outcome.request_id if outcome is not None else None,
        "claimJob": claim.job_id if claim is not None else None,
        "outcomeJob": outcome.job_id if outcome is not None else None,
    }


def _eval_or01_sql_projection(
    attributes: Dict[str, Any],
    *,
    attempt_state: str,
    frame: ProofFrame,
) -> Verdict:
    """Independent relational projection matching ``evaluate_evidence_gate`` precedence."""
    if frame.validate() is not None:
        return Verdict.INAPPLICABLE
    if attempt_state == "conflicting_attempts":
        return Verdict.CONFLICTING

    has_undetermined = False
    for lhs_name, op_symbol, rhs_spec in OR01_PREDICATE:
        actual = attributes.get(lhs_name)
        expected = attributes.get(rhs_spec[1:]) if isinstance(rhs_spec, str) and rhs_spec.startswith("$") else rhs_spec
        if actual is None or expected is None:
            has_undetermined = True
            continue
        if op_symbol == "=" and actual != expected:
            return Verdict.REFUTED
    return Verdict.UNDETERMINED if has_undetermined else Verdict.SUPPORTED


def _eval_or01_solscript(
    edge: WorkRequestEdgeRow,
    attributes: Dict[str, Any],
    *,
    attempt_state: str,
    frame: ProofFrame,
    source_refs: Sequence[SourceRecordRef],
) -> ProofReceipt:
    edge_frame = ProofFrame(
        spec_key=SPEC_OR01,
        spec_revision=frame.spec_revision,
        subject_id=edge.id,
        valid_at=frame.valid_at,
        recorded_cutoff=frame.recorded_cutoff,
        observer=frame.observer,
        authority=frame.authority,
        policy_version=frame.policy_version,
        source_ids=frame.source_ids,
        representation_ids=frame.representation_ids,
    )
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="WorkRequestFollowup",
        subject_id=edge.id,
        attributes=attributes,
        predicate_triples=OR01_PREDICATE,
    )
    conflicts = (f"ambiguous_latest_attempt:{edge.child_id}",) if attempt_state == "conflicting_attempts" else ()
    return evaluate_evidence_gate(
        interp,
        prop,
        edge_frame,
        population=PopulationWitness(1, (edge.id,), (), (), True),
        source_refs=source_refs,
        authoritative_conflicts=conflicts,
        frozen_inputs={"edge_id": edge.id, "attributes": attributes, "attempt_state": attempt_state},
    )


def evaluate_or01_synthetic(attributes: Dict[str, Any], frame: ProofFrame) -> ProofReceipt:
    """Evaluate a synthetic OR-01 attribute dictionary through SOLScript + Evidence Gate."""
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="OR01Synthetic",
        subject_id=frame.subject_id,
        attributes=attributes,
        predicate_triples=OR01_PREDICATE,
    )
    return evaluate_evidence_gate(
        interp,
        prop,
        frame,
        population=PopulationWitness(1, (frame.subject_id,), (), (), True),
        frozen_inputs={"attributes": dict(attributes)},
    )


def evaluate_nx03_synthetic(attributes: Dict[str, Any], frame: ProofFrame) -> ProofReceipt:
    """Evaluate a synthetic NX-03 attribute dictionary through SOLScript + Evidence Gate."""
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="NX03Synthetic",
        subject_id=frame.subject_id,
        attributes=attributes,
        predicate_triples=NX03_PREDICATE,
    )
    return evaluate_evidence_gate(
        interp,
        prop,
        frame,
        population=PopulationWitness(1, (frame.subject_id,), (), (), True),
        frozen_inputs={"attributes": dict(attributes)},
    )


def _source_refs_for_edge(
    edge: WorkRequestEdgeRow,
    parent: WorkRequestRow,
    child: WorkRequestRow,
    claim: Optional[WorkRequestClaimRow],
    outcome: Optional[WorkRequestOutcomeRow],
) -> Tuple[SourceRecordRef, ...]:
    refs = [
        SourceRecordRef("resolution.work_request_edge", edge.id, edge.valid_from, stable_digest(asdict(edge))),
        SourceRecordRef("resolution.work_request", parent.id, parent.valid_from, stable_digest(asdict(parent))),
        SourceRecordRef("resolution.work_request", child.id, child.valid_from, stable_digest(asdict(child))),
    ]
    if claim is not None:
        refs.append(
            SourceRecordRef("resolution.work_request_claim", claim.id, claim.claimed_at, stable_digest(asdict(claim)))
        )
    if outcome is not None:
        refs.append(
            SourceRecordRef(
                "resolution.work_request_outcome", outcome.id, outcome.recorded_at, stable_digest(asdict(outcome))
            )
        )
    return tuple(refs)


def _build_nx03_receipt(
    frame: ProofFrame,
    population: PopulationWitness,
    key_differences: Sequence[str],
    replay_matches: Optional[int],
    frozen_inputs: Dict[str, Any],
    *,
    source_or01_receipt: Optional[ProofReceipt] = None,
) -> ProofReceipt:
    nx_frame = ProofFrame(
        spec_key=SPEC_NX03,
        spec_revision=frame.spec_revision,
        subject_id=f"nx03:{frame.subject_id}",
        valid_at=frame.valid_at,
        recorded_cutoff=frame.recorded_cutoff,
        observer=frame.observer,
        authority=frame.authority,
        policy_version=frame.policy_version,
        source_ids=frame.source_ids,
        representation_ids=frame.representation_ids,
    )
    nx_frozen = dict(frozen_inputs)
    nx_frozen["replay_matches"] = replay_matches
    if source_or01_receipt is not None:
        nx_frozen["source_or01_digest"] = source_or01_receipt.read_set_digest
        nx_frozen["source_or01_verdict"] = source_or01_receipt.verdict.value
    nx_attrs = {
        "subjectCount": 1 if population.included_count > 0 or population.total_observed > 0 else 0,
        "assertions": 1,
        "coverage": 1 if population.scope_complete and population.unresolved_count == 0 else 0,
        "keyDifferences": len(key_differences),
        "replayMatches": replay_matches,
    }
    nx_interp = ResolutionInterpreter()
    nx_prop = build_conjunction_proposition(
        nx_interp,
        concept_name="NX03OperationalProof",
        subject_id=nx_frame.subject_id,
        attributes=nx_attrs,
        predicate_triples=NX03_PREDICATE,
    )
    return evaluate_evidence_gate(
        nx_interp,
        nx_prop,
        nx_frame,
        population=PopulationWitness(1, (nx_frame.subject_id,), (), (), True),
        frozen_inputs=nx_frozen,
    )


def evaluate_or01_followups(
    snapshot: FollowupSnapshot,
    frame: ProofFrame,
    *,
    authorized_obligation: Optional[AuthorizedObligation] = None,
    replay_matches: Optional[int] = None,
) -> OR01SuiteReport:
    """Run read-only dual-path OR-01 follow-up accounting and NX-03 proof check."""
    frozen = {
        "frame": asdict(frame),
        "snapshot": _snapshot_to_dict(snapshot),
        "authorized_obligation": asdict(authorized_obligation) if authorized_obligation is not None else None,
    }

    if snapshot.reader_error:
        pop = PopulationWitness(0, (), (), (), False)
        err_receipt = evaluate_evidence_gate(
            ResolutionInterpreter(), None, frame, population=pop, reader_error=snapshot.reader_error, frozen_inputs=frozen
        )
        nx_receipt = evaluate_evidence_gate(
            ResolutionInterpreter(), None, frame, population=pop, reader_error=snapshot.reader_error, frozen_inputs=frozen
        )
        return OR01SuiteReport(
            verdict=Verdict.EVALUATION_FAILURE,
            duty_verdict=Verdict.UNDETERMINED,
            audits=(),
            population=pop,
            or01_receipt=err_receipt,
            nx03_receipt=nx_receipt,
        )

    frame_err = frame.validate()
    if frame_err:
        pop = PopulationWitness(0, (), (), (), False)
        inapp = evaluate_evidence_gate(
            ResolutionInterpreter(), None, frame, population=pop, inapplicable_reason=frame_err, frozen_inputs=frozen
        )
        return OR01SuiteReport(
            verdict=Verdict.INAPPLICABLE,
            duty_verdict=Verdict.UNDETERMINED,
            audits=(),
            population=pop,
            or01_receipt=inapp,
            nx03_receipt=inapp,
        )

    valid_requests = {r.id: r for r in snapshot.requests if _in_frame(frame, r)}
    valid_edges = tuple(e for e in snapshot.edges if _in_frame(frame, e))
    valid_claims = tuple(c for c in snapshot.claims if _in_frame(frame, c))
    valid_outcomes = _deduplicate_outcomes(tuple(o for o in snapshot.outcomes if _in_frame(frame, o)))

    included: List[str] = []
    excluded: List[str] = []
    unresolved: List[str] = []
    excluded_counts: Dict[str, int] = {}
    audits: List[FollowupEdgeAudit] = []
    scoped_duty_rows: List[
        Tuple[
            FollowupEdgeAudit,
            WorkRequestRow,
            WorkRequestRow,
            Optional[WorkRequestClaimRow],
            Optional[WorkRequestOutcomeRow],
        ]
    ] = []
    differences: List[str] = []
    all_refs: List[SourceRecordRef] = []
    categories: Dict[str, List[str]] = {
        "completed_witnessed": [],
        "approved_pending": [],
        "cancelled_without_completion": [],
        "unwitnessed_wrong_job": [],
        "unwitnessed_missing_outcome_or_claim": [],
        "parent_not_completed": [],
        "conflicting_attempts": [],
    }

    for edge in valid_edges:
        if edge.edge_type != CAUSED_FOLLOWUP:
            excluded.append(f"excluded_edge_type:{edge.edge_type}:{edge.id}")
            excluded_counts[edge.edge_type] = excluded_counts.get(edge.edge_type, 0) + 1
            continue

        parent = valid_requests.get(edge.parent_id or "")
        child = valid_requests.get(edge.child_id or "")
        if parent is None or child is None:
            unresolved.append(f"{edge.id}:orphan_missing_endpoint")
            categories["unwitnessed_missing_outcome_or_claim"].append(edge.id)
            audits.append(
                FollowupEdgeAudit(
                    edge_id=edge.id,
                    parent_id=edge.parent_id,
                    child_id=edge.child_id,
                    path_a_verdict=Verdict.UNDETERMINED,
                    path_b_verdict=Verdict.UNDETERMINED,
                    category="unwitnessed_missing_outcome_or_claim",
                )
            )
            continue

        included.append(edge.id)
        attempt_state, claim, outcome = _resolve_latest_attempt(child.id, valid_claims, valid_outcomes)
        attrs = _build_edge_attributes(edge, parent, child, claim, outcome)
        edge_refs = _source_refs_for_edge(edge, parent, child, claim, outcome)
        all_refs.extend(edge_refs)

        path_a = _eval_or01_sql_projection(attrs, attempt_state=attempt_state, frame=frame)
        path_b_receipt = _eval_or01_solscript(
            edge, attrs, attempt_state=attempt_state, frame=frame, source_refs=edge_refs
        )
        path_b = path_b_receipt.verdict

        category = _classify_edge(parent, child, attempt_state, claim, outcome)
        categories[category].append(edge.id)

        diff = f"{edge.id}:{path_a.value}!={path_b.value}" if path_a != path_b else None
        if diff is not None:
            differences.append(diff)

        witness_key = f"{edge.id}|{child.id}|{claim.id if claim else ''}|{outcome.id if outcome else ''}"
        audit_entry = FollowupEdgeAudit(
            edge_id=edge.id,
            parent_id=parent.id,
            child_id=child.id,
            path_a_verdict=path_a,
            path_b_verdict=path_b,
            category=category,
            witness_key=witness_key,
            key_difference=diff,
            receipt=path_b_receipt,
        )
        audits.append(audit_entry)
        scoped_duty_rows.append((audit_entry, parent, child, claim, outcome))

    population = PopulationWitness(
        total_observed=len(valid_edges),
        included_ids=tuple(included),
        excluded_ids=tuple(excluded),
        unresolved_ids=tuple(unresolved),
        scope_complete=len(unresolved) == 0,
    )

    if differences or categories["conflicting_attempts"]:
        suite_verdict = Verdict.CONFLICTING
        suite_reason = "parity_or_attempt_conflict"
    elif not included:
        suite_verdict = Verdict.UNDETERMINED
        suite_reason = "no_included_causal_edges"
    elif any(a.path_b_verdict == Verdict.REFUTED for a in audits):
        suite_verdict = Verdict.REFUTED
        suite_reason = "one_or_more_causal_followups_refuted"
    elif unresolved or any(a.path_b_verdict == Verdict.UNDETERMINED for a in audits):
        suite_verdict = Verdict.UNDETERMINED
        suite_reason = "one_or_more_causal_followups_unwitnessed"
    else:
        suite_verdict = Verdict.SUPPORTED
        suite_reason = "all_causal_followups_completed_and_witnessed"

    # Duty discharge is strictly independent from causation and fail-closed.
    duty_verdict, duty_reason = _evaluate_duty_discharge(
        authorized_obligation,
        authorized_obligation_ids=snapshot.authorized_obligation_ids,
        scoped_rows=scoped_duty_rows,
    )

    or01_receipt = ProofReceipt(
        spec_key=SPEC_OR01,
        spec_revision=frame.spec_revision,
        subject_id=frame.subject_id,
        frame=frame,
        source_refs=tuple(all_refs),
        population=population,
        verdict=suite_verdict,
        reason=suite_reason,
        contrary_evidence=tuple(differences) + tuple(categories["conflicting_attempts"]),
        frozen_inputs=frozen,
    )
    duty_receipt = ProofReceipt(
        spec_key=f"{SPEC_OR01}:duty",
        spec_revision=frame.spec_revision,
        subject_id=authorized_obligation.obligation_id if authorized_obligation is not None else frame.subject_id,
        frame=frame,
        source_refs=tuple(all_refs),
        population=population,
        verdict=duty_verdict,
        reason=duty_reason,
        contrary_evidence=(duty_reason,) if duty_verdict in (Verdict.REFUTED, Verdict.CONFLICTING) else (),
        frozen_inputs=frozen,
    )
    nx03_receipt = _build_nx03_receipt(
        frame,
        population,
        differences,
        replay_matches,
        frozen,
        source_or01_receipt=or01_receipt,
    )

    return OR01SuiteReport(
        verdict=suite_verdict,
        duty_verdict=duty_verdict,
        audits=tuple(audits),
        population=population,
        or01_receipt=or01_receipt,
        nx03_receipt=nx03_receipt,
        key_differences=tuple(differences),
        completed_witnessed=tuple(categories["completed_witnessed"]),
        approved_pending=tuple(categories["approved_pending"]),
        cancelled_without_completion=tuple(categories["cancelled_without_completion"]),
        unwitnessed_wrong_job=tuple(categories["unwitnessed_wrong_job"]),
        unwitnessed_missing_outcome_or_claim=tuple(categories["unwitnessed_missing_outcome_or_claim"]),
        parent_not_completed=tuple(categories["parent_not_completed"]),
        conflicting_attempts=tuple(categories["conflicting_attempts"]),
        excluded_by_edge_type=tuple(sorted(excluded_counts.items())),
        duty_reason=duty_reason,
        duty_receipt=duty_receipt,
    )


def replay_frozen_receipt(receipt: ProofReceipt) -> ReplayVerification:
    """Reconstruct frozen snapshot, frame, and obligation from receipt and run twice.

    Supports OR-01 receipts, OR-01:duty receipts, and NX-03 operational-proof receipts.
    Produces an independently measured `measured_nx03_receipt` linked to the source
    OR-01 receipt digest.
    """
    frozen = receipt.frozen_inputs or {}
    frame = _frame_from_dict(frozen["frame"])
    snapshot = _snapshot_from_dict(frozen["snapshot"])
    obligation = _obligation_from_dict(frozen.get("authorized_obligation"))
    recorded_replay_matches = frozen.get("replay_matches") if receipt.spec_key == SPEC_NX03 else None

    first = evaluate_or01_followups(
        snapshot, frame, authorized_obligation=obligation, replay_matches=recorded_replay_matches
    )
    second = evaluate_or01_followups(
        snapshot, frame, authorized_obligation=obligation, replay_matches=recorded_replay_matches
    )
    witness_keys_first = tuple(a.witness_key for a in first.audits)
    witness_keys_second = tuple(a.witness_key for a in second.audits)

    core_replay_ok = (
        first.verdict == second.verdict
        and first.duty_verdict == second.duty_verdict
        and first.duty_reason == second.duty_reason
        and first.or01_receipt.read_set_digest == second.or01_receipt.read_set_digest
        and first.population == second.population
        and witness_keys_first == witness_keys_second
        and not first.key_differences
        and not second.key_differences
    )

    if receipt.spec_key == f"{SPEC_OR01}:duty":
        expected_digest_ok = (
            first.duty_receipt is not None
            and second.duty_receipt is not None
            and first.duty_receipt.read_set_digest == second.duty_receipt.read_set_digest == receipt.read_set_digest
            and first.duty_verdict == receipt.verdict
        )
    elif receipt.spec_key == SPEC_NX03:
        source_digest = frozen.get("source_or01_digest")
        source_verdict = frozen.get("source_or01_verdict")
        source_link_ok = (
            (source_digest is None or first.or01_receipt.read_set_digest == source_digest)
            and (source_verdict is None or first.verdict.value == source_verdict)
        )
        expected_digest_ok = (
            source_link_ok
            and first.nx03_receipt.read_set_digest == second.nx03_receipt.read_set_digest == receipt.read_set_digest
            and first.nx03_receipt.verdict == receipt.verdict
            and (receipt.verdict != Verdict.SUPPORTED or (recorded_replay_matches == 1 and core_replay_ok))
        )
    else:
        expected_digest_ok = (
            first.or01_receipt.read_set_digest == second.or01_receipt.read_set_digest == receipt.read_set_digest
            and first.verdict == receipt.verdict
        )

    matches = core_replay_ok and expected_digest_ok
    measured_nx03 = _build_nx03_receipt(
        frame,
        first.population,
        first.key_differences,
        1 if matches else 0,
        {
            "frame": frozen["frame"],
            "snapshot": frozen["snapshot"],
            "authorized_obligation": frozen.get("authorized_obligation"),
        },
        source_or01_receipt=first.or01_receipt,
    )
    reason = "deterministic_double_replay_matched" if matches else "replay_mismatch"
    return ReplayVerification(
        matches=matches,
        first=first,
        second=second,
        reason=reason,
        measured_nx03_receipt=measured_nx03,
    )


def perturb_single_witness(
    snapshot: FollowupSnapshot,
    frame: ProofFrame,
    target_edge_id: str,
    mutator: Callable[[FollowupSnapshot], FollowupSnapshot],
) -> PerturbationReport:
    """Mutate one witness and prove only the dependent edge's receipt changes."""
    original = evaluate_or01_followups(snapshot, frame)
    perturbed = evaluate_or01_followups(mutator(snapshot), frame)
    before_by_edge = {a.edge_id: a for a in original.audits}
    after_by_edge = {a.edge_id: a for a in perturbed.audits}

    target_before = before_by_edge.get(target_edge_id)
    target_after = after_by_edge.get(target_edge_id)
    dependent_changed = (
        target_before is not None
        and target_after is not None
        and (
            target_before.path_b_verdict != target_after.path_b_verdict
            or (target_before.receipt is not None and target_after.receipt is not None
                and target_before.receipt.read_set_digest != target_after.receipt.read_set_digest)
        )
    )

    independent_ok = True
    for edge_id, before_audit in before_by_edge.items():
        if edge_id == target_edge_id:
            continue
        after_audit = after_by_edge.get(edge_id)
        if after_audit is None:
            independent_ok = False
            break
        before_digest = before_audit.receipt.read_set_digest if before_audit.receipt else None
        after_digest = after_audit.receipt.read_set_digest if after_audit.receipt else None
        if before_audit.path_b_verdict != after_audit.path_b_verdict or before_digest != after_digest:
            independent_ok = False
            break

    return PerturbationReport(
        target_edge_id=target_edge_id,
        dependent_invalidated=dependent_changed,
        independent_unchanged=independent_ok,
        original=original,
        perturbed=perturbed,
    )


def load_or01_snapshot_from_dsn(dsn: str, frame: ProofFrame) -> FollowupSnapshot:
    """Load an immutable OR-01 snapshot from PostgreSQL in a READ ONLY transaction."""
    try:
        import psycopg2
    except ImportError as exc:
        raise RuntimeError("psycopg2 is required to load OR-01 snapshots from PostgreSQL") from exc

    conn = psycopg2.connect(dsn)
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")

            cur.execute(
                """
                SELECT id::text, business_status, valid_from, valid_until, recorded_on_dt, recorded_until_dt, created_by
                FROM resolution.work_request
                ORDER BY id
                """
            )
            requests = tuple(
                WorkRequestRow(
                    id=row[0],
                    status=row[1],
                    valid_from=_iso(row[2]),
                    valid_until=_iso(row[3]),
                    recorded_at=_iso(row[4]),
                    recorded_until=_iso(row[5]),
                    created_by=row[6],
                )
                for row in cur.fetchall()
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
                WorkRequestEdgeRow(
                    id=row[0],
                    parent_id=row[1],
                    child_id=row[2],
                    edge_type=row[3],
                    valid_from=_iso(row[4]),
                    valid_until=_iso(row[5]),
                    recorded_at=_iso(row[6]),
                )
                for row in cur.fetchall()
            )

            cur.execute(
                """
                SELECT id::text, request_id::text, harness_job_id, state, claimed_at, revision_id::text, role
                FROM resolution.work_request_claim
                ORDER BY claimed_at, id
                """
            )
            claims = tuple(
                WorkRequestClaimRow(
                    id=row[0],
                    request_id=row[1],
                    job_id=row[2],
                    state=row[3],
                    claimed_at=_iso(row[4]),
                    revision_id=row[5],
                    valid_from=_iso(row[4]),
                    valid_until=_OPEN_UNTIL,
                    recorded_at=_iso(row[4]),
                    role=row[6],
                )
                for row in cur.fetchall()
            )

            cur.execute(
                """
                SELECT id::text, request_id::text, harness_job_id, outcome_type, claim_id::text, created_at
                FROM resolution.work_request_outcome
                ORDER BY created_at, id
                """
            )
            outcomes = tuple(
                WorkRequestOutcomeRow(
                    id=row[0],
                    request_id=row[1],
                    job_id=row[2],
                    outcome=row[3],
                    claim_id=row[4],
                    valid_from=_iso(row[5]),
                    valid_until=_OPEN_UNTIL,
                    recorded_at=_iso(row[5]),
                )
                for row in cur.fetchall()
            )
            conn.rollback()
    finally:
        conn.close()

    return FollowupSnapshot(requests=requests, edges=edges, claims=claims, outcomes=outcomes)


def _format_cli_output(report: OR01SuiteReport, replay: Optional[ReplayVerification]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "verdict": report.verdict.value,
        "duty_verdict": report.duty_verdict.value,
        "authority": report.or01_receipt.frame.authority,
        "total_edges": report.population.total_observed,
        "included_causal": report.population.included_count,
        "excluded_by_edge_type": dict(report.excluded_by_edge_type),
        "unresolved_count": report.population.unresolved_count,
        "completed_witnessed": len(report.completed_witnessed),
        "approved_pending": len(report.approved_pending),
        "cancelled_without_completion": len(report.cancelled_without_completion),
        "unwitnessed_wrong_job": len(report.unwitnessed_wrong_job),
        "unwitnessed_missing_outcome_or_claim": len(report.unwitnessed_missing_outcome_or_claim),
        "parent_not_completed": len(report.parent_not_completed),
        "conflicting_attempts": len(report.conflicting_attempts),
        "key_differences": list(report.key_differences),
        "nx03_verdict": report.nx03_receipt.verdict.value,
        "read_set_digest": report.or01_receipt.read_set_digest,
    }
    if replay is not None:
        payload["replay_matches"] = replay.matches
        payload["replay_reason"] = replay.reason
        if replay.measured_nx03_receipt is not None:
            payload["nx03_verdict"] = replay.measured_nx03_receipt.verdict.value
            payload["nx03_read_set_digest"] = replay.measured_nx03_receipt.read_set_digest
    return payload


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only OR-01 + NX-03 operational proof verifier")
    parser.add_argument("--dsn", help="PostgreSQL DSN (read-only transaction)")
    parser.add_argument("--snapshot-json", help="Path to frozen snapshot JSON")
    parser.add_argument("--valid-at", default="2026-12-31T08:00:00+00:00")
    parser.add_argument("--recorded-cutoff", default="2026-12-31T23:59:59+00:00")
    parser.add_argument("--observer", default="operational_proof_cli")
    parser.add_argument("--replay-check", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    frame = ProofFrame(
        spec_key=SPEC_OR01,
        spec_revision="1",
        subject_id="resolution.work_request_edge",
        valid_at=args.valid_at,
        recorded_cutoff=args.recorded_cutoff,
        observer=args.observer,
    )
    if args.snapshot_json:
        with open(args.snapshot_json, encoding="utf-8") as handle:
            snapshot = _snapshot_from_dict(json.load(handle))
    elif args.dsn:
        snapshot = load_or01_snapshot_from_dsn(args.dsn, frame)
    else:
        parser.error("one of --dsn or --snapshot-json is required")

    report = evaluate_or01_followups(snapshot, frame)
    replay = replay_frozen_receipt(report.or01_receipt) if args.replay_check else None
    summary = _format_cli_output(report, replay)

    if args.as_json:
        print(json.dumps(summary, sort_keys=True))
    else:
        print(f"OR-01={summary['verdict']} NX-03={summary['nx03_verdict']} diffs={len(report.key_differences)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
