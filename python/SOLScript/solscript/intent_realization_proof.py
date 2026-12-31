"""Read-only advisory OR-02 plan realization & NX-05 residual intent census proofs.

Implements:
- **OR-02**: Establish whether a specified plan revision has been realized across
  ``nebula.implementation_plans`` / ``nebula.blueprints_history``,
  ``resolution.implementation_plan``, WorkRequest claim/outcome chains, and
  ``nebula.attestations`` + ``nebula.roles`` (enforcing V179 independence gates,
  missing-correspondence control ``8261678``, no duplicate witness reuse, and
  status-mismatch vs criterion-failure distinction).
- **NX-05**: Identify residual intent before recommending new work by grounding
  source quotes (reusing ``epistemologist.grounding.verify_quote_in_source``),
  settling identity via ``semantics.asset_identity_claim``, evaluating current
  capability satisfaction (``nebula.v_capability_satisfaction``) and ``OR-02``
  realization, and classifying every criterion into ``witnessed``,
  ``demonstrably_unmet``, ``conflicting``, or ``unknown``.

Zero DDL, zero mutations, zero automatic closure or WorkRequest commissioning.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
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

SPEC_OR02 = "OR-02"
SPEC_NX05 = "NX-05"

OR02_PREDICATE: Tuple[Tuple[str, str, Any], ...] = (
    ("required", ">", 0),
    ("covered", "=", "$required"),
    ("passed", "=", "$required"),
    ("failed", "=", 0),
)

NX05_PREDICATE: Tuple[Tuple[str, str, Any], ...] = (
    ("grounded", "=", 1),
    ("identitySettled", "=", 1),
    ("unmet", ">", 0),
    ("equivalentActive", "=", 0),
    ("scopeComplete", "=", 1),
)

STALE_OR_UNKNOWN_CAPABILITY_STATES = frozenset({"satisfied-stale", "unreachable", "refused", "unknown"})
_DEFAULT_VALID_FROM = "0001-01-01T00:00:00+00:00"
_DEFAULT_RECORDED_AT = "1970-01-01T00:00:00+00:00"
_OPEN_UNTIL = "infinity"


def verify_quote_grounding(excerpt: str, source_text: str) -> Dict[str, Any]:
    """Verify verbatim quote grounding, delegating to ``epistemologist.grounding`` when available."""
    python_root = str(Path(__file__).resolve().parents[2])
    if python_root not in sys.path:
        sys.path.insert(0, python_root)
    try:
        from epistemologist.grounding import verify_quote_in_source  # type: ignore[import-not-found]
        return verify_quote_in_source(excerpt, source_text)
    except Exception:
        source_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
        needle = excerpt.strip()
        if not needle:
            return {"grounded": False, "source_hash": source_hash, "span": None}
        idx = source_text.find(needle)
        if idx >= 0:
            return {"grounded": True, "source_hash": source_hash, "span": (idx, idx + len(needle))}
        return {"grounded": False, "source_hash": source_hash, "span": None}


def source_text_hash(source_text: str) -> str:
    return hashlib.sha256(source_text.encode("utf-8")).hexdigest()


# ── OR-02 Frozen Models ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class NebulaPlanRow:
    id: str
    plan_number: str
    title: str
    status: str
    asset_id: Optional[str] = None
    revision: int = 1
    receipt_status: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT
    recorded_until: Optional[str] = _OPEN_UNTIL


@dataclass(frozen=True)
class ResolutionPlanRow:
    id: str
    plan_number: str
    title: str
    status: str
    asset_id: Optional[str] = None
    revision: int = 1
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT
    recorded_until: Optional[str] = _OPEN_UNTIL


@dataclass(frozen=True)
class PlanCorrespondence:
    plan_number: str
    nebula_plan_id: Optional[str]
    resolution_plan_id: Optional[str]
    approved: bool
    identity_claim_id: Optional[str] = None
    title_matched_only: bool = False


@dataclass(frozen=True)
class PlanCriterion:
    criterion_id: str
    plan_number: str
    description: str
    mandatory: bool = True
    expected_artifact_revision: Optional[str] = None


@dataclass(frozen=True)
class CriterionLink:
    criterion_id: str
    work_request_id: str
    outcome_id: Optional[str] = None
    attestation_id: Optional[str] = None
    artifact_revision: Optional[str] = None


@dataclass(frozen=True)
class PlanWorkRequestRow:
    id: str
    title: str
    business_status: str
    plan_id: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT


@dataclass(frozen=True)
class PlanClaimRow:
    id: str
    request_id: str
    harness_job_id: Optional[str]
    state: str = "COMPLETED"
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT


@dataclass(frozen=True)
class PlanOutcomeRow:
    id: str
    request_id: str
    claim_id: str
    harness_job_id: str
    outcome_type: str
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: Optional[str] = _OPEN_UNTIL
    recorded_at: str = _DEFAULT_RECORDED_AT


@dataclass(frozen=True)
class AttestationRow:
    attestation_id: str
    work_ref: str
    kind: str  # verification_request | attestation | greenlight
    requested_by: str
    attester_role: Optional[str]
    evidence: Tuple[str, ...] = ()
    cites_id: Optional[str] = None
    recorded_at: str = _DEFAULT_RECORDED_AT
    recorded_until: Optional[str] = _OPEN_UNTIL


@dataclass(frozen=True)
class RoleGrantRow:
    name: str
    can_verify_work_requests: bool = False
    can_greenlight: bool = False


@dataclass(frozen=True)
class IdentityClaimRow:
    id: str
    asset_id: str
    candidate_asset_id: Optional[str]
    claim_type: str
    status: str  # open | resolved | rejected
    decided_by: Optional[str] = None
    created_at: str = _DEFAULT_RECORDED_AT
    expired_at: Optional[str] = None


@dataclass(frozen=True)
class OR02Snapshot:
    nebula_plans: Tuple[NebulaPlanRow, ...] = ()
    resolution_plans: Tuple[ResolutionPlanRow, ...] = ()
    correspondences: Tuple[PlanCorrespondence, ...] = ()
    criteria: Tuple[PlanCriterion, ...] = ()
    links: Tuple[CriterionLink, ...] = ()
    work_requests: Tuple[PlanWorkRequestRow, ...] = ()
    claims: Tuple[PlanClaimRow, ...] = ()
    outcomes: Tuple[PlanOutcomeRow, ...] = ()
    attestations: Tuple[AttestationRow, ...] = ()
    roles: Tuple[RoleGrantRow, ...] = ()
    identity_claims: Tuple[IdentityClaimRow, ...] = ()
    reader_error: Optional[str] = None


@dataclass(frozen=True)
class PlanCensusSummary:
    nebula_count: int
    resolution_count: int
    number_matches: int
    absent_in_resolution: int
    status_differences: int
    status_mismatch_numbers: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CriterionAudit:
    criterion_id: str
    mandatory: bool
    classification: str  # passed | failed | unknown
    witness_key: Optional[str]
    reason: str


@dataclass(frozen=True)
class OR02Report:
    plan_number: str
    nebula_plan_id: Optional[str]
    resolution_plan_id: Optional[str]
    attributes: Dict[str, Any]
    sql_verdict: Verdict
    solscript_verdict: Verdict
    receipt: ProofReceipt
    key_differences: Tuple[str, ...]
    criterion_audits: Tuple[CriterionAudit, ...]
    census: PlanCensusSummary
    status_mismatch: bool
    criterion_failure: bool


# ── NX-05 Frozen Models ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class SourceObservationRow:
    id: str
    raw_hash: str
    source_text: str
    observed_at: str = _DEFAULT_RECORDED_AT
    expired_at: Optional[str] = None


@dataclass(frozen=True)
class InterpretationRow:
    id: str
    observation_id: str
    excerpt: str
    candidate_key: str
    standing: str = "asserted"  # asserted | inferred | contested | speculative | retracted
    dissent_refs: Tuple[str, ...] = ()
    retracted: bool = False
    recorded_at: str = _DEFAULT_RECORDED_AT


@dataclass(frozen=True)
class CapabilitySatisfactionRow:
    capability_id: str
    capability: str
    satisfaction_state: str  # satisfied | satisfied-stale | unsatisfied | unreachable | refused | unknown
    last_observed_at: Optional[str] = None


@dataclass(frozen=True)
class EquivalentWorkRow:
    work_request_id: str
    title: str
    business_status: str
    active: bool = True


@dataclass(frozen=True)
class IntentCriterionCandidate:
    criterion_id: str
    description: str
    or02_report: Optional[OR02Report] = None
    capability_row: Optional[CapabilitySatisfactionRow] = None
    independent_observation_state: Optional[str] = None  # witnessed | demonstrably_unmet | conflicting | unknown
    evidence_expires_at: Optional[str] = None
    evidence_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class NX05CandidateInput:
    candidate_id: str
    asset_id: str
    observation: SourceObservationRow
    interpretation: InterpretationRow
    identity_claims: Tuple[IdentityClaimRow, ...] = ()
    criteria: Tuple[IntentCriterionCandidate, ...] = ()
    equivalent_works: Tuple[EquivalentWorkRow, ...] = ()
    scope_complete: bool = True
    reader_error: Optional[str] = None


@dataclass(frozen=True)
class CriterionClassification:
    criterion_id: str
    label: str  # witnessed | demonstrably_unmet | conflicting | unknown
    evidence_ids: Tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class NX05CandidateReport:
    candidate_id: str
    claim_dedup_key: str
    grounded: bool
    counts_by_class: Dict[str, int]
    criteria_classifications: Tuple[CriterionClassification, ...]
    evidence_ids: Tuple[str, ...]
    planner_eligible: bool
    attributes: Dict[str, Any]
    sql_verdict: Verdict
    solscript_verdict: Verdict
    receipt: ProofReceipt
    key_differences: Tuple[str, ...]


@dataclass(frozen=True)
class IntentReplayVerification:
    matches: bool
    first_verdict: Verdict
    second_verdict: Verdict
    read_set_digest: str
    reason: str


@dataclass(frozen=True)
class IntentPerturbationReport:
    target_id: str
    invalidated_ids: Tuple[str, ...]
    unaffected_ids: Tuple[str, ...]


def _in_frame(frame: ProofFrame, row: Any) -> bool:
    return frame.is_valid_in_frame(
        getattr(row, "valid_from", _DEFAULT_VALID_FROM),
        getattr(row, "valid_until", _OPEN_UNTIL),
        getattr(row, "recorded_at", _DEFAULT_RECORDED_AT),
        getattr(row, "recorded_until", _OPEN_UNTIL),
    )


def _eval_predicate_sql(
    predicate: Sequence[Tuple[str, str, Any]],
    attrs: Dict[str, Any],
    *,
    conflicts: Sequence[str],
    frame: ProofFrame,
    undetermined_override: bool = False,
) -> Verdict:
    if frame.validate() is not None:
        return Verdict.INAPPLICABLE
    if conflicts:
        return Verdict.CONFLICTING
    if undetermined_override:
        return Verdict.UNDETERMINED
    has_missing = False
    for lhs, op_symbol, rhs_spec in predicate:
        actual = attrs.get(lhs)
        expected = attrs.get(rhs_spec[1:]) if isinstance(rhs_spec, str) and rhs_spec.startswith("$") else rhs_spec
        if actual is None or expected is None:
            has_missing = True
            continue
        if op_symbol == "=" and actual != expected:
            return Verdict.REFUTED
        if op_symbol == ">" and not (actual > expected):
            return Verdict.REFUTED
    return Verdict.UNDETERMINED if has_missing else Verdict.SUPPORTED


def evaluate_or02_raw_predicate(attributes: Dict[str, Any], frame: ProofFrame) -> ProofReceipt:
    """Evaluate a synthetic OR-02 predicate dictionary through SOLScript + Evidence Gate."""
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="OR02Synthetic",
        subject_id=frame.subject_id,
        attributes=attributes,
        predicate_triples=OR02_PREDICATE,
    )
    return evaluate_evidence_gate(
        interp,
        prop,
        frame,
        population=PopulationWitness(1, (frame.subject_id,), (), (), True),
        frozen_inputs={"attributes": dict(attributes)},
    )


def evaluate_nx05_raw_predicate(attributes: Dict[str, Any], frame: ProofFrame) -> ProofReceipt:
    """Evaluate a synthetic NX-05 predicate dictionary through SOLScript + Evidence Gate."""
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="NX05Synthetic",
        subject_id=frame.subject_id,
        attributes=attributes,
        predicate_triples=NX05_PREDICATE,
    )
    return evaluate_evidence_gate(
        interp,
        prop,
        frame,
        population=PopulationWitness(1, (frame.subject_id,), (), (), True),
        frozen_inputs={"attributes": dict(attributes)},
    )


def compute_plan_census(
    nebula_plans: Sequence[NebulaPlanRow],
    resolution_plans: Sequence[ResolutionPlanRow],
) -> PlanCensusSummary:
    """Reconcile Nebula vs Resolution plan rows while preserving both UUIDs."""
    res_by_num = {p.plan_number: p for p in resolution_plans}
    matches = 0
    absent = 0
    mismatch_nums: List[str] = []
    for np in nebula_plans:
        rp = res_by_num.get(np.plan_number)
        if rp is None:
            absent += 1
        else:
            matches += 1
            if np.status != rp.status:
                mismatch_nums.append(np.plan_number)
    return PlanCensusSummary(
        nebula_count=len(nebula_plans),
        resolution_count=len(resolution_plans),
        number_matches=matches,
        absent_in_resolution=absent,
        status_differences=len(mismatch_nums),
        status_mismatch_numbers=tuple(sorted(mismatch_nums)),
    )


def _attestation_valid(
    att: AttestationRow,
    roles_by_name: Dict[str, RoleGrantRow],
    attestations_by_id: Dict[str, AttestationRow],
) -> Tuple[bool, str]:
    """Enforce V179 independence gates G1/G2/G3/ATP0005."""
    if not att.attester_role or att.attester_role == att.requested_by:
        return False, "invalid_self_attestation"
    if not att.evidence or any(not str(e).strip() for e in att.evidence):
        return False, "empty_attestation_evidence"
    role = roles_by_name.get(att.attester_role)
    if role is None or not role.can_verify_work_requests:
        return False, "attester_lacks_can_verify_work_requests"
    if att.cites_id is not None:
        cited = attestations_by_id.get(att.cites_id)
        if cited is None or cited.kind != "verification_request" or cited.work_ref != att.work_ref:
            return False, "invalid_attestation_citation"
    return True, "valid_independent_attestation"


def evaluate_or02_plan(
    snapshot: OR02Snapshot,
    frame: ProofFrame,
    *,
    plan_number: str,
) -> OR02Report:
    """Evaluate OR-02 plan revision realization for ``plan_number`` under ``frame``."""
    plan_frame = ProofFrame(
        spec_key=SPEC_OR02,
        spec_revision=frame.spec_revision,
        subject_id=f"plan:{plan_number}",
        valid_at=frame.valid_at,
        recorded_cutoff=frame.recorded_cutoff,
        observer=frame.observer,
        authority=frame.authority,
        policy_version=frame.policy_version,
        source_ids=frame.source_ids,
        representation_ids=frame.representation_ids,
    )
    frozen = {
        "kind": SPEC_OR02,
        "frame": asdict(plan_frame),
        "plan_number": plan_number,
        "snapshot": {k: [asdict(x) for x in getattr(snapshot, k)] if isinstance(getattr(snapshot, k), tuple) else getattr(snapshot, k)
                     for k in ("nebula_plans", "resolution_plans", "correspondences", "criteria", "links",
                               "work_requests", "claims", "outcomes", "attestations", "roles", "identity_claims", "reader_error")},
    }

    if snapshot.reader_error:
        pop = PopulationWitness(0, (), (), (), False)
        rec = evaluate_evidence_gate(ResolutionInterpreter(), None, plan_frame, population=pop, reader_error=snapshot.reader_error, frozen_inputs=frozen)
        return OR02Report(plan_number, None, None, {}, Verdict.EVALUATION_FAILURE, Verdict.EVALUATION_FAILURE, rec, (), (), PlanCensusSummary(0, 0, 0, 0, 0), False, False)

    valid_nebula = tuple(p for p in snapshot.nebula_plans if _in_frame(plan_frame, p))
    valid_res = tuple(p for p in snapshot.resolution_plans if _in_frame(plan_frame, p))
    census = compute_plan_census(valid_nebula, valid_res)

    neb_plan = next((p for p in valid_nebula if p.plan_number == plan_number), None)
    res_plan = next((p for p in valid_res if p.plan_number == plan_number), None)
    neb_id = neb_plan.id if neb_plan else None
    res_id = res_plan.id if res_plan else None

    # Correspondence check: plan_number suggests, title NEVER authorizes
    matching_corrs = [c for c in snapshot.correspondences if c.plan_number == plan_number]
    approved_corrs = [c for c in matching_corrs if c.approved and not c.title_matched_only and c.nebula_plan_id and c.resolution_plan_id]

    conflicts: List[str] = []
    unresolved: List[str] = []
    if len(approved_corrs) > 1:
        conflicts.append(f"conflicting_correspondences:{plan_number}")
    elif len(approved_corrs) == 0 or neb_plan is None or res_plan is None:
        unresolved.append(f"missing_correspondence:{plan_number}")

    if conflicts or unresolved:
        verdict = Verdict.CONFLICTING if conflicts else Verdict.UNDETERMINED
        pop = PopulationWitness(1, (), (), tuple(unresolved), scope_complete=len(unresolved) == 0)
        rec = evaluate_evidence_gate(
            ResolutionInterpreter(),
            None,
            plan_frame,
            population=pop,
            authoritative_conflicts=conflicts,
            frozen_inputs=frozen,
        )
        status_mm = bool(neb_plan and res_plan and neb_plan.status != res_plan.status)
        return OR02Report(plan_number, neb_id, res_id, {}, verdict, rec.verdict, rec, (), (), census, status_mm, False)

    # Distinct mandatory criteria
    plan_criteria = [c for c in snapshot.criteria if c.plan_number == plan_number]
    seen_crit_ids: set[str] = set()
    mandatory_criteria: List[PlanCriterion] = []
    excluded_ids: List[str] = []
    for crit in plan_criteria:
        if not crit.mandatory:
            excluded_ids.append(f"non_mandatory:{crit.criterion_id}")
            continue
        if crit.criterion_id not in seen_crit_ids:
            seen_crit_ids.add(crit.criterion_id)
            mandatory_criteria.append(crit)

    wr_by_id = {w.id: w for w in snapshot.work_requests if _in_frame(plan_frame, w)}
    claims_by_req: Dict[str, List[PlanClaimRow]] = {}
    for cl in snapshot.claims:
        if _in_frame(plan_frame, cl):
            claims_by_req.setdefault(cl.request_id, []).append(cl)
    outcomes_by_id = {o.id: o for o in snapshot.outcomes if _in_frame(plan_frame, o)}
    atts_by_id = {a.attestation_id: a for a in snapshot.attestations if _in_frame(plan_frame, a)}
    roles_by_name = {r.name: r for r in snapshot.roles}
    links_by_crit: Dict[str, CriterionLink] = {lnk.criterion_id: lnk for lnk in snapshot.links}

    required = len(mandatory_criteria)
    covered = 0
    passed = 0
    failed = 0
    seen_witness_keys: set[str] = set()
    seen_att_ids: set[str] = set()
    seen_out_ids: set[str] = set()
    audits: List[CriterionAudit] = []

    for crit in mandatory_criteria:
        lnk = links_by_crit.get(crit.criterion_id)
        if lnk is None:
            audits.append(CriterionAudit(crit.criterion_id, True, "unknown", None, "missing_criterion_link"))
            unresolved.append(f"missing_link:{crit.criterion_id}")
            continue
        wr = wr_by_id.get(lnk.work_request_id)
        outcome = outcomes_by_id.get(lnk.outcome_id or "")
        req_claims = claims_by_req.get(lnk.work_request_id, [])
        claim = next((c for c in req_claims if outcome and c.id == outcome.claim_id), req_claims[-1] if req_claims else None)

        if wr is None or claim is None or outcome is None:
            audits.append(CriterionAudit(crit.criterion_id, True, "unknown", None, "incomplete_execution_chain"))
            unresolved.append(f"incomplete_chain:{crit.criterion_id}")
            continue
        if outcome.harness_job_id != claim.harness_job_id:
            audits.append(CriterionAudit(crit.criterion_id, True, "unknown", None, "claim_outcome_job_mismatch"))
            unresolved.append(f"job_mismatch:{crit.criterion_id}")
            continue
        if outcome.outcome_type in ("failed", "blocked"):
            covered += 1
            failed += 1
            audits.append(CriterionAudit(crit.criterion_id, True, "failed", f"out:{outcome.id}", f"outcome_{outcome.outcome_type}"))
            continue
        if wr.business_status != "COMPLETED" or outcome.outcome_type != "completed":
            audits.append(CriterionAudit(crit.criterion_id, True, "unknown", None, "work_request_not_completed"))
            unresolved.append(f"not_completed:{crit.criterion_id}")
            continue
        if crit.expected_artifact_revision and lnk.artifact_revision != crit.expected_artifact_revision:
            audits.append(CriterionAudit(crit.criterion_id, True, "unknown", None, "stale_or_revision_mismatch"))
            unresolved.append(f"revision_mismatch:{crit.criterion_id}")
            continue

        att = atts_by_id.get(lnk.attestation_id or "")
        if att is None:
            audits.append(CriterionAudit(crit.criterion_id, True, "unknown", None, "missing_attestation"))
            unresolved.append(f"missing_attestation:{crit.criterion_id}")
            continue
        att_ok, att_reason = _attestation_valid(att, roles_by_name, atts_by_id)
        if not att_ok:
            audits.append(CriterionAudit(crit.criterion_id, True, "unknown", None, att_reason))
            unresolved.append(f"{att_reason}:{crit.criterion_id}")
            continue

        witness_key = f"att:{att.attestation_id}|out:{outcome.id}"
        if witness_key in seen_witness_keys or att.attestation_id in seen_att_ids or outcome.id in seen_out_ids:
            audits.append(CriterionAudit(crit.criterion_id, True, "unknown", witness_key, "duplicate_witness_reuse"))
            unresolved.append(f"duplicate_witness_reuse:{crit.criterion_id}")
            continue

        seen_witness_keys.add(witness_key)
        seen_att_ids.add(att.attestation_id)
        seen_out_ids.add(outcome.id)
        covered += 1
        passed += 1
        audits.append(CriterionAudit(crit.criterion_id, True, "passed", witness_key, "witnessed_independent_pass"))

    attrs = {"required": required, "covered": covered, "passed": passed, "failed": failed}
    status_mismatch = (
        neb_plan.status != res_plan.status
        or (neb_plan.receipt_status is not None and neb_plan.receipt_status != neb_plan.status)
        or (neb_plan.status == "completed" and (required == 0 or passed < required))
    )
    criterion_failure = failed > 0

    # Gated verdict: zero criteria or missing witnesses => UNDETERMINED; decisive failure => REFUTED
    undetermined_gate = (failed == 0) and (required == 0 or covered < required or passed < required)
    pop = PopulationWitness(
        total_observed=required + len(excluded_ids),
        included_ids=tuple(c.criterion_id for c in mandatory_criteria),
        excluded_ids=tuple(excluded_ids),
        unresolved_ids=tuple(unresolved),
        scope_complete=len(unresolved) == 0,
    )
    sql_verdict = _eval_predicate_sql(OR02_PREDICATE, attrs, conflicts=conflicts, frame=plan_frame, undetermined_override=undetermined_gate)

    interp = ResolutionInterpreter()
    if undetermined_gate:
        receipt = evaluate_evidence_gate(
            interp,
            None,
            plan_frame,
            population=pop,
            authoritative_conflicts=conflicts,
            frozen_inputs=frozen,
        )
    else:
        prop = build_conjunction_proposition(
            interp,
            concept_name="PlanRevisionRealization",
            subject_id=plan_frame.subject_id,
            attributes=attrs,
            predicate_triples=OR02_PREDICATE,
        )
        receipt = evaluate_evidence_gate(
            interp,
            prop,
            plan_frame,
            population=pop,
            authoritative_conflicts=conflicts,
            frozen_inputs=frozen,
        )

    diffs = (f"{plan_number}:{sql_verdict.value}!={receipt.verdict.value}",) if sql_verdict != receipt.verdict else ()
    return OR02Report(
        plan_number=plan_number,
        nebula_plan_id=neb_id,
        resolution_plan_id=res_id,
        attributes=attrs,
        sql_verdict=sql_verdict,
        solscript_verdict=receipt.verdict,
        receipt=receipt,
        key_differences=diffs,
        criterion_audits=tuple(audits),
        census=census,
        status_mismatch=status_mismatch,
        criterion_failure=criterion_failure,
    )


def evaluate_nx05_candidate(
    candidate: NX05CandidateInput,
    frame: ProofFrame,
    *,
    capability_ttl_days: int = 7,
) -> NX05CandidateReport:
    """Evaluate NX-05 residual intent for one candidate (strictly read-only advisory)."""
    cand_frame = ProofFrame(
        spec_key=SPEC_NX05,
        spec_revision=frame.spec_revision,
        subject_id=f"intent:{candidate.candidate_id}",
        valid_at=frame.valid_at,
        recorded_cutoff=frame.recorded_cutoff,
        observer=frame.observer,
        authority="advisory",
        policy_version=frame.policy_version,
        source_ids=frame.source_ids,
        representation_ids=frame.representation_ids,
    )
    quote_res = verify_quote_grounding(candidate.interpretation.excerpt, candidate.observation.source_text)
    span_str = str(quote_res.get("span"))
    dedup_key = hashlib.sha256(
        f"{candidate.observation.id}|{candidate.observation.raw_hash}|{span_str}|{candidate.candidate_id}".encode("utf-8")
    ).hexdigest()

    frozen = {
        "kind": SPEC_NX05,
        "frame": asdict(cand_frame),
        "capability_ttl_days": capability_ttl_days,
        "candidate": asdict(candidate),
    }

    if candidate.reader_error:
        rec = evaluate_evidence_gate(ResolutionInterpreter(), None, cand_frame, reader_error=candidate.reader_error, frozen_inputs=frozen)
        return NX05CandidateReport(candidate.candidate_id, dedup_key, False, {"witnessed": 0, "demonstrably_unmet": 0, "conflicting": 0, "unknown": 0}, (), (), False, {}, Verdict.EVALUATION_FAILURE, rec.verdict, rec, ())

    valid_at_dt = parse_iso_timestamp(cand_frame.valid_at)
    cutoff_dt = parse_iso_timestamp(cand_frame.recorded_cutoff)
    obs_dt = parse_iso_timestamp(candidate.observation.observed_at)
    interp_recorded_dt = parse_iso_timestamp(candidate.interpretation.recorded_at)

    obs_in_frame = (
        obs_dt is not None
        and valid_at_dt is not None
        and cutoff_dt is not None
        and obs_dt <= valid_at_dt
        and obs_dt <= cutoff_dt
    )
    interp_in_frame = (
        interp_recorded_dt is not None
        and valid_at_dt is not None
        and cutoff_dt is not None
        and interp_recorded_dt <= valid_at_dt
        and interp_recorded_dt <= cutoff_dt
    )
    obs_id_matches = (
        bool(candidate.observation.id)
        and bool(candidate.interpretation.observation_id)
        and candidate.interpretation.observation_id == candidate.observation.id
    )
    obs_expired = (
        candidate.observation.expired_at is not None
        and valid_at_dt is not None
        and (parse_iso_timestamp(candidate.observation.expired_at) or valid_at_dt) <= valid_at_dt
    )
    hash_ok = (not candidate.observation.raw_hash) or (quote_res.get("source_hash") == candidate.observation.raw_hash)
    grounded = bool(
        quote_res.get("grounded")
        and obs_id_matches
        and obs_in_frame
        and interp_in_frame
        and hash_ok
        and not obs_expired
        and not candidate.interpretation.retracted
        and candidate.interpretation.standing != "retracted"
    )

    # Identity settlement via semantics.asset_identity_claim
    active_resolved = [
        cl
        for cl in candidate.identity_claims
        if cl.asset_id == candidate.asset_id
        and cl.expired_at is None
        and cl.status == "resolved"
        and cl.decided_by
        and cl.decided_by.strip()
    ]
    conflicts: List[str] = []
    if len(active_resolved) > 1 and len({cl.candidate_asset_id for cl in active_resolved}) > 1:
        conflicts.append(f"conflicting_identity_claims:{candidate.asset_id}")
        identity_settled = 0
    elif len(active_resolved) == 1:
        identity_settled = 1
    else:
        identity_settled = 0

    if candidate.interpretation.dissent_refs:
        conflicts.extend(f"dissent:{d}" for d in candidate.interpretation.dissent_refs)

    counts = {"witnessed": 0, "demonstrably_unmet": 0, "conflicting": 0, "unknown": 0}
    classifications: List[CriterionClassification] = []
    all_evidence_ids: List[str] = [candidate.observation.id, candidate.interpretation.id]
    all_evidence_ids.extend(cl.id for cl in active_resolved)

    for crit in candidate.criteria:
        ev_ids = list(crit.evidence_ids)
        if crit.or02_report is not None:
            ev_ids.append(crit.or02_report.receipt.read_set_digest)
        if crit.capability_row is not None:
            ev_ids.append(crit.capability_row.capability_id)

        ev_expired = (
            crit.evidence_expires_at is not None
            and valid_at_dt is not None
            and (parse_iso_timestamp(crit.evidence_expires_at) or valid_at_dt) <= valid_at_dt
        )

        if candidate.interpretation.dissent_refs or crit.independent_observation_state == "conflicting" or (
            crit.or02_report is not None and crit.or02_report.solscript_verdict == Verdict.CONFLICTING
        ):
            label, reason = "conflicting", "dissent_or_authoritative_conflict"
        elif not grounded or ev_expired:
            label, reason = "unknown", "ungrounded_retracted_or_expired_evidence"
        elif crit.or02_report is not None:
            if crit.or02_report.solscript_verdict == Verdict.SUPPORTED:
                label, reason = "witnessed", "or02_realization_supported"
            elif crit.or02_report.solscript_verdict == Verdict.REFUTED:
                label, reason = "demonstrably_unmet", "or02_criterion_failed"
            else:
                label, reason = "unknown", "or02_undetermined"
        elif crit.capability_row is not None:
            state = crit.capability_row.satisfaction_state
            if state == "satisfied":
                cap_obs_dt = parse_iso_timestamp(crit.capability_row.last_observed_at)
                cap_in_frame = (
                    cap_obs_dt is not None
                    and valid_at_dt is not None
                    and cutoff_dt is not None
                    and cap_obs_dt <= valid_at_dt
                    and cap_obs_dt <= cutoff_dt
                )
                if not cap_in_frame:
                    label, reason = "unknown", "capability_evidence_outside_frame"
                elif (valid_at_dt - cap_obs_dt).total_seconds() <= capability_ttl_days * 86400:
                    label, reason = "witnessed", "fresh_capability_satisfied"
                else:
                    label, reason = "unknown", "capability_evidence_stale"
            elif state == "unsatisfied":
                label, reason = "demonstrably_unmet", "capability_unsatisfied"
            else:
                label, reason = "unknown", f"capability_{state}"
        elif crit.independent_observation_state in ("witnessed", "demonstrably_unmet", "unknown"):
            label = crit.independent_observation_state
            reason = f"independent_observation_{label}"
        else:
            label, reason = "unknown", "no_realization_evidence"

        counts[label] += 1
        all_evidence_ids.extend(ev_ids)
        classifications.append(CriterionClassification(crit.criterion_id, label, tuple(dict.fromkeys(ev_ids)), reason))

    equivalent_active = 1 if any(w.active for w in candidate.equivalent_works) else 0
    attrs = {
        "grounded": 1 if grounded else 0,
        "identitySettled": identity_settled,
        "unmet": counts["demonstrably_unmet"],
        "equivalentActive": equivalent_active,
        "scopeComplete": 1 if candidate.scope_complete else 0,
    }

    # Withhold planner eligibility whenever ungrounded, unsettled, incomplete, or conflicting
    undetermined_gate = (
        not conflicts
        and (not grounded or identity_settled == 0 or not candidate.scope_complete)
        and equivalent_active == 0
    )
    pop = PopulationWitness(
        total_observed=max(1, len(candidate.criteria)),
        included_ids=tuple(c.criterion_id for c in candidate.criteria) or (candidate.candidate_id,),
        excluded_ids=(),
        unresolved_ids=() if (grounded and identity_settled == 1 and candidate.scope_complete) else (f"unresolved:{candidate.candidate_id}",),
        scope_complete=candidate.scope_complete and grounded and identity_settled == 1,
    )
    sql_verdict = _eval_predicate_sql(NX05_PREDICATE, attrs, conflicts=conflicts, frame=cand_frame, undetermined_override=undetermined_gate)

    interp = ResolutionInterpreter()
    if conflicts:
        receipt = evaluate_evidence_gate(interp, None, cand_frame, population=pop, authoritative_conflicts=conflicts, frozen_inputs=frozen)
    elif undetermined_gate:
        receipt = evaluate_evidence_gate(interp, None, cand_frame, population=pop, frozen_inputs=frozen)
    else:
        prop = build_conjunction_proposition(
            interp,
            concept_name="ResidualIntentCandidate",
            subject_id=cand_frame.subject_id,
            attributes=attrs,
            predicate_triples=NX05_PREDICATE,
        )
        receipt = evaluate_evidence_gate(interp, prop, cand_frame, population=pop, frozen_inputs=frozen)

    diffs = (f"{candidate.candidate_id}:{sql_verdict.value}!={receipt.verdict.value}",) if sql_verdict != receipt.verdict else ()
    planner_eligible = receipt.verdict == Verdict.SUPPORTED and not conflicts
    return NX05CandidateReport(
        candidate_id=candidate.candidate_id,
        claim_dedup_key=dedup_key,
        grounded=grounded,
        counts_by_class=counts,
        criteria_classifications=tuple(classifications),
        evidence_ids=tuple(dict.fromkeys(all_evidence_ids)),
        planner_eligible=planner_eligible,
        attributes=attrs,
        sql_verdict=sql_verdict,
        solscript_verdict=receipt.verdict,
        receipt=receipt,
        key_differences=diffs,
    )


def deduplicate_transcript_candidates(
    reports: Sequence[NX05CandidateReport],
) -> Tuple[NX05CandidateReport, ...]:
    """Deduplicate repeated transcript replay passes by ``claim_dedup_key``."""
    by_key: Dict[str, NX05CandidateReport] = {}
    for rep in reports:
        if rep.claim_dedup_key not in by_key:
            by_key[rep.claim_dedup_key] = rep
    return tuple(by_key.values())


def perturb_intent_census(
    candidates: Sequence[NX05CandidateInput],
    frame: ProofFrame,
    target_candidate_id: str,
    mutator: Callable[[NX05CandidateInput], NX05CandidateInput],
) -> IntentPerturbationReport:
    """Mutate one candidate and verify only that candidate's digest/verdict changes."""
    before = {c.candidate_id: evaluate_nx05_candidate(c, frame) for c in candidates}
    mutated = [mutator(c) if c.candidate_id == target_candidate_id else c for c in candidates]
    after = {c.candidate_id: evaluate_nx05_candidate(c, frame) for c in mutated}

    invalidated: List[str] = []
    unaffected: List[str] = []
    for cid, rep_b in before.items():
        rep_a = after[cid]
        if rep_b.solscript_verdict != rep_a.solscript_verdict or rep_b.receipt.read_set_digest != rep_a.receipt.read_set_digest:
            invalidated.append(cid)
        else:
            unaffected.append(cid)
    return IntentPerturbationReport(target_candidate_id, tuple(invalidated), tuple(unaffected))


