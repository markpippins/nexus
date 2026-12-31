"""Read-only advisory Competence-Question Slice 1 (CQ-01 & CQ-02).

Implements the first two testable operational competence questions recommended by
the Ontologist (Nebula 66b69264 / 3657dc87, Assembly Discussions c27993ae) on
top of ``solscript.evidence_gate``:

- **CQ-01 (Verification-Request Discharge):** For a specific
  ``verification_request`` in ``nebula.attestations``, distinguishes response
  linkage, bitemporal admissibility (``nebula.roles_history`` at
  ``recorded_on_dt``), origin independence (``independent_at_origin`` vs
  ``backfill_corroborated``), decision class (``pass`` vs ``adverse_review``),
  timely discharge, and separate release approval (``greenlight``).
- **CQ-02 (Specification-Governance Lineage):** Distinguishes Architect
  proposals (``nebula.architect_specs``), agenda snapshots
  (``nebula.specifications``), and governing specifications
  (``resolution.specification``); preserves many-to-many provenance; forbids
  title-based promotion; enforces directed ``Plan -> WorkRequest`` assignment
  without inferred inverse; and requires authorized alias acceptance.

Zero DDL, zero mutations, strictly advisory.
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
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

SPEC_CQ01 = "CQ-01"
SPEC_CQ02 = "CQ-02"

CQ01_PREDICATE: Tuple[Tuple[str, str, Any], ...] = (
    ("responseLinked", "=", 1),
    ("admissibleIndependent", ">", 0),
    ("independentAtOrigin", ">", 0),
    ("decisionPassed", "=", 1),
    ("adverseReview", "=", 0),
    ("timelyDischarge", "=", 1),
)

CQ02_PREDICATE: Tuple[Tuple[str, str, Any], ...] = (
    ("governingSpecResolved", "=", 1),
    ("lineageGrounded", "=", 1),
    ("missingBindingRef", "=", 0),
    ("refCoherent", "=", 1),
    ("directedPlanAssignment", "=", 1),
    ("aliasAuthorized", "=", 1),
)

AUTHORIZED_ALIAS_ROLES = frozenset({"architect", "planner", "operator", "ontologist"})
BACKFILL_APP_NAMES = frozenset({"psql", "backfill", "migration"})
_ADVERSE_MARKERS = re.compile(r"\b(fail|failed|failure|reject|rejected|block|blocked|adverse)\b", re.I)
_PASS_MARKERS = re.compile(r"\b(pass|passed|green|verified|ok|clean)\b", re.I)
_PROPOSAL_CODE_RE = re.compile(r"\b(NX|OR)-0[1-9]\b")

_DEFAULT_VALID_FROM = "0001-01-01T00:00:00+00:00"
_DEFAULT_RECORDED_AT = "1970-01-01T00:00:00+00:00"
_OPEN_UNTIL = "infinity"
_SENTINEL_OPEN_DT = datetime(9999, 12, 31, 0, 0, 0, tzinfo=timezone.utc)


def normalize_upper_bound(value: Any) -> str:
    """Normalize PostgreSQL open upper sentinels (including ``9999-12-31``) to ``infinity``."""
    if value is None:
        return _OPEN_UNTIL
    text = value.isoformat() if hasattr(value, "isoformat") else str(value).strip()
    if not text or text.lower() in ("infinity", "+infinity", "inf"):
        return _OPEN_UNTIL
    parsed = parse_iso_timestamp(text)
    if parsed is not None and parsed >= _SENTINEL_OPEN_DT:
        return _OPEN_UNTIL
    return text


def _iso(value: Any, *, open_if_none: bool = False) -> str:
    if value is None:
        return _OPEN_UNTIL if open_if_none else _DEFAULT_RECORDED_AT
    return normalize_upper_bound(value) if open_if_none else (value.isoformat() if hasattr(value, "isoformat") else str(value))


def _row_in_frame(frame: ProofFrame, row: Any) -> bool:
    return frame.is_valid_in_frame(
        getattr(row, "valid_from", _DEFAULT_VALID_FROM),
        normalize_upper_bound(getattr(row, "valid_until", _OPEN_UNTIL)),
        getattr(row, "recorded_on_dt", getattr(row, "recorded_at", _DEFAULT_RECORDED_AT)),
        normalize_upper_bound(getattr(row, "recorded_until_dt", getattr(row, "recorded_until", _OPEN_UNTIL))),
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


# ── CQ-01 Frozen Models ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class CQAttestationRow:
    attestation_id: str
    work_ref: str
    kind: str  # verification_request | attestation | greenlight
    requested_by: str
    attester_role: Optional[str] = None
    authority_role: Optional[str] = None
    evidence: Tuple[str, ...] = ()
    cites_id: Optional[str] = None
    session_id: Optional[str] = None
    agent_record_id: Optional[str] = None
    txid: str = ""
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = _OPEN_UNTIL
    decision_hint: Optional[str] = None  # pass | adverse_review | unknown


@dataclass(frozen=True)
class RoleHistoryRow:
    id: str
    name: str
    can_verify_work_requests: bool = False
    can_greenlight: bool = False
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: str = "9999-12-31T00:00:00+00:00"
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = "9999-12-31T00:00:00+00:00"


@dataclass(frozen=True)
class AuditTrailRow:
    id: str
    timestamp: str
    category: str
    audited_table: str
    operation: str
    txid: Optional[str] = None
    application_name: Optional[str] = None


@dataclass(frozen=True)
class SessionRow:
    id: str
    agent_role: str
    start_iso: str
    end_iso: Optional[str] = None


@dataclass(frozen=True)
class CQ01Snapshot:
    attestations: Tuple[CQAttestationRow, ...] = ()
    role_history: Tuple[RoleHistoryRow, ...] = ()
    audit_trail: Tuple[AuditTrailRow, ...] = ()
    sessions: Tuple[SessionRow, ...] = ()
    reader_error: Optional[str] = None


@dataclass(frozen=True)
class ReplyAudit:
    attestation_id: str
    attester_role: Optional[str]
    admissible: bool
    origin_class: str  # independent_at_origin | backfill_corroborated | excluded
    decision_class: str  # pass | adverse_review | unknown
    reason: str


@dataclass(frozen=True)
class CQ01Report:
    work_ref: str
    request_id: Optional[str]
    response_linked: bool
    admissible_count: int
    independent_at_origin_count: int
    admissible_corroborated: bool
    origin_class: str
    decision_class: str
    timely_discharge: str  # timely | late | UNDETERMINED
    release_approved: bool
    greenlight_id: Optional[str]
    release_reason: str
    reply_audits: Tuple[ReplyAudit, ...]
    attributes: Dict[str, Any]
    sql_verdict: Verdict
    solscript_verdict: Verdict
    receipt: ProofReceipt
    key_differences: Tuple[str, ...]


# ── CQ-02 Frozen Models ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class ArchitectSpecRow:
    id: str
    title: str
    requirement_id: str
    work_request_id: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: str = "9999-12-31T00:00:00+00:00"
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = "9999-12-31T00:00:00+00:00"


@dataclass(frozen=True)
class NebulaSpecificationRow:
    id: str
    agenda_id: str
    revision_number: int = 1
    revision_type: str = "snapshot"
    superseded_by: Optional[str] = None
    derived_from: Tuple[str, ...] = ()
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: str = "9999-12-31T00:00:00+00:00"
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = "9999-12-31T00:00:00+00:00"


@dataclass(frozen=True)
class ResolutionSpecificationRow:
    id: str
    agenda_id: str
    revision_number: int = 1
    revision_type: str = "governing"
    asset_id: Optional[str] = None
    requirement_id: Optional[str] = None
    superseded_by: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: str = _OPEN_UNTIL
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = _OPEN_UNTIL


@dataclass(frozen=True)
class SpecificationLineageEdge:
    specification_id: str
    derived_from_id: str


@dataclass(frozen=True)
class RequirementRow:
    id: str
    title: str
    status: str
    asset_id: Optional[str] = None
    conduit_plan_id: Optional[str] = None
    source_surface: str = "resolution"
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: str = _OPEN_UNTIL
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = _OPEN_UNTIL


@dataclass(frozen=True)
class BlueprintPlanRow:
    id: str
    plan_number: str
    title: str
    blueprint_status: str
    spec_ref: Optional[str] = None
    requirement_ref: Optional[str] = None
    specification_ids: Tuple[str, ...] = ()
    requirement_ids: Tuple[str, ...] = ()
    asset_id: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: str = _OPEN_UNTIL
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = _OPEN_UNTIL


@dataclass(frozen=True)
class ResolutionImplPlanRow:
    id: str
    plan_number: str
    title: str
    status: str
    specification_id: Optional[str] = None
    requirement_id: Optional[str] = None
    asset_id: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: str = _OPEN_UNTIL
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = _OPEN_UNTIL


@dataclass(frozen=True)
class GovernanceWorkRequestRow:
    id: str
    title: str
    business_status: str
    source_specification_id: Optional[str] = None
    source_requirement_id: Optional[str] = None
    plan_id: Optional[str] = None
    asset_id: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: str = _OPEN_UNTIL
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = _OPEN_UNTIL


@dataclass(frozen=True)
class DirectedPlanWorkAssignment:
    plan_id: str
    plan_number: str
    work_request_id: str
    assigned_by: Optional[str] = None
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: str = _OPEN_UNTIL
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = _OPEN_UNTIL


@dataclass(frozen=True)
class AliasAcceptanceRow:
    alias_id: str
    source_surface: str
    source_id: str
    target_surface: str
    target_id: str
    status: str  # open | resolved | rejected
    authorized_by: Optional[str] = None
    title_matched_only: bool = False
    valid_from: str = _DEFAULT_VALID_FROM
    valid_until: str = _OPEN_UNTIL
    recorded_on_dt: str = _DEFAULT_RECORDED_AT
    recorded_until_dt: str = _OPEN_UNTIL


@dataclass(frozen=True)
class CQ02Snapshot:
    architect_specs: Tuple[ArchitectSpecRow, ...] = ()
    nebula_specs: Tuple[NebulaSpecificationRow, ...] = ()
    resolution_specs: Tuple[ResolutionSpecificationRow, ...] = ()
    spec_lineage: Tuple[SpecificationLineageEdge, ...] = ()
    requirements: Tuple[RequirementRow, ...] = ()
    blueprints: Tuple[BlueprintPlanRow, ...] = ()
    resolution_plans: Tuple[ResolutionImplPlanRow, ...] = ()
    work_requests: Tuple[GovernanceWorkRequestRow, ...] = ()
    directed_assignments: Tuple[DirectedPlanWorkAssignment, ...] = ()
    aliases: Tuple[AliasAcceptanceRow, ...] = ()
    reader_error: Optional[str] = None


@dataclass(frozen=True)
class CQ02Report:
    plan_number: str
    governing_spec_ids: Tuple[str, ...]
    agenda_snapshot_ids: Tuple[str, ...]
    architect_proposal_ids: Tuple[str, ...]
    lineage_parent_ids: Tuple[str, ...]
    assigned_work_request_ids: Tuple[str, ...]
    title_only_proposal_codes: Tuple[str, ...]
    diagnostics: Tuple[str, ...]
    attributes: Dict[str, Any]
    sql_verdict: Verdict
    solscript_verdict: Verdict
    receipt: ProofReceipt
    key_differences: Tuple[str, ...]


@dataclass(frozen=True)
class CQReplayVerification:
    matches: bool
    first_verdict: Verdict
    second_verdict: Verdict
    read_set_digest: str
    reason: str


@dataclass(frozen=True)
class CQPerturbationReport:
    target_id: str
    invalidated_ids: Tuple[str, ...]
    unaffected_ids: Tuple[str, ...]


# ── CQ-01 Helpers & Evaluator ───────────────────────────────────────────────


def _role_capability_at(
    role_name: Optional[str],
    at_iso: str,
    cutoff_iso: str,
    role_history: Sequence[RoleHistoryRow],
    capability_field: str,
) -> bool:
    if not role_name:
        return False
    probe_frame = ProofFrame(SPEC_CQ01, "1", f"role:{role_name}", at_iso, cutoff_iso, "roles_history_lookup")
    for row in role_history:
        if row.name != role_name:
            continue
        if _row_in_frame(probe_frame, row):
            if bool(getattr(row, capability_field, False)):
                return True
    return False


def _classify_evidence_decision(att: CQAttestationRow) -> str:
    if att.decision_hint in ("pass", "adverse_review", "unknown"):
        return att.decision_hint
    joined = " ".join(att.evidence)
    has_adv = bool(_ADVERSE_MARKERS.search(joined))
    has_pass = bool(_PASS_MARKERS.search(joined))
    if has_adv and not has_pass:
        return "adverse_review"
    if has_pass and not has_adv:
        return "pass"
    return "unknown"


def _classify_origin(
    req: CQAttestationRow,
    att: CQAttestationRow,
    *,
    sessions: Sequence[SessionRow],
    audit_trail: Sequence[AuditTrailRow],
    backfill_skew_seconds: float,
) -> str:
    req_dt = parse_iso_timestamp(req.recorded_on_dt)
    att_dt = parse_iso_timestamp(att.recorded_on_dt)
    same_tx = bool(att.txid and req.txid and att.txid == req.txid)
    same_ts = (
        req_dt is not None
        and att_dt is not None
        and abs((att_dt - req_dt).total_seconds()) <= backfill_skew_seconds
    )
    has_session = bool(att.session_id and att.session_id.strip())
    if not has_session and att_dt is not None:
        for sess in sessions:
            if sess.agent_role != att.attester_role:
                continue
            s_start = parse_iso_timestamp(sess.start_iso)
            s_end = None if sess.end_iso is None else parse_iso_timestamp(normalize_upper_bound(sess.end_iso))
            if s_start is not None and s_start <= att_dt and (s_end is None or att_dt <= s_end):
                has_session = True
                break
    audit_backfill = any(
        a.txid is not None
        and att.txid
        and str(a.txid) == str(att.txid)
        and (a.application_name or "").strip().lower() in BACKFILL_APP_NAMES
        for a in audit_trail
    )
    if (same_tx or same_ts or audit_backfill) and not has_session:
        return "backfill_corroborated"
    return "independent_at_origin"


def _snapshot_cq01_dict(snapshot: CQ01Snapshot) -> Dict[str, Any]:
    return {
        "attestations": [asdict(a) for a in snapshot.attestations],
        "role_history": [asdict(r) for r in snapshot.role_history],
        "audit_trail": [asdict(t) for t in snapshot.audit_trail],
        "sessions": [asdict(s) for s in snapshot.sessions],
        "reader_error": snapshot.reader_error,
    }


def _snapshot_cq01_from_dict(data: Dict[str, Any]) -> CQ01Snapshot:
    return CQ01Snapshot(
        attestations=tuple(
            CQAttestationRow(**{**a, "evidence": tuple(a.get("evidence", ()))})
            for a in data.get("attestations", ())
        ),
        role_history=tuple(RoleHistoryRow(**r) for r in data.get("role_history", ())),
        audit_trail=tuple(AuditTrailRow(**t) for t in data.get("audit_trail", ())),
        sessions=tuple(SessionRow(**s) for s in data.get("sessions", ())),
        reader_error=data.get("reader_error"),
    )


def evaluate_cq01_discharge(
    snapshot: CQ01Snapshot,
    frame: ProofFrame,
    *,
    work_ref: str,
    deadline: Optional[str] = None,
    backfill_skew_seconds: float = 5.0,
) -> CQ01Report:
    """Evaluate CQ-01 verification-request discharge for ``work_ref`` under ``frame``."""
    cq_frame = ProofFrame(
        spec_key=SPEC_CQ01,
        spec_revision=frame.spec_revision,
        subject_id=f"verification_request:{work_ref}",
        valid_at=frame.valid_at,
        recorded_cutoff=frame.recorded_cutoff,
        observer=frame.observer,
        authority="advisory",
        policy_version=frame.policy_version,
        source_ids=frame.source_ids,
        representation_ids=frame.representation_ids,
    )
    # Scope frozen snapshot to this work_ref so perturbation of another work_ref leaves digest identical
    scoped_atts = tuple(a for a in snapshot.attestations if a.work_ref == work_ref)
    scoped_txids = {a.txid for a in scoped_atts if a.txid}
    scoped_snapshot = CQ01Snapshot(
        attestations=scoped_atts,
        role_history=snapshot.role_history,
        audit_trail=tuple(t for t in snapshot.audit_trail if t.txid in scoped_txids),
        sessions=snapshot.sessions,
        reader_error=snapshot.reader_error,
    )
    frozen = {
        "kind": SPEC_CQ01,
        "frame": asdict(cq_frame),
        "work_ref": work_ref,
        "deadline": deadline,
        "backfill_skew_seconds": backfill_skew_seconds,
        "snapshot": _snapshot_cq01_dict(scoped_snapshot),
    }

    if snapshot.reader_error:
        rec = evaluate_evidence_gate(ResolutionInterpreter(), None, cq_frame, reader_error=snapshot.reader_error, frozen_inputs=frozen)
        return CQ01Report(work_ref, None, False, 0, 0, False, "excluded", "unknown", "UNDETERMINED", False, None, "reader_error", (), {}, Verdict.EVALUATION_FAILURE, rec.verdict, rec, ())

    cutoff_dt = parse_iso_timestamp(cq_frame.recorded_cutoff)
    open_atts: List[CQAttestationRow] = []
    excluded: List[str] = []
    for att in scoped_snapshot.attestations:
        rec_on = parse_iso_timestamp(att.recorded_on_dt)
        rec_until_str = normalize_upper_bound(att.recorded_until_dt)
        rec_until = None if rec_until_str == _OPEN_UNTIL else parse_iso_timestamp(rec_until_str)
        if cutoff_dt is None or rec_on is None or rec_on > cutoff_dt:
            excluded.append(f"hindsight_or_unparseable:{att.attestation_id}")
            continue
        if rec_until is not None and rec_until <= cutoff_dt:
            excluded.append(f"superseded:{att.attestation_id}")
            continue
        open_atts.append(att)

    by_id = {a.attestation_id: a for a in open_atts}
    roots = [a for a in open_atts if a.kind == "verification_request"]
    conflicts: List[str] = []
    if len(roots) > 1 and len({r.requested_by for r in roots}) > 1:
        conflicts.append(f"conflicting_verification_requests:{work_ref}")
    if not roots or conflicts:
        verdict = Verdict.CONFLICTING if conflicts else Verdict.UNDETERMINED
        pop = PopulationWitness(len(open_atts), (), tuple(excluded), (f"missing_verification_request:{work_ref}",) if not roots else (), len(roots) > 0)
        rec = evaluate_evidence_gate(ResolutionInterpreter(), None, cq_frame, population=pop, authoritative_conflicts=conflicts, frozen_inputs=frozen)
        return CQ01Report(work_ref, None, False, 0, 0, False, "excluded", "unknown", "UNDETERMINED", False, None, "no_verification_request", (), {}, verdict, rec.verdict, rec, ())

    req = roots[0]
    req_dt = parse_iso_timestamp(req.recorded_on_dt)
    refs = [SourceRecordRef("nebula.attestations", req.attestation_id, req.recorded_on_dt, stable_digest(asdict(req)))]

    linked_atts: List[CQAttestationRow] = []
    reply_audits: List[ReplyAudit] = []
    admissible_atts: List[Tuple[CQAttestationRow, str, str]] = []  # (att, origin_class, decision_class)

    for att in open_atts:
        if att.kind != "attestation":
            continue
        if att.cites_id is not None:
            cited = by_id.get(att.cites_id)
            if cited is None or cited.kind != "verification_request" or cited.work_ref != req.work_ref:
                excluded.append(f"invalid_citation_target:{att.attestation_id}")
                reply_audits.append(ReplyAudit(att.attestation_id, att.attester_role, False, "excluded", "unknown", "invalid_citation_target"))
                continue
        att_dt = parse_iso_timestamp(att.recorded_on_dt)
        if req_dt is not None and att_dt is not None and att_dt < req_dt:
            excluded.append(f"predates_trigger:{att.attestation_id}")
            reply_audits.append(ReplyAudit(att.attestation_id, att.attester_role, False, "excluded", "unknown", "predates_trigger"))
            continue

        linked_atts.append(att)
        refs.append(SourceRecordRef("nebula.attestations", att.attestation_id, att.recorded_on_dt, stable_digest(asdict(att))))

        if not att.attester_role or att.attester_role == req.requested_by or att.attester_role == att.requested_by:
            excluded.append(f"self_attestation:{att.attestation_id}")
            reply_audits.append(ReplyAudit(att.attestation_id, att.attester_role, False, "excluded", "unknown", "self_attestation"))
            continue
        if not att.evidence or any(not str(e).strip() for e in att.evidence):
            excluded.append(f"empty_evidence:{att.attestation_id}")
            reply_audits.append(ReplyAudit(att.attestation_id, att.attester_role, False, "excluded", "unknown", "empty_evidence"))
            continue
        if not _role_capability_at(att.attester_role, att.recorded_on_dt, cq_frame.recorded_cutoff, scoped_snapshot.role_history, "can_verify_work_requests"):
            excluded.append(f"lacked_capability_at_attestation_time:{att.attestation_id}")
            reply_audits.append(ReplyAudit(att.attestation_id, att.attester_role, False, "excluded", "unknown", "lacked_capability_at_attestation_time"))
            continue

        origin = _classify_origin(req, att, sessions=scoped_snapshot.sessions, audit_trail=scoped_snapshot.audit_trail, backfill_skew_seconds=backfill_skew_seconds)
        decision = _classify_evidence_decision(att)
        admissible_atts.append((att, origin, decision))
        reply_audits.append(ReplyAudit(att.attestation_id, att.attester_role, True, origin, decision, f"admissible_{origin}"))

    response_linked = len(linked_atts) > 0
    admissible_count = len(admissible_atts)
    indep_origin_count = sum(1 for _, orig, _ in admissible_atts if orig == "independent_at_origin")
    admissible_corroborated = admissible_count > 0

    if indep_origin_count > 0:
        overall_origin = "independent_at_origin"
    elif admissible_count > 0:
        overall_origin = "backfill_corroborated"
    else:
        overall_origin = "excluded"

    decisions = {dec for _, _, dec in admissible_atts}
    if "pass" in decisions and "adverse_review" in decisions:
        conflicts.append(f"conflicting_attestation_decisions:{work_ref}")
        decision_class = "conflicting"
    elif "adverse_review" in decisions:
        decision_class = "adverse_review"
    elif "pass" in decisions:
        decision_class = "pass"
    else:
        decision_class = "unknown"

    # Stage (d): Timely discharge
    deadline_dt = parse_iso_timestamp(deadline) if deadline is not None else None
    passing_atts = [att for att, _, dec in admissible_atts if dec == "pass"]
    if deadline_dt is None or not passing_atts:
        timely_discharge = "UNDETERMINED"
        timely_flag: Optional[int] = None
    else:
        earliest_pass_dt = min(parse_iso_timestamp(a.recorded_on_dt) for a in passing_atts if parse_iso_timestamp(a.recorded_on_dt) is not None)
        if earliest_pass_dt <= deadline_dt:
            timely_discharge = "timely"
            timely_flag = 1
        else:
            timely_discharge = "late"
            timely_flag = 0

    # Stage (e): Separate release approval (greenlight citing open passing admissible attestation)
    passing_ids = {a.attestation_id for a in passing_atts}
    release_approved = False
    greenlight_id: Optional[str] = None
    release_reason = "no_greenlight"
    for gl in open_atts:
        if gl.kind != "greenlight":
            continue
        if gl.cites_id not in passing_ids:
            release_reason = "greenlight_does_not_cite_passing_attestation"
            continue
        if not _role_capability_at(gl.authority_role, gl.recorded_on_dt, cq_frame.recorded_cutoff, scoped_snapshot.role_history, "can_greenlight"):
            release_reason = "authority_lacks_can_greenlight"
            continue
        release_approved = True
        greenlight_id = gl.attestation_id
        release_reason = "greenlight_verified"
        refs.append(SourceRecordRef("nebula.attestations", gl.attestation_id, gl.recorded_on_dt, stable_digest(asdict(gl))))
        break

    attrs = {
        "responseLinked": 1 if response_linked else 0,
        "admissibleIndependent": admissible_count,
        "independentAtOrigin": indep_origin_count,
        "decisionPassed": 1 if decision_class == "pass" else (0 if decision_class == "adverse_review" else None),
        "adverseReview": 1 if decision_class == "adverse_review" else 0,
        "timelyDischarge": timely_flag,
    }

    # Withhold (UNDETERMINED) when missing linkage/admissibility/origin-independence/deadline/unknown decision,
    # unless a decisive adverse review or missed deadline refutes discharge.
    decisive_refute = (decision_class == "adverse_review") or (timely_flag == 0)
    undetermined_gate = (not conflicts) and (not decisive_refute) and (
        not response_linked or admissible_count == 0 or indep_origin_count == 0 or decision_class == "unknown" or timely_flag is None
    )

    unresolved: List[str] = []
    if not response_linked:
        unresolved.append("no_linked_attestation")
    elif admissible_count == 0:
        unresolved.append("no_admissible_attestation")
    elif indep_origin_count == 0:
        unresolved.append("backfill_corroborated_only")
    if timely_flag is None and not decisive_refute:
        unresolved.append("deadline_undetermined")

    pop = PopulationWitness(
        total_observed=len(open_atts),
        included_ids=tuple(a.attestation_id for a, _, _ in admissible_atts) or (req.attestation_id,),
        excluded_ids=tuple(excluded),
        unresolved_ids=tuple(unresolved),
        scope_complete=len(unresolved) == 0,
    )
    sql_verdict = _eval_predicate_sql(CQ01_PREDICATE, attrs, conflicts=conflicts, frame=cq_frame, undetermined_override=undetermined_gate)

    interp = ResolutionInterpreter()
    if conflicts:
        receipt = evaluate_evidence_gate(interp, None, cq_frame, population=pop, source_refs=refs, authoritative_conflicts=conflicts, frozen_inputs=frozen)
    elif undetermined_gate:
        receipt = evaluate_evidence_gate(interp, None, cq_frame, population=pop, source_refs=refs, frozen_inputs=frozen)
    else:
        prop = build_conjunction_proposition(interp, concept_name="VerificationRequestDischarge", subject_id=cq_frame.subject_id, attributes=attrs, predicate_triples=CQ01_PREDICATE)
        receipt = evaluate_evidence_gate(interp, prop, cq_frame, population=pop, source_refs=refs, frozen_inputs=frozen)

    diffs = (f"{work_ref}:{sql_verdict.value}!={receipt.verdict.value}",) if sql_verdict != receipt.verdict else ()
    return CQ01Report(
        work_ref=work_ref,
        request_id=req.attestation_id,
        response_linked=response_linked,
        admissible_count=admissible_count,
        independent_at_origin_count=indep_origin_count,
        admissible_corroborated=admissible_corroborated,
        origin_class=overall_origin,
        decision_class=decision_class,
        timely_discharge=timely_discharge,
        release_approved=release_approved,
        greenlight_id=greenlight_id,
        release_reason=release_reason,
        reply_audits=tuple(reply_audits),
        attributes=attrs,
        sql_verdict=sql_verdict,
        solscript_verdict=receipt.verdict,
        receipt=receipt,
        key_differences=diffs,
    )


# ── CQ-02 Helpers & Evaluator ───────────────────────────────────────────────


def _snapshot_cq02_dict(snapshot: CQ02Snapshot) -> Dict[str, Any]:
    return {
        "architect_specs": [asdict(x) for x in snapshot.architect_specs],
        "nebula_specs": [asdict(x) for x in snapshot.nebula_specs],
        "resolution_specs": [asdict(x) for x in snapshot.resolution_specs],
        "spec_lineage": [asdict(x) for x in snapshot.spec_lineage],
        "requirements": [asdict(x) for x in snapshot.requirements],
        "blueprints": [asdict(x) for x in snapshot.blueprints],
        "resolution_plans": [asdict(x) for x in snapshot.resolution_plans],
        "work_requests": [asdict(x) for x in snapshot.work_requests],
        "directed_assignments": [asdict(x) for x in snapshot.directed_assignments],
        "aliases": [asdict(x) for x in snapshot.aliases],
        "reader_error": snapshot.reader_error,
    }


def _snapshot_cq02_from_dict(data: Dict[str, Any]) -> CQ02Snapshot:
    return CQ02Snapshot(
        architect_specs=tuple(ArchitectSpecRow(**x) for x in data.get("architect_specs", ())),
        nebula_specs=tuple(NebulaSpecificationRow(**{**x, "derived_from": tuple(x.get("derived_from", ()))}) for x in data.get("nebula_specs", ())),
        resolution_specs=tuple(ResolutionSpecificationRow(**x) for x in data.get("resolution_specs", ())),
        spec_lineage=tuple(SpecificationLineageEdge(**x) for x in data.get("spec_lineage", ())),
        requirements=tuple(RequirementRow(**x) for x in data.get("requirements", ())),
        blueprints=tuple(
            BlueprintPlanRow(**{**x, "specification_ids": tuple(x.get("specification_ids", ())), "requirement_ids": tuple(x.get("requirement_ids", ()))})
            for x in data.get("blueprints", ())
        ),
        resolution_plans=tuple(ResolutionImplPlanRow(**x) for x in data.get("resolution_plans", ())),
        work_requests=tuple(GovernanceWorkRequestRow(**x) for x in data.get("work_requests", ())),
        directed_assignments=tuple(DirectedPlanWorkAssignment(**x) for x in data.get("directed_assignments", ())),
        aliases=tuple(AliasAcceptanceRow(**x) for x in data.get("aliases", ())),
        reader_error=data.get("reader_error"),
    )


def evaluate_cq02_governance(
    snapshot: CQ02Snapshot,
    frame: ProofFrame,
    *,
    plan_number: str,
) -> CQ02Report:
    """Evaluate CQ-02 specification-governance lineage for ``plan_number`` under ``frame``."""
    cq_frame = ProofFrame(
        spec_key=SPEC_CQ02,
        spec_revision=frame.spec_revision,
        subject_id=f"spec_governance:{plan_number}",
        valid_at=frame.valid_at,
        recorded_cutoff=frame.recorded_cutoff,
        observer=frame.observer,
        authority="advisory",
        policy_version=frame.policy_version,
        source_ids=frame.source_ids,
        representation_ids=frame.representation_ids,
    )
    # Scope blueprints/resolution_plans/directed_assignments to this plan_number for clean selective perturbation
    scoped_bps = tuple(b for b in snapshot.blueprints if b.plan_number == plan_number)
    scoped_rps = tuple(p for p in snapshot.resolution_plans if p.plan_number == plan_number)
    scoped_assigns = tuple(d for d in snapshot.directed_assignments if d.plan_number == plan_number)
    scoped_snapshot = CQ02Snapshot(
        architect_specs=snapshot.architect_specs,
        nebula_specs=snapshot.nebula_specs,
        resolution_specs=snapshot.resolution_specs,
        spec_lineage=snapshot.spec_lineage,
        requirements=snapshot.requirements,
        blueprints=scoped_bps,
        resolution_plans=scoped_rps,
        work_requests=snapshot.work_requests,
        directed_assignments=scoped_assigns,
        aliases=snapshot.aliases,
        reader_error=snapshot.reader_error,
    )
    frozen = {
        "kind": SPEC_CQ02,
        "frame": asdict(cq_frame),
        "plan_number": plan_number,
        "snapshot": _snapshot_cq02_dict(scoped_snapshot),
    }

    if snapshot.reader_error:
        rec = evaluate_evidence_gate(ResolutionInterpreter(), None, cq_frame, reader_error=snapshot.reader_error, frozen_inputs=frozen)
        return CQ02Report(plan_number, (), (), (), (), (), (), ("reader_error",), {}, Verdict.EVALUATION_FAILURE, rec.verdict, rec, ())

    valid_arch = {s.id: s for s in scoped_snapshot.architect_specs if _row_in_frame(cq_frame, s)}
    valid_neb_specs = {s.id: s for s in scoped_snapshot.nebula_specs if _row_in_frame(cq_frame, s)}
    valid_res_specs = {s.id: s for s in scoped_snapshot.resolution_specs if _row_in_frame(cq_frame, s)}
    valid_reqs = {r.id: r for r in scoped_snapshot.requirements if _row_in_frame(cq_frame, r)}
    valid_bps = [b for b in scoped_snapshot.blueprints if _row_in_frame(cq_frame, b)]
    valid_rps = [p for p in scoped_snapshot.resolution_plans if _row_in_frame(cq_frame, p)]
    valid_wrs = {w.id: w for w in scoped_snapshot.work_requests if _row_in_frame(cq_frame, w)}
    valid_assigns = [d for d in scoped_snapshot.directed_assignments if _row_in_frame(cq_frame, d)]
    valid_aliases = [a for a in scoped_snapshot.aliases if _row_in_frame(cq_frame, a)]

    bp = valid_bps[0] if valid_bps else None
    rp = valid_rps[0] if valid_rps else None
    if bp is None and rp is None:
        pop = PopulationWitness(0, (), (), (f"missing_plan:{plan_number}",), False)
        rec = evaluate_evidence_gate(ResolutionInterpreter(), None, cq_frame, population=pop, frozen_inputs=frozen)
        return CQ02Report(plan_number, (), (), (), (), (), (), ("missing_plan",), {}, Verdict.UNDETERMINED, rec.verdict, rec, ())

    diagnostics: List[str] = []
    conflicts: List[str] = []

    title_text = (bp.title if bp else "") + " " + (rp.title if rp else "")
    title_codes = tuple(sorted(set(m.group(0) for m in _PROPOSAL_CODE_RE.finditer(title_text))))

    # Collect explicit blueprint + resolution_plan UUID refs (never infer from title!)
    named_spec_ids: List[str] = []
    named_req_ids: List[str] = []
    if bp is not None:
        if bp.spec_ref:
            named_spec_ids.append(bp.spec_ref)
        named_spec_ids.extend(bp.specification_ids)
        if bp.requirement_ref:
            named_req_ids.append(bp.requirement_ref)
        named_req_ids.extend(bp.requirement_ids)
    if rp is not None:
        if rp.specification_id:
            named_spec_ids.append(rp.specification_id)
        if rp.requirement_id:
            named_req_ids.append(rp.requirement_id)

    named_spec_ids = list(dict.fromkeys(named_spec_ids))
    named_req_ids = list(dict.fromkeys(named_req_ids))

    # Coherence checks mirroring resolveBlueprintRefs
    ref_coherent = 1
    if bp is not None:
        if bp.spec_ref and bp.specification_ids and bp.spec_ref not in bp.specification_ids:
            ref_coherent = 0
            diagnostics.append("incoherent_blueprint_refs:spec_ref_not_in_specification_ids")
        if bp.requirement_ref and bp.requirement_ids and bp.requirement_ref not in bp.requirement_ids:
            ref_coherent = 0
            diagnostics.append("incoherent_blueprint_refs:requirement_ref_not_in_requirement_ids")

    for sid in named_spec_ids:
        if sid in valid_reqs:
            ref_coherent = 0
            diagnostics.append(f"wrong_entity_type:requirement_in_spec_refs:{sid}")
    for rid in named_req_ids:
        if rid in valid_res_specs or rid in valid_neb_specs:
            ref_coherent = 0
            diagnostics.append(f"wrong_entity_type:spec_in_requirement_refs:{rid}")

    # Missing binding ref (e.g., #8261685-#8261689 with title-only proposal codes)
    missing_binding_ref = 1 if (not named_spec_ids and not named_req_ids) else 0
    if missing_binding_ref:
        diagnostics.append("missing_binding_ref")

    # Resolve 3-way specification split + authorized aliases
    governing_ids: List[str] = []
    agenda_ids: List[str] = []
    proposal_ids: List[str] = []
    alias_authorized = 1

    # Check alias conflicts & authorization
    aliases_by_source: Dict[str, List[AliasAcceptanceRow]] = {}
    for al in valid_aliases:
        aliases_by_source.setdefault(al.source_id, []).append(al)

    for sid in named_spec_ids:
        if sid in valid_res_specs:
            governing_ids.append(sid)
        elif sid in valid_neb_specs:
            agenda_ids.append(sid)
            cand_aliases = aliases_by_source.get(sid, [])
            resolved_auth = [
                a
                for a in cand_aliases
                if a.status == "resolved"
                and not a.title_matched_only
                and a.authorized_by in AUTHORIZED_ALIAS_ROLES
                and a.target_id in valid_res_specs
            ]
            if len({a.target_id for a in resolved_auth}) > 1:
                conflicts.append(f"conflicting_aliases:{sid}")
            elif len(resolved_auth) == 1:
                governing_ids.append(resolved_auth[0].target_id)
            else:
                alias_authorized = 0
                diagnostics.append(f"alias_not_authorized:{sid}")
        elif sid in valid_arch:
            proposal_ids.append(sid)
            diagnostics.append(f"architect_proposal_not_governing:{sid}")
        else:
            diagnostics.append(f"unresolved_spec_ref:{sid}")

    # Check any plan-level aliases (e.g., unauthorized/conflicting plan aliases)
    if bp is not None and bp.id in aliases_by_source:
        plan_aliases = aliases_by_source[bp.id]
        resolved_plan = [a for a in plan_aliases if a.status == "resolved" and not a.title_matched_only and a.authorized_by in AUTHORIZED_ALIAS_ROLES]
        if len({a.target_id for a in resolved_plan}) > 1:
            conflicts.append(f"conflicting_plan_aliases:{bp.id}")
        elif not resolved_plan:
            alias_authorized = 0
            diagnostics.append(f"alias_not_authorized:{bp.id}")

    governing_ids = list(dict.fromkeys(governing_ids))
    # Verify every governing spec's requirement_id is within blueprint's named requirement set when both exist
    if named_req_ids:
        named_req_set = set(named_req_ids)
        for gid in governing_ids:
            g_req_id = valid_res_specs[gid].requirement_id
            if g_req_id is not None and g_req_id not in named_req_set:
                ref_coherent = 0
                diagnostics.append(f"specification_outside_blueprint:{gid}")

    # Many-to-many lineage parents via resolution.specification_lineage
    lineage_parents = sorted({e.derived_from_id for e in scoped_snapshot.spec_lineage if e.specification_id in governing_ids})
    lineage_grounded = 1 if (governing_ids and (len(lineage_parents) > 0 or all(valid_res_specs[g].revision_number == 1 for g in governing_ids))) else 0

    # Directed Plan -> WorkRequest assignment WITHOUT inferred inverse from WR.source_specification_id
    assigned_wr_ids: List[str] = []
    for da in valid_assigns:
        if da.work_request_id in valid_wrs:
            assigned_wr_ids.append(da.work_request_id)
    if rp is not None:
        for wr in valid_wrs.values():
            if wr.plan_id == rp.plan_number and wr.id not in assigned_wr_ids:
                assigned_wr_ids.append(wr.id)
    directed_assignment = 1 if len(assigned_wr_ids) > 0 else 0
    if not directed_assignment:
        # Explicitly check if a WR points at our governing spec via source_specification_id without Plan -> WR link
        if any(wr.source_specification_id in governing_ids for wr in valid_wrs.values()):
            diagnostics.append("no_inferred_inverse_from_wr")
        else:
            diagnostics.append("unlinked_work_request")

    attrs = {
        "governingSpecResolved": 1 if len(governing_ids) > 0 else 0,
        "lineageGrounded": lineage_grounded,
        "missingBindingRef": missing_binding_ref,
        "refCoherent": ref_coherent,
        "directedPlanAssignment": directed_assignment,
        "aliasAuthorized": alias_authorized,
    }

    # Distinguish decisive coherence failure (REFUTED) from missing/unlinked/unauthorized governance (UNDETERMINED)
    decisive_refute = ref_coherent == 0
    undetermined_gate = (not conflicts) and (not decisive_refute) and (
        attrs["governingSpecResolved"] == 0
        or attrs["missingBindingRef"] == 1
        or attrs["directedPlanAssignment"] == 0
        or attrs["aliasAuthorized"] == 0
        or attrs["lineageGrounded"] == 0
    )

    pop = PopulationWitness(
        total_observed=max(1, len(named_spec_ids) + len(named_req_ids) + len(assigned_wr_ids)),
        included_ids=tuple(governing_ids + assigned_wr_ids) or (f"plan:{plan_number}",),
        excluded_ids=tuple(f"architect_proposal:{p}" for p in proposal_ids),
        unresolved_ids=tuple(diagnostics) if undetermined_gate else (),
        scope_complete=not undetermined_gate,
    )
    sql_verdict = _eval_predicate_sql(CQ02_PREDICATE, attrs, conflicts=conflicts, frame=cq_frame, undetermined_override=undetermined_gate)

    interp = ResolutionInterpreter()
    if conflicts:
        receipt = evaluate_evidence_gate(interp, None, cq_frame, population=pop, authoritative_conflicts=conflicts, frozen_inputs=frozen)
    elif undetermined_gate:
        receipt = evaluate_evidence_gate(interp, None, cq_frame, population=pop, frozen_inputs=frozen)
    else:
        prop = build_conjunction_proposition(interp, concept_name="SpecificationGovernance", subject_id=cq_frame.subject_id, attributes=attrs, predicate_triples=CQ02_PREDICATE)
        receipt = evaluate_evidence_gate(interp, prop, cq_frame, population=pop, frozen_inputs=frozen)

    diffs = (f"{plan_number}:{sql_verdict.value}!={receipt.verdict.value}",) if sql_verdict != receipt.verdict else ()
    return CQ02Report(
        plan_number=plan_number,
        governing_spec_ids=tuple(governing_ids),
        agenda_snapshot_ids=tuple(agenda_ids),
        architect_proposal_ids=tuple(proposal_ids),
        lineage_parent_ids=tuple(lineage_parents),
        assigned_work_request_ids=tuple(assigned_wr_ids),
        title_only_proposal_codes=title_codes,
        diagnostics=tuple(diagnostics),
        attributes=attrs,
        sql_verdict=sql_verdict,
        solscript_verdict=receipt.verdict,
        receipt=receipt,
        key_differences=diffs,
    )


# ── Replay & Selective Perturbation ─────────────────────────────────────────


def _frame_from_dict(data: Dict[str, Any]) -> ProofFrame:
    d = dict(data)
    d["source_ids"] = tuple(d.get("source_ids", ()))
    d["representation_ids"] = tuple(d.get("representation_ids", ()))
    return ProofFrame(**d)


def replay_frozen_cq01_receipt(receipt: ProofReceipt) -> CQReplayVerification:
    frozen = receipt.frozen_inputs or {}
    frame = _frame_from_dict(frozen["frame"])
    snap = _snapshot_cq01_from_dict(frozen["snapshot"])
    r1 = evaluate_cq01_discharge(snap, frame, work_ref=frozen["work_ref"], deadline=frozen.get("deadline"), backfill_skew_seconds=float(frozen.get("backfill_skew_seconds", 5.0)))
    r2 = evaluate_cq01_discharge(snap, frame, work_ref=frozen["work_ref"], deadline=frozen.get("deadline"), backfill_skew_seconds=float(frozen.get("backfill_skew_seconds", 5.0)))
    ok = r1.solscript_verdict == r2.solscript_verdict and r1.receipt.read_set_digest == r2.receipt.read_set_digest == receipt.read_set_digest and not r1.key_differences
    return CQReplayVerification(ok, r1.solscript_verdict, r2.solscript_verdict, r1.receipt.read_set_digest, "deterministic_double_replay_matched" if ok else "replay_mismatch")


def replay_frozen_cq02_receipt(receipt: ProofReceipt) -> CQReplayVerification:
    frozen = receipt.frozen_inputs or {}
    frame = _frame_from_dict(frozen["frame"])
    snap = _snapshot_cq02_from_dict(frozen["snapshot"])
    r1 = evaluate_cq02_governance(snap, frame, plan_number=frozen["plan_number"])
    r2 = evaluate_cq02_governance(snap, frame, plan_number=frozen["plan_number"])
    ok = r1.solscript_verdict == r2.solscript_verdict and r1.receipt.read_set_digest == r2.receipt.read_set_digest == receipt.read_set_digest and not r1.key_differences
    return CQReplayVerification(ok, r1.solscript_verdict, r2.solscript_verdict, r1.receipt.read_set_digest, "deterministic_double_replay_matched" if ok else "replay_mismatch")


def perturb_cq01_work_refs(
    snapshot: CQ01Snapshot,
    frame: ProofFrame,
    work_refs: Sequence[str],
    target_work_ref: str,
    mutator: Callable[[CQ01Snapshot], CQ01Snapshot],
    *,
    deadline: Optional[str] = None,
) -> CQPerturbationReport:
    before = {wr: evaluate_cq01_discharge(snapshot, frame, work_ref=wr, deadline=deadline) for wr in work_refs}
    mutated = mutator(snapshot)
    after = {wr: evaluate_cq01_discharge(mutated, frame, work_ref=wr, deadline=deadline) for wr in work_refs}
    inv = tuple(wr for wr in work_refs if before[wr].solscript_verdict != after[wr].solscript_verdict or before[wr].receipt.read_set_digest != after[wr].receipt.read_set_digest)
    unaff = tuple(wr for wr in work_refs if wr not in inv)
    return CQPerturbationReport(target_work_ref, inv, unaff)


def perturb_cq02_plans(
    snapshot: CQ02Snapshot,
    frame: ProofFrame,
    plan_numbers: Sequence[str],
    target_plan_number: str,
    mutator: Callable[[CQ02Snapshot], CQ02Snapshot],
) -> CQPerturbationReport:
    before = {pn: evaluate_cq02_governance(snapshot, frame, plan_number=pn) for pn in plan_numbers}
    mutated = mutator(snapshot)
    after = {pn: evaluate_cq02_governance(mutated, frame, plan_number=pn) for pn in plan_numbers}
    inv = tuple(pn for pn in plan_numbers if before[pn].solscript_verdict != after[pn].solscript_verdict or before[pn].receipt.read_set_digest != after[pn].receipt.read_set_digest)
    unaff = tuple(pn for pn in plan_numbers if pn not in inv)
    return CQPerturbationReport(target_plan_number, inv, unaff)


# ── Read-Only PostgreSQL Loaders & CLI ──────────────────────────────────────


def load_live_cq01_snapshot_from_dsn(dsn: str) -> CQ01Snapshot:
    """Load CQ-01 attestation, bitemporal roles_history, and audit trail in READ ONLY mode."""
    try:
        import psycopg2
    except ImportError as exc:
        raise RuntimeError("psycopg2 is required to load live CQ-01 snapshots") from exc

    conn = psycopg2.connect(dsn)
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(
                """
                SELECT attestation_id::text, work_ref, kind, requested_by, attester_role,
                       authority_role, evidence, cites_id::text, session_id, agent_record_id::text,
                       COALESCE(txid, ''), recorded_on_dt, recorded_until_dt
                FROM nebula.attestations
                ORDER BY recorded_on_dt, attestation_id
                """
            )
            atts = tuple(
                CQAttestationRow(
                    attestation_id=r[0],
                    work_ref=r[1],
                    kind=r[2],
                    requested_by=r[3],
                    attester_role=r[4],
                    authority_role=r[5],
                    evidence=tuple(str(x) for x in (r[6] or [])),
                    cites_id=r[7],
                    session_id=r[8],
                    agent_record_id=r[9],
                    txid=str(r[10] or ""),
                    recorded_on_dt=_iso(r[11]),
                    recorded_until_dt=_iso(r[12], open_if_none=True),
                )
                for r in cur.fetchall()
            )
            cur.execute(
                """
                SELECT id::text, name, COALESCE(can_verify_work_requests, false),
                       COALESCE(can_greenlight, false), valid_from, valid_until,
                       recorded_on_dt, recorded_until_dt
                FROM nebula.roles_history
                ORDER BY name, valid_from
                """
            )
            roles = tuple(
                RoleHistoryRow(
                    id=r[0],
                    name=r[1],
                    can_verify_work_requests=bool(r[2]),
                    can_greenlight=bool(r[3]),
                    valid_from=_iso(r[4]),
                    valid_until=_iso(r[5], open_if_none=True),
                    recorded_on_dt=_iso(r[6]),
                    recorded_until_dt=_iso(r[7], open_if_none=True),
                )
                for r in cur.fetchall()
            )
            cur.execute(
                """
                SELECT id::text, "timestamp", category, audited_table, operation,
                       txid::text, application_name
                FROM tackle.audit_trail
                WHERE audited_table LIKE '%attestations%'
                ORDER BY "timestamp"
                """
            )
            audits = tuple(AuditTrailRow(r[0], _iso(r[1]), r[2] or "", r[3] or "", r[4] or "", r[5], r[6]) for r in cur.fetchall())
            conn.rollback()
    finally:
        conn.close()
    return CQ01Snapshot(attestations=atts, role_history=roles, audit_trail=audits)


def load_live_cq02_snapshot_from_dsn(dsn: str) -> CQ02Snapshot:
    """Load CQ-02 specification/plan/WorkRequest governance graph in READ ONLY mode."""
    try:
        import psycopg2
    except ImportError as exc:
        raise RuntimeError("psycopg2 is required to load live CQ-02 snapshots") from exc

    conn = psycopg2.connect(dsn)
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SELECT id::text, title, requirement_id::text, work_request_id::text, valid_from, valid_until, recorded_on_dt, recorded_until_dt FROM nebula.architect_specs ORDER BY id")
            arch = tuple(ArchitectSpecRow(r[0], r[1], r[2], r[3], _iso(r[4]), _iso(r[5], open_if_none=True), _iso(r[6]), _iso(r[7], open_if_none=True)) for r in cur.fetchall())
            cur.execute("SELECT id::text, agenda_id::text, revision_number, revision_type, superseded_by::text, derived_from, valid_from, valid_until, recorded_on_dt, recorded_until_dt FROM nebula.specifications_history ORDER BY id")
            neb_s = tuple(NebulaSpecificationRow(r[0], r[1], int(r[2] or 1), r[3] or "snapshot", r[4], tuple(str(x) for x in (r[5] or ())), _iso(r[6]), _iso(r[7], open_if_none=True), _iso(r[8]), _iso(r[9], open_if_none=True)) for r in cur.fetchall())
            cur.execute("SELECT id::text, agenda_id::text, revision_number, revision_type, asset_id::text, requirement_id::text, superseded_by::text, valid_from, valid_until, recorded_on_dt, recorded_until_dt FROM resolution.specification ORDER BY id")
            res_s = tuple(ResolutionSpecificationRow(r[0], r[1], int(r[2] or 1), r[3] or "governing", r[4], r[5], r[6], _iso(r[7]), _iso(r[8], open_if_none=True), _iso(r[9]), _iso(r[10], open_if_none=True)) for r in cur.fetchall())
            cur.execute("SELECT id::text, plan_number, title, blueprint_status, payload, asset_id::text, valid_from, valid_until, recorded_on_dt, recorded_until_dt FROM nebula.blueprints_history ORDER BY plan_number")
            bps = []
            for r in cur.fetchall():
                pl = r[4] or {}
                bps.append(
                    BlueprintPlanRow(
                        r[0], r[1], r[2], r[3],
                        spec_ref=pl.get("spec_ref"),
                        requirement_ref=pl.get("requirement_ref"),
                        specification_ids=tuple(str(x) for x in (pl.get("specification_ids") or ())),
                        requirement_ids=tuple(str(x) for x in (pl.get("requirement_ids") or ())),
                        asset_id=r[5],
                        valid_from=_iso(r[6]),
                        valid_until=_iso(r[7], open_if_none=True),
                        recorded_on_dt=_iso(r[8]),
                        recorded_until_dt=_iso(r[9], open_if_none=True),
                    )
                )
            cur.execute("SELECT id::text, plan_number, title, status, specification_id::text, requirement_id::text, asset_id::text, valid_from, valid_until, recorded_on_dt, recorded_until_dt FROM resolution.implementation_plan ORDER BY plan_number")
            rps = tuple(ResolutionImplPlanRow(r[0], r[1], r[2], r[3], r[4], r[5], r[6], _iso(r[7]), _iso(r[8], open_if_none=True), _iso(r[9]), _iso(r[10], open_if_none=True)) for r in cur.fetchall())
            cur.execute("SELECT id::text, title, business_status, source_specification_id::text, plan_id, asset_id::text, valid_from, valid_until, recorded_on_dt, recorded_until_dt FROM resolution.work_request ORDER BY id")
            wrs = tuple(GovernanceWorkRequestRow(r[0], r[1], r[2], r[3], None, r[4], r[5], _iso(r[6]), _iso(r[7], open_if_none=True), _iso(r[8]), _iso(r[9], open_if_none=True)) for r in cur.fetchall())
            conn.rollback()
    finally:
        conn.close()
    return CQ02Snapshot(architect_specs=arch, nebula_specs=neb_s, resolution_specs=res_s, blueprints=tuple(bps), resolution_plans=rps, work_requests=wrs)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only advisory Competence-Question Slice 1 (CQ-01 & CQ-02)")
    parser.add_argument("--dsn", help="PostgreSQL DSN (read-only transaction)")
    parser.add_argument("--snapshot-json", help="Path to frozen snapshot JSON (keys: cq01, cq02)")
    parser.add_argument("--cq", choices=("cq01", "cq02", "both"), default="both")
    parser.add_argument("--work-ref", help="Target work_ref for CQ-01 (defaults to all open verification_request roots)")
    parser.add_argument("--plan-number", help="Target plan_number for CQ-02 (defaults to 8261685..8261689)")
    parser.add_argument("--deadline", default=None)
    parser.add_argument("--valid-at", default="2026-12-31T13:30:00+00:00")
    parser.add_argument("--recorded-cutoff", default="2026-12-31T23:59:59+00:00")
    parser.add_argument("--replay-check", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    frame = ProofFrame(SPEC_CQ01, "1", "competence_questions", args.valid_at, args.recorded_cutoff, "cq_cli")
    result: Dict[str, Any] = {"authority": "advisory"}

    if args.snapshot_json:
        with open(args.snapshot_json, encoding="utf-8") as fh:
            raw = json.load(fh)
        snap1 = _snapshot_cq01_from_dict(raw["cq01"]) if "cq01" in raw else CQ01Snapshot()
        snap2 = _snapshot_cq02_from_dict(raw["cq02"]) if "cq02" in raw else CQ02Snapshot()
    elif args.dsn:
        snap1 = load_live_cq01_snapshot_from_dsn(args.dsn) if args.cq in ("cq01", "both") else CQ01Snapshot()
        snap2 = load_live_cq02_snapshot_from_dsn(args.dsn) if args.cq in ("cq02", "both") else CQ02Snapshot()
    else:
        parser.error("one of --dsn or --snapshot-json is required")

    if args.cq in ("cq01", "both"):
        work_refs = [args.work_ref] if args.work_ref else sorted({a.work_ref for a in snap1.attestations if a.kind == "verification_request"})
        cq01_out = []
        for wr in work_refs:
            rep = evaluate_cq01_discharge(snap1, frame, work_ref=wr, deadline=args.deadline)
            entry: Dict[str, Any] = {
                "work_ref": wr,
                "request_id": rep.request_id,
                "response_linked": rep.response_linked,
                "admissible_count": rep.admissible_count,
                "independent_at_origin_count": rep.independent_at_origin_count,
                "origin_class": rep.origin_class,
                "decision_class": rep.decision_class,
                "timely_discharge": rep.timely_discharge,
                "release_approved": rep.release_approved,
                "verdict": rep.solscript_verdict.value,
                "key_differences": list(rep.key_differences),
            }
            if args.replay_check:
                entry["replay_matches"] = replay_frozen_cq01_receipt(rep.receipt).matches
            cq01_out.append(entry)
        result["cq01"] = cq01_out

    if args.cq in ("cq02", "both"):
        plans = [args.plan_number] if args.plan_number else ["8261685", "8261686", "8261687", "8261688", "8261689"]
        cq02_out = []
        for pn in plans:
            rep2 = evaluate_cq02_governance(snap2, frame, plan_number=pn)
            entry2: Dict[str, Any] = {
                "plan_number": pn,
                "governing_spec_ids": list(rep2.governing_spec_ids),
                "title_only_proposal_codes": list(rep2.title_only_proposal_codes),
                "diagnostics": list(rep2.diagnostics),
                "verdict": rep2.solscript_verdict.value,
                "key_differences": list(rep2.key_differences),
            }
            if args.replay_check:
                entry2["replay_matches"] = replay_frozen_cq02_receipt(rep2.receipt).matches
            cq02_out.append(entry2)
        result["cq02"] = cq02_out

    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