def replay_frozen_or02_receipt(receipt: ProofReceipt) -> IntentReplayVerification:
    """Reconstruct OR-02 snapshot from receipt and execute twice deterministically."""
    frozen = receipt.frozen_inputs or {}
    frame_d = dict(frozen["frame"])
    frame_d["source_ids"] = tuple(frame_d.get("source_ids", ()))
    frame_d["representation_ids"] = tuple(frame_d.get("representation_ids", ()))
    frame = ProofFrame(**frame_d)
    sd = frozen["snapshot"]
    snap = OR02Snapshot(
        nebula_plans=tuple(NebulaPlanRow(**x) for x in sd.get("nebula_plans", ())),
        resolution_plans=tuple(ResolutionPlanRow(**x) for x in sd.get("resolution_plans", ())),
        correspondences=tuple(PlanCorrespondence(**x) for x in sd.get("correspondences", ())),
        criteria=tuple(PlanCriterion(**x) for x in sd.get("criteria", ())),
        links=tuple(CriterionLink(**x) for x in sd.get("links", ())),
        work_requests=tuple(PlanWorkRequestRow(**x) for x in sd.get("work_requests", ())),
        claims=tuple(PlanClaimRow(**x) for x in sd.get("claims", ())),
        outcomes=tuple(PlanOutcomeRow(**x) for x in sd.get("outcomes", ())),
        attestations=tuple(AttestationRow(**{**x, "evidence": tuple(x.get("evidence", ()))}) for x in sd.get("attestations", ())),
        roles=tuple(RoleGrantRow(**x) for x in sd.get("roles", ())),
        identity_claims=tuple(IdentityClaimRow(**x) for x in sd.get("identity_claims", ())),
        reader_error=sd.get("reader_error"),
    )
    r1 = evaluate_or02_plan(snap, frame, plan_number=frozen["plan_number"])
    r2 = evaluate_or02_plan(snap, frame, plan_number=frozen["plan_number"])
    ok = (
        r1.solscript_verdict == r2.solscript_verdict
        and r1.receipt.read_set_digest == r2.receipt.read_set_digest == receipt.read_set_digest
        and not r1.key_differences
    )
    return IntentReplayVerification(
        ok,
        r1.solscript_verdict,
        r2.solscript_verdict,
        r1.receipt.read_set_digest,
        "deterministic_double_replay_matched" if ok else "replay_mismatch",
    )


def load_live_census_from_dsn(dsn: str) -> Dict[str, Any]:
    """Read-only live census of plans, capability satisfaction, and identity claims."""
    try:
        import psycopg2
    except ImportError as exc:
        raise RuntimeError("psycopg2 is required to query live census") from exc

    conn = psycopg2.connect(dsn)
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT id::text, plan_number, title, status, asset_id::text FROM nebula.implementation_plans ORDER BY plan_number")
            neb = tuple(NebulaPlanRow(r[0], r[1], r[2], r[3], r[4]) for r in cur.fetchall())
            cur.execute("SELECT id::text, plan_number, title, status, asset_id::text FROM resolution.implementation_plan ORDER BY plan_number")
            res = tuple(ResolutionPlanRow(r[0], r[1], r[2], r[3], r[4]) for r in cur.fetchall())
            cur.execute("SELECT capability_id::text, capability, satisfaction_state, last_observed_at FROM nebula.v_capability_satisfaction")
            caps = [
                {"capability_id": r[0], "capability": r[1], "satisfaction_state": r[2], "last_observed_at": r[3].isoformat() if r[3] else None}
                for r in cur.fetchall()
            ]
            cur.execute("SELECT status, count(*) FROM semantics.asset_identity_claim GROUP BY status ORDER BY status")
            id_claims = {r[0]: int(r[1]) for r in cur.fetchall()}
            conn.rollback()
    finally:
        conn.close()

    census = compute_plan_census(neb, res)
    return {
        "authority": "advisory",
        "plan_census": asdict(census),
        "capability_satisfaction": caps,
        "identity_claims_by_status": id_claims,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only advisory OR-02 + NX-05 verifier")
    parser.add_argument("--dsn", help="PostgreSQL DSN (read-only transaction)")
    parser.add_argument("--snapshot-json", help="Path to frozen OR-02 snapshot JSON")
    parser.add_argument("--plan-number", default="8261678")
    parser.add_argument("--replay-check", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    if args.dsn:
        out = load_live_census_from_dsn(args.dsn)
        print(json.dumps(out, sort_keys=True))
        return 0
    if not args.snapshot_json:
        parser.error("one of --dsn or --snapshot-json is required")

    with open(args.snapshot_json, encoding="utf-8") as fh:
        sd = json.load(fh)
    frame = ProofFrame(SPEC_OR02, "1", f"plan:{args.plan_number}", "2026-12-30T15:26:00+00:00", "2026-12-31T00:00:00+00:00", "intent_cli")
    snap = OR02Snapshot(
        nebula_plans=tuple(NebulaPlanRow(**x) for x in sd.get("nebula_plans", ())),
        resolution_plans=tuple(ResolutionPlanRow(**x) for x in sd.get("resolution_plans", ())),
        correspondences=tuple(PlanCorrespondence(**x) for x in sd.get("correspondences", ())),
        criteria=tuple(PlanCriterion(**x) for x in sd.get("criteria", ())),
        links=tuple(CriterionLink(**x) for x in sd.get("links", ())),
        work_requests=tuple(PlanWorkRequestRow(**x) for x in sd.get("work_requests", ())),
        claims=tuple(PlanClaimRow(**x) for x in sd.get("claims", ())),
        outcomes=tuple(PlanOutcomeRow(**x) for x in sd.get("outcomes", ())),
        attestations=tuple(AttestationRow(**{**x, "evidence": tuple(x.get("evidence", ()))}) for x in sd.get("attestations", ())),
        roles=tuple(RoleGrantRow(**x) for x in sd.get("roles", ())),
        identity_claims=tuple(IdentityClaimRow(**x) for x in sd.get("identity_claims", ())),
    )
    rep = evaluate_or02_plan(snap, frame, plan_number=args.plan_number)
    out = {
        "plan_number": rep.plan_number,
        "verdict": rep.solscript_verdict.value,
        "authority": rep.receipt.frame.authority,
        "status_mismatch": rep.status_mismatch,
        "criterion_failure": rep.criterion_failure,
        "key_differences": list(rep.key_differences),
        "read_set_digest": rep.receipt.read_set_digest,
    }
    if args.replay_check:
        rv = replay_frozen_or02_receipt(rep.receipt)
        out["replay_matches"] = rv.matches
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
