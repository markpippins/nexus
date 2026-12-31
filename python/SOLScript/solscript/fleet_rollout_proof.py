"""Read-only advisory OR-03 per-instance health & NX-04 release-wave proofs.

Evaluates whether a specific service instance on a host is running the approved
revision with a fresh passing observer probe (OR-03) and whether an authorized
release wave is complete across all required targets (NX-04). Built on
``solscript.evidence_gate`` with SQL-vs-SOLScript parity, double-replay, and
selective single-witness invalidation. Zero DDL, zero mutations, no restarts,
rollbacks, or WorkRequests issued.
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

SPEC_OR03 = "OR-03"
SPEC_NX04 = "NX-04"

APPROVED_RELEASE_STATES = frozenset({"approved", "running", "succeeded"})
ADVERSE_RECEIPT_OUTCOMES = frozenset(
    {
        "drain_timeout",
        "build_failed",
        "restart_failed",
        "health_failed",
        "contract_failed",
        "self_update_failed",
        "halted",
        "rolled_back",
    }
)
UNAVAILABLE_PROBE_STATUSES = frozenset({"dns_error", "observer_unavailable", "timeout"})

OR03_PREDICATE: Tuple[Tuple[str, str, Any], ...] = (
    ("approved", "=", "$deployed"),
    ("running", "=", "$approved"),
    ("instance", "=", "$probed"),
    ("probe", "=", "pass"),
    ("age", ">=", 0),
    ("age", "<=", "$ttl"),
)

NX04_PREDICATE: Tuple[Tuple[str, str, Any], ...] = (
    ("required", ">", 0),
    ("verified", "=", "$required"),
    ("adverse", "=", 0),
    ("unknown", "=", 0),
    ("policyAllows", "=", 1),
)

_DEFAULT_TS = "1970-01-01T00:00:00+00:00"


@dataclass(frozen=True)
class ReleaseRow:
    release_id: str
    release_key: str
    repository: str
    desired_sha: str
    state: str
    approved_by: Optional[str] = None
    approved_at: Optional[str] = None
    rollback_of_release_id: Optional[str] = None
    created_at: str = _DEFAULT_TS


@dataclass(frozen=True)
class ServiceSpecRow:
    service_name: str
    wave: int
    enabled: bool = True
    unit_name: Optional[str] = None


@dataclass(frozen=True)
class TopologyTargetRow:
    host: str
    service: str
    instance: str
    wave: int
    endpoint_status: str = "UP"


@dataclass(frozen=True)
class DeployReceiptRow:
    receipt_id: str
    release_id: str
    host: str
    service: str
    attempt: int
    to_sha: str
    outcome: str
    verified_at: Optional[str] = None
    recorded_at: str = _DEFAULT_TS
    is_dry_run: bool = False


@dataclass(frozen=True)
class RuntimeIdentityObs:
    obs_id: str
    host: str
    service: str
    instance: str
    running_sha: str
    observed_at: str
    recorded_at: str
    observer: str = "fleet_observer"
    source_version: str = "1"


@dataclass(frozen=True)
class ObserverProbeObs:
    probe_id: str
    host: str
    service: str
    instance: str
    probe_status: str  # pass | fail | dns_error | observer_unavailable | timeout
    observed_at: str
    recorded_at: str
    observer: str = "fleet_observer"
    detail: str = ""
    source_version: str = "1"


@dataclass(frozen=True)
class ExemptionRule:
    host: str
    service: str
    approved_by: str
    valid_until: str
    reason: str = ""


@dataclass(frozen=True)
class RolloutPolicy:
    probe_ttl_seconds: Optional[int]
    canary_mode: str = "all_required"
    exemptions: Tuple[ExemptionRule, ...] = ()


@dataclass(frozen=True)
class FleetRolloutSnapshot:
    releases: Tuple[ReleaseRow, ...] = ()
    service_specs: Tuple[ServiceSpecRow, ...] = ()
    topology_targets: Tuple[TopologyTargetRow, ...] = ()
    receipts: Tuple[DeployReceiptRow, ...] = ()
    runtime_observations: Tuple[RuntimeIdentityObs, ...] = ()
    probe_observations: Tuple[ObserverProbeObs, ...] = ()
    reader_error: Optional[str] = None


@dataclass(frozen=True)
class OR03InstanceAudit:
    target_key: str
    release_id: Optional[str]
    host: str
    service: str
    instance: str
    observation_class: str
    path_a_verdict: Verdict
    path_b_verdict: Verdict
    key_difference: Optional[str]
    receipt: ProofReceipt


@dataclass(frozen=True)
class NX04WaveReport:
    release_id: Optional[str]
    wave: int
    verdict: Verdict
    policy_allows: bool
    verified_ids: Tuple[str, ...]
    adverse_ids: Tuple[str, ...]
    unobserved_ids: Tuple[str, ...]
    exempt_ids: Tuple[str, ...]
    per_target: Tuple[OR03InstanceAudit, ...]
    population: PopulationWitness
    nx04_receipt: ProofReceipt
    key_differences: Tuple[str, ...] = ()

    def operator_throttler_view(self) -> Dict[str, Any]:
        """Single canonical projection shared identically by operator CLI and Throttler UI."""
        return {
            "release_id": self.release_id,
            "wave": self.wave,
            "verdict": self.verdict.value,
            "policy_allows": self.policy_allows,
            "authority": self.nx04_receipt.frame.authority,
            "counts": {
                "required": len(self.verified_ids) + len(self.adverse_ids) + len(self.unobserved_ids),
                "verified": len(self.verified_ids),
                "adverse": len(self.adverse_ids),
                "unobserved": len(self.unobserved_ids),
                "exempt": len(self.exempt_ids),
            },
            "targets": [
                {
                    "target_key": t.target_key,
                    "host": t.host,
                    "service": t.service,
                    "instance": t.instance,
                    "verdict": t.path_b_verdict.value,
                    "observation_class": t.observation_class,
                    "read_set_digest": t.receipt.read_set_digest,
                }
                for t in self.per_target
            ],
            "read_set_digest": self.nx04_receipt.read_set_digest,
        }


@dataclass(frozen=True)
class RolloutReplayVerification:
    matches: bool
    first_verdict: Verdict
    second_verdict: Verdict
    read_set_digest: str
    reason: str


@dataclass(frozen=True)
class RolloutPerturbationReport:
    target_key: str
    dependent_invalidated: bool
    independent_unchanged: bool
    original: NX04WaveReport
    perturbed: NX04WaveReport


def _iso(value: Any) -> str:
    if value is None:
        return _DEFAULT_TS
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _recorded_in_cutoff(recorded_at: Any, frame: ProofFrame) -> bool:
    rec = parse_iso_timestamp(recorded_at)
    cutoff = parse_iso_timestamp(frame.recorded_cutoff)
    return rec is not None and cutoff is not None and rec <= cutoff


def _snapshot_to_dict(snapshot: FleetRolloutSnapshot) -> Dict[str, Any]:
    return {
        "releases": [asdict(r) for r in snapshot.releases],
        "service_specs": [asdict(s) for s in snapshot.service_specs],
        "topology_targets": [asdict(t) for t in snapshot.topology_targets],
        "receipts": [asdict(r) for r in snapshot.receipts],
        "runtime_observations": [asdict(o) for o in snapshot.runtime_observations],
        "probe_observations": [asdict(p) for p in snapshot.probe_observations],
        "reader_error": snapshot.reader_error,
    }


def _snapshot_from_dict(data: Dict[str, Any]) -> FleetRolloutSnapshot:
    return FleetRolloutSnapshot(
        releases=tuple(ReleaseRow(**r) for r in data.get("releases", ())),
        service_specs=tuple(ServiceSpecRow(**s) for s in data.get("service_specs", ())),
        topology_targets=tuple(TopologyTargetRow(**t) for t in data.get("topology_targets", ())),
        receipts=tuple(DeployReceiptRow(**r) for r in data.get("receipts", ())),
        runtime_observations=tuple(RuntimeIdentityObs(**o) for o in data.get("runtime_observations", ())),
        probe_observations=tuple(ObserverProbeObs(**p) for p in data.get("probe_observations", ())),
        reader_error=data.get("reader_error"),
    )


def _policy_to_dict(policy: RolloutPolicy) -> Dict[str, Any]:
    return {
        "probe_ttl_seconds": policy.probe_ttl_seconds,
        "canary_mode": policy.canary_mode,
        "exemptions": [asdict(e) for e in policy.exemptions],
    }


def _policy_from_dict(data: Dict[str, Any]) -> RolloutPolicy:
    return RolloutPolicy(
        probe_ttl_seconds=data.get("probe_ttl_seconds"),
        canary_mode=data.get("canary_mode", "all_required"),
        exemptions=tuple(ExemptionRule(**e) for e in data.get("exemptions", ())),
    )


def _frame_from_dict(data: Dict[str, Any]) -> ProofFrame:
    normalized = dict(data)
    normalized["source_ids"] = tuple(normalized.get("source_ids", ()))
    normalized["representation_ids"] = tuple(normalized.get("representation_ids", ()))
    return ProofFrame(**normalized)


def _select_latest_non_tied(
    items: Sequence[Any],
    key_fn: Callable[[Any], Tuple[str, str]],
    value_fn: Callable[[Any], Any],
) -> Tuple[Optional[Any], Optional[str]]:
    if not items:
        return None, None
    max_key = max(key_fn(x) for x in items)
    tied = [x for x in items if key_fn(x) == max_key]
    if len(tied) > 1 and len({value_fn(x) for x in tied}) > 1:
        return None, f"ambiguous_tie_at:{max_key[0]}"
    return tied[-1], None


def evaluate_or03_raw_predicate(attributes: Dict[str, Any], frame: ProofFrame) -> ProofReceipt:
    """Evaluate a synthetic OR-03 attribute dictionary through SOLScript + Evidence Gate."""
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="OR03Synthetic",
        subject_id=frame.subject_id,
        attributes=attributes,
        predicate_triples=OR03_PREDICATE,
    )
    return evaluate_evidence_gate(
        interp,
        prop,
        frame,
        population=PopulationWitness(1, (frame.subject_id,), (), (), True),
        frozen_inputs={"attributes": dict(attributes)},
    )


def evaluate_nx04_raw_predicate(attributes: Dict[str, Any], frame: ProofFrame) -> ProofReceipt:
    """Evaluate a synthetic NX-04 attribute dictionary through SOLScript + Evidence Gate."""
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="NX04Synthetic",
        subject_id=frame.subject_id,
        attributes=attributes,
        predicate_triples=NX04_PREDICATE,
    )
    return evaluate_evidence_gate(
        interp,
        prop,
        frame,
        population=PopulationWitness(1, (frame.subject_id,), (), (), True),
        frozen_inputs={"attributes": dict(attributes)},
    )


def _eval_predicate_sql_projection(
    predicate: Sequence[Tuple[str, str, Any]],
    attrs: Dict[str, Any],
    *,
    conflicts: Sequence[str],
    frame: ProofFrame,
    inapplicable_reason: Optional[str] = None,
) -> Verdict:
    if frame.validate() is not None or inapplicable_reason:
        return Verdict.INAPPLICABLE
    if conflicts:
        return Verdict.CONFLICTING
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
        if op_symbol == ">=" and not (actual >= expected):
            return Verdict.REFUTED
        if op_symbol == "<=" and not (actual <= expected):
            return Verdict.REFUTED
    return Verdict.UNDETERMINED if has_missing else Verdict.SUPPORTED


def evaluate_or03_instance(
    snapshot: FleetRolloutSnapshot,
    frame: ProofFrame,
    *,
    release_id: Optional[str],
    host: str,
    service: str,
    instance: str,
    policy: RolloutPolicy,
) -> OR03InstanceAudit:
    """Verify approved revision alignment and fresh probe health for one instance."""
    target_key = f"{host}/{service}/{instance}"
    inst_frame = ProofFrame(
        spec_key=SPEC_OR03,
        spec_revision=frame.spec_revision,
        subject_id=target_key,
        valid_at=frame.valid_at,
        recorded_cutoff=frame.recorded_cutoff,
        observer=frame.observer,
        authority=frame.authority,
        policy_version=frame.policy_version,
        source_ids=frame.source_ids,
        representation_ids=frame.representation_ids,
    )
    scoped_snapshot = FleetRolloutSnapshot(
        releases=snapshot.releases,
        service_specs=tuple(s for s in snapshot.service_specs if s.service_name == service),
        topology_targets=tuple(t for t in snapshot.topology_targets if t.host == host and t.service == service),
        receipts=tuple(r for r in snapshot.receipts if r.host == host and r.service == service),
        runtime_observations=tuple(o for o in snapshot.runtime_observations if o.host == host and o.service == service),
        probe_observations=tuple(p for p in snapshot.probe_observations if p.host == host and p.service == service),
        reader_error=snapshot.reader_error,
    )
    frozen = {
        "kind": SPEC_OR03,
        "frame": asdict(inst_frame),
        "snapshot": _snapshot_to_dict(scoped_snapshot),
        "query": {"release_id": release_id, "host": host, "service": service, "instance": instance},
        "policy": _policy_to_dict(policy),
    }

    if snapshot.reader_error:
        rec = evaluate_evidence_gate(
            ResolutionInterpreter(), None, inst_frame, reader_error=snapshot.reader_error, frozen_inputs=frozen
        )
        return OR03InstanceAudit(target_key, release_id, host, service, instance, "reader_error", Verdict.EVALUATION_FAILURE, Verdict.EVALUATION_FAILURE, None, rec)

    if inst_frame.validate() is not None or policy.probe_ttl_seconds is None or policy.probe_ttl_seconds < 0:
        reason = inst_frame.validate() or "missing_or_invalid_policy_ttl"
        rec = evaluate_evidence_gate(
            ResolutionInterpreter(), None, inst_frame, inapplicable_reason=reason, frozen_inputs=frozen
        )
        return OR03InstanceAudit(target_key, release_id, host, service, instance, "inapplicable", Verdict.INAPPLICABLE, Verdict.INAPPLICABLE, None, rec)

    in_frame_releases = [r for r in snapshot.releases if _recorded_in_cutoff(r.created_at, inst_frame)]
    release = next((r for r in in_frame_releases if r.release_id == release_id), None) if release_id else (in_frame_releases[-1] if in_frame_releases else None)
    if release is None:
        rec = evaluate_evidence_gate(
            ResolutionInterpreter(), None, inst_frame, inapplicable_reason="no_release", frozen_inputs=frozen
        )
        return OR03InstanceAudit(target_key, None, host, service, instance, "no_release", Verdict.INAPPLICABLE, Verdict.INAPPLICABLE, None, rec)

    excluded: List[str] = []
    conflicts: List[str] = []
    refs: List[SourceRecordRef] = [
        SourceRecordRef("deploy.releases", release.release_id, release.created_at, stable_digest(asdict(release)))
    ]

    approved_sha: Optional[str] = None
    if (
        release.state in APPROVED_RELEASE_STATES
        and release.approved_by
        and release.approved_at
        and _recorded_in_cutoff(release.approved_at, inst_frame)
    ):
        approved_sha = release.desired_sha

    # Filter receipts strictly to (host, service) and this release (never borrow another host or dry-run)
    scoped_receipts: List[DeployReceiptRow] = []
    for r in scoped_snapshot.receipts:
        if not _recorded_in_cutoff(r.recorded_at, inst_frame):
            excluded.append(f"hindsight_receipt:{r.receipt_id}")
            continue
        if r.is_dry_run:
            excluded.append(f"dry_run_receipt:{r.receipt_id}")
            continue
        if r.release_id != release.release_id:
            # Allow a later failure on the same SHA to supersede earlier pass, but never borrow another release's pass
            if r.to_sha == release.desired_sha and r.outcome in ADVERSE_RECEIPT_OUTCOMES:
                scoped_receipts.append(r)
            else:
                excluded.append(f"other_release_receipt:{r.receipt_id}")
            continue
        scoped_receipts.append(r)

    latest_receipt, rec_tie = _select_latest_non_tied(
        scoped_receipts,
        key_fn=lambda r: (r.verified_at or r.recorded_at, r.recorded_at),
        value_fn=lambda r: (r.outcome, r.to_sha),
    )
    if rec_tie:
        conflicts.append(f"receipt_{rec_tie}")

    deployed_sha: Optional[str] = None
    deployment_failed = False
    if latest_receipt is not None:
        refs.append(
            SourceRecordRef("deploy.receipts", latest_receipt.receipt_id, latest_receipt.recorded_at, stable_digest(asdict(latest_receipt)))
        )
        if latest_receipt.outcome == "pass":
            deployed_sha = latest_receipt.to_sha
        elif latest_receipt.outcome in ADVERSE_RECEIPT_OUTCOMES:
            deployment_failed = True
            deployed_sha = f"failed:{latest_receipt.outcome}"

    # Runtime identity observation scoped strictly to (host, service, instance)
    scoped_runtime: List[RuntimeIdentityObs] = []
    for obs in scoped_snapshot.runtime_observations:
        if not _recorded_in_cutoff(obs.recorded_at, inst_frame):
            excluded.append(f"hindsight_runtime:{obs.obs_id}")
            continue
        if obs.instance != instance:
            excluded.append(f"wrong_instance_runtime:{obs.obs_id}")
            continue
        scoped_runtime.append(obs)

    latest_runtime, rt_tie = _select_latest_non_tied(
        scoped_runtime,
        key_fn=lambda o: (o.observed_at, o.recorded_at),
        value_fn=lambda o: o.running_sha,
    )
    if rt_tie:
        conflicts.append(f"runtime_{rt_tie}")
    running_sha = latest_runtime.running_sha if latest_runtime is not None else None
    if latest_runtime is not None:
        refs.append(
            SourceRecordRef("runtime_identity", latest_runtime.obs_id, latest_runtime.observed_at, stable_digest(asdict(latest_runtime)))
        )

    # Observer health probe scoped to (host, service, instance)
    scoped_probes: List[ObserverProbeObs] = []
    for p in scoped_snapshot.probe_observations:
        if not _recorded_in_cutoff(p.recorded_at, inst_frame):
            excluded.append(f"hindsight_probe:{p.probe_id}")
            continue
        if p.instance != instance:
            excluded.append(f"wrong_instance_probe:{p.probe_id}")
            continue
        scoped_probes.append(p)

    latest_probe, pr_tie = _select_latest_non_tied(
        scoped_probes,
        key_fn=lambda p: (p.observed_at, p.recorded_at),
        value_fn=lambda p: p.probe_status,
    )
    if pr_tie:
        conflicts.append(f"probe_{pr_tie}")

    valid_at_dt = parse_iso_timestamp(inst_frame.valid_at)
    probe_val: Optional[str] = None
    probed_inst: Optional[str] = None
    age_val: Optional[int] = None
    obs_class = "unavailable_observation"

    if latest_probe is not None and valid_at_dt is not None:
        refs.append(
            SourceRecordRef("observer_probe", latest_probe.probe_id, latest_probe.observed_at, stable_digest(asdict(latest_probe)))
        )
        obs_dt = parse_iso_timestamp(latest_probe.observed_at)
        computed_age = int((valid_at_dt - obs_dt).total_seconds()) if obs_dt is not None else None
        if latest_probe.probe_status in UNAVAILABLE_PROBE_STATUSES:
            obs_class = "unavailable_observation"
        elif computed_age is not None and computed_age > policy.probe_ttl_seconds:
            # Stale probe -> withheld as undetermined (never infer unhealthy from staleness)
            obs_class = "stale_observation"
        else:
            probe_val = latest_probe.probe_status
            probed_inst = latest_probe.instance
            age_val = computed_age
            if probe_val == "fail":
                obs_class = "unhealthy_service"
            elif age_val is not None and age_val < 0:
                obs_class = "future_probe_age"
            else:
                obs_class = "healthy"

    if deployment_failed:
        obs_class = "deployment_failed"
    elif approved_sha is not None and running_sha is not None and running_sha != approved_sha:
        obs_class = "revision_mismatch"

    attrs = {
        "approved": approved_sha,
        "deployed": deployed_sha,
        "running": running_sha,
        "instance": instance,
        "probed": probed_inst,
        "probe": probe_val,
        "age": age_val,
        "ttl": policy.probe_ttl_seconds,
    }
    pop = PopulationWitness(
        total_observed=1 + len(excluded),
        included_ids=(target_key,),
        excluded_ids=tuple(excluded),
        unresolved_ids=(),
        scope_complete=True,
    )

    path_a = _eval_predicate_sql_projection(OR03_PREDICATE, attrs, conflicts=conflicts, frame=inst_frame)
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="FleetServiceInstance",
        subject_id=target_key,
        attributes=attrs,
        predicate_triples=OR03_PREDICATE,
    )
    receipt = evaluate_evidence_gate(
        interp,
        prop,
        inst_frame,
        population=pop,
        source_refs=refs,
        authoritative_conflicts=conflicts,
        frozen_inputs=frozen,
    )
    diff = f"{target_key}:{path_a.value}!={receipt.verdict.value}" if path_a != receipt.verdict else None
    return OR03InstanceAudit(
        target_key=target_key,
        release_id=release.release_id,
        host=host,
        service=service,
        instance=instance,
        observation_class=obs_class,
        path_a_verdict=path_a,
        path_b_verdict=receipt.verdict,
        key_difference=diff,
        receipt=receipt,
    )


def _is_exempt(host: str, service: str, frame: ProofFrame, policy: RolloutPolicy) -> Optional[ExemptionRule]:
    valid_at_dt = parse_iso_timestamp(frame.valid_at)
    if valid_at_dt is None:
        return None
    for ex in policy.exemptions:
        if ex.host in (host, "*") and ex.service == service and ex.approved_by.strip():
            until_dt = parse_iso_timestamp(ex.valid_until)
            if until_dt is not None and until_dt > valid_at_dt:
                return ex
    return None


def evaluate_nx04_wave(
    snapshot: FleetRolloutSnapshot,
    frame: ProofFrame,
    *,
    wave: int,
    policy: RolloutPolicy,
    release_id: Optional[str] = None,
) -> NX04WaveReport:
    """Evaluate NX-04 wave completeness by composing OR-03 across all wave targets."""
    wave_subject = f"wave:{wave}"
    wave_frame = ProofFrame(
        spec_key=SPEC_NX04,
        spec_revision=frame.spec_revision,
        subject_id=wave_subject,
        valid_at=frame.valid_at,
        recorded_cutoff=frame.recorded_cutoff,
        observer=frame.observer,
        authority=frame.authority,
        policy_version=frame.policy_version,
        source_ids=frame.source_ids,
        representation_ids=frame.representation_ids,
    )
    frozen = {
        "kind": SPEC_NX04,
        "frame": asdict(wave_frame),
        "snapshot": _snapshot_to_dict(snapshot),
        "query": {"release_id": release_id, "wave": wave},
        "policy": _policy_to_dict(policy),
    }

    if snapshot.reader_error:
        pop = PopulationWitness(0, (), (), (), False)
        rec = evaluate_evidence_gate(
            ResolutionInterpreter(), None, wave_frame, population=pop, reader_error=snapshot.reader_error, frozen_inputs=frozen
        )
        return NX04WaveReport(release_id, wave, Verdict.EVALUATION_FAILURE, False, (), (), (), (), (), pop, rec)

    in_frame_releases = [r for r in snapshot.releases if _recorded_in_cutoff(r.created_at, wave_frame)]
    release = (
        next((r for r in in_frame_releases if r.release_id == release_id), None)
        if release_id
        else (
            next((r for r in reversed(in_frame_releases) if r.state in ("approved", "running")), None)
            or (in_frame_releases[-1] if in_frame_releases else None)
        )
    )
    if release is None:
        pop = PopulationWitness(len(snapshot.service_specs), (), tuple(f"no_release_spec:{s.service_name}" for s in snapshot.service_specs), (), True)
        rec = evaluate_evidence_gate(
            ResolutionInterpreter(), None, wave_frame, population=pop, inapplicable_reason="no_release", frozen_inputs=frozen
        )
        return NX04WaveReport(None, wave, Verdict.INAPPLICABLE, False, (), (), (), (), (), pop, rec)

    # Account for every service_spec explicitly (zero unexplained service_specs)
    excluded: List[str] = []
    targets_by_service: Dict[str, List[TopologyTargetRow]] = {}
    for t in snapshot.topology_targets:
        if t.endpoint_status != "RETIRED":
            targets_by_service.setdefault(t.service, []).append(t)

    active_wave_targets: List[TopologyTargetRow] = []
    missing_coverage_services: List[str] = []
    exempt_ids: List[str] = []
    for spec in snapshot.service_specs:
        if not spec.enabled:
            excluded.append(f"disabled_spec:{spec.service_name}")
            continue
        if spec.wave != wave:
            excluded.append(f"other_wave:{spec.service_name}")
            continue
        endpoints = targets_by_service.get(spec.service_name, [])
        if not endpoints:
            if _is_exempt("*", spec.service_name, wave_frame, policy) is not None:
                exempt_key = f"*/{spec.service_name}/*"
                exempt_ids.append(exempt_key)
                excluded.append(f"exempt:{exempt_key}")
            else:
                missing_coverage_services.append(spec.service_name)
            continue
        active_wave_targets.extend(endpoints)

    verified: List[str] = []
    adverse: List[str] = []
    unobserved: List[str] = []
    audits: List[OR03InstanceAudit] = []
    differences: List[str] = []

    for missing_svc in missing_coverage_services:
        unobserved.append(f"missing_target:{missing_svc}")

    for tgt in active_wave_targets:
        tkey = f"{tgt.host}/{tgt.service}/{tgt.instance}"
        if _is_exempt(tgt.host, tgt.service, wave_frame, policy) is not None:
            exempt_ids.append(tkey)
            excluded.append(f"exempt:{tkey}")
            continue
        audit = evaluate_or03_instance(
            snapshot,
            wave_frame,
            release_id=release.release_id,
            host=tgt.host,
            service=tgt.service,
            instance=tgt.instance,
            policy=policy,
        )
        audits.append(audit)
        if audit.key_difference:
            differences.append(audit.key_difference)
        if audit.path_b_verdict == Verdict.SUPPORTED:
            verified.append(tkey)
        elif audit.path_b_verdict in (Verdict.REFUTED, Verdict.CONFLICTING):
            adverse.append(tkey)
        else:
            unobserved.append(tkey)

    required_count = len(verified) + len(adverse) + len(unobserved)
    policy_allows = (
        release.state in APPROVED_RELEASE_STATES
        and required_count > 0
        and len(verified) == required_count
        and len(adverse) == 0
        and len(unobserved) == 0
    )

    nx04_attrs = {
        "required": required_count,
        "verified": len(verified),
        "adverse": len(adverse),
        "unknown": len(unobserved),
        "policyAllows": 1 if policy_allows else 0,
    }
    included_ids = tuple(verified + adverse + unobserved)
    pop = PopulationWitness(
        total_observed=len(included_ids) + len(excluded),
        included_ids=included_ids if included_ids else (wave_subject,),
        excluded_ids=tuple(excluded),
        unresolved_ids=(),
        scope_complete=True,
    )

    conflicts = tuple(differences)
    path_a = _eval_predicate_sql_projection(NX04_PREDICATE, nx04_attrs, conflicts=conflicts, frame=wave_frame)
    interp = ResolutionInterpreter()
    prop = build_conjunction_proposition(
        interp,
        concept_name="ReleaseWave",
        subject_id=wave_subject,
        attributes=nx04_attrs,
        predicate_triples=NX04_PREDICATE,
    )
    receipt = evaluate_evidence_gate(
        interp,
        prop,
        wave_frame,
        population=pop,
        authoritative_conflicts=conflicts,
        frozen_inputs=frozen,
    )
    if path_a != receipt.verdict:
        differences.append(f"{wave_subject}:{path_a.value}!={receipt.verdict.value}")

    # Distinguish unobserved-only hold (UNDETERMINED) from decisive adverse/empty failure (REFUTED)
    if receipt.verdict == Verdict.REFUTED and required_count > 0 and len(adverse) == 0 and len(unobserved) > 0:
        effective_verdict = Verdict.UNDETERMINED
    else:
        effective_verdict = receipt.verdict

    return NX04WaveReport(
        release_id=release.release_id,
        wave=wave,
        verdict=effective_verdict,
        policy_allows=policy_allows,
        verified_ids=tuple(verified),
        adverse_ids=tuple(adverse),
        unobserved_ids=tuple(unobserved),
        exempt_ids=tuple(exempt_ids),
        per_target=tuple(audits),
        population=pop,
        nx04_receipt=receipt,
        key_differences=tuple(differences),
    )


def replay_frozen_receipt(receipt: ProofReceipt) -> RolloutReplayVerification:
    """Reconstruct frozen rollout snapshot + frame from receipt and run twice."""
    frozen = receipt.frozen_inputs or {}
    frame = _frame_from_dict(frozen["frame"])
    snapshot = _snapshot_from_dict(frozen["snapshot"])
    policy = _policy_from_dict(frozen["policy"])
    query = frozen["query"]

    if frozen.get("kind") == SPEC_OR03:
        r1 = evaluate_or03_instance(snapshot, frame, policy=policy, **query)
        r2 = evaluate_or03_instance(snapshot, frame, policy=policy, **query)
        v1, v2 = r1.path_b_verdict, r2.path_b_verdict
        d1, d2 = r1.receipt.read_set_digest, r2.receipt.read_set_digest
        ok = v1 == v2 and d1 == d2 == receipt.read_set_digest and r1.key_difference is None
    else:
        w1 = evaluate_nx04_wave(snapshot, frame, policy=policy, **query)
        w2 = evaluate_nx04_wave(snapshot, frame, policy=policy, **query)
        v1, v2 = w1.verdict, w2.verdict
        d1, d2 = w1.nx04_receipt.read_set_digest, w2.nx04_receipt.read_set_digest
        ok = v1 == v2 and d1 == d2 == receipt.read_set_digest and not w1.key_differences

    return RolloutReplayVerification(
        matches=ok,
        first_verdict=v1,
        second_verdict=v2,
        read_set_digest=d1,
        reason="deterministic_double_replay_matched" if ok else "replay_mismatch",
    )


def perturb_single_witness(
    snapshot: FleetRolloutSnapshot,
    frame: ProofFrame,
    *,
    wave: int,
    policy: RolloutPolicy,
    target_key: str,
    mutator: Callable[[FleetRolloutSnapshot], FleetRolloutSnapshot],
    release_id: Optional[str] = None,
) -> RolloutPerturbationReport:
    """Mutate one target's witness and confirm only that target + its wave change."""
    orig = evaluate_nx04_wave(snapshot, frame, wave=wave, policy=policy, release_id=release_id)
    pert = evaluate_nx04_wave(mutator(snapshot), frame, wave=wave, policy=policy, release_id=release_id)
    before = {a.target_key: a for a in orig.per_target}
    after = {a.target_key: a for a in pert.per_target}

    t_b, t_a = before.get(target_key), after.get(target_key)
    dep_changed = (
        t_b is not None
        and t_a is not None
        and (t_b.path_b_verdict != t_a.path_b_verdict or t_b.receipt.read_set_digest != t_a.receipt.read_set_digest)
    )
    indep_ok = all(
        (
            k == target_key
            or (
                k in after
                and before[k].path_b_verdict == after[k].path_b_verdict
                and before[k].receipt.read_set_digest == after[k].receipt.read_set_digest
            )
        )
        for k in before
    )
    return RolloutPerturbationReport(target_key, dep_changed, indep_ok, orig, pert)


def load_fleet_rollout_snapshot_from_dsn(dsn: str) -> FleetRolloutSnapshot:
    """Load deploy + terrain tables in a PostgreSQL READ ONLY transaction."""
    try:
        import psycopg2
    except ImportError as exc:
        raise RuntimeError("psycopg2 is required to load fleet rollout snapshots from PostgreSQL") from exc

    conn = psycopg2.connect(dsn)
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(
                """
                SELECT release_id::text, release_key, repository, desired_sha, state,
                       approved_by, approved_at, rollback_of_release_id::text, created_at
                FROM deploy.releases
                ORDER BY created_at, release_id
                """
            )
            releases = tuple(
                ReleaseRow(
                    release_id=r[0],
                    release_key=r[1],
                    repository=r[2],
                    desired_sha=r[3],
                    state=r[4],
                    approved_by=r[5],
                    approved_at=_iso(r[6]) if r[6] else None,
                    rollback_of_release_id=r[7],
                    created_at=_iso(r[8]),
                )
                for r in cur.fetchall()
            )
            cur.execute(
                """
                SELECT service_name, wave, enabled, unit_name
                FROM deploy.service_specs
                ORDER BY wave, service_name
                """
            )
            specs = tuple(ServiceSpecRow(r[0], int(r[1]), bool(r[2]), r[3]) for r in cur.fetchall())

            cur.execute(
                """
                SELECT DISTINCT ts.hostname, ss.service_name, ep.instance, ss.wave, ep.status
                FROM deploy.service_specs ss
                JOIN terrain.service_endpoints ep
                  ON ep.status <> 'RETIRED'
                 AND (
                     ep.instance = ss.service_name
                     OR ep.unit = ss.service_name
                     OR (ss.unit_name IS NOT NULL AND (
                         ep.unit = ss.unit_name
                         OR ep.unit = regexp_replace(ss.unit_name, '\\.service$', '')
                     ))
                 )
                JOIN terrain.servers ts
                  ON ts.active_flag IS TRUE
                 AND (
                     ts.hostname = ep.host
                     OR ts.ip_address = host(ep.ip)
                     OR ts.ip_address = ep.ip::text
                 )
                ORDER BY ss.wave, ts.hostname, ss.service_name
                """
            )
            targets = tuple(TopologyTargetRow(r[0], r[1], r[2], int(r[3]), r[4]) for r in cur.fetchall())

            cur.execute(
                """
                SELECT receipt_id::text, release_id::text, host, service, attempt,
                       to_sha, outcome, verified_at, recorded_at, detail_json
                FROM deploy.receipts
                ORDER BY recorded_at, receipt_id
                """
            )
            receipts = tuple(
                DeployReceiptRow(
                    receipt_id=r[0],
                    release_id=r[1],
                    host=r[2],
                    service=r[3],
                    attempt=int(r[4]),
                    to_sha=r[5],
                    outcome=r[6],
                    verified_at=_iso(r[7]) if r[7] else None,
                    recorded_at=_iso(r[8]),
                    is_dry_run=bool((r[9] or {}).get("dryRun") or (r[9] or {}).get("dry_run")),
                )
                for r in cur.fetchall()
            )
            conn.rollback()
    finally:
        conn.close()

    return FleetRolloutSnapshot(releases=releases, service_specs=specs, topology_targets=targets, receipts=receipts)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only advisory OR-03 + NX-04 fleet rollout verifier")
    parser.add_argument("--dsn", help="PostgreSQL DSN (read-only transaction)")
    parser.add_argument("--snapshot-json", help="Path to frozen snapshot JSON")
    parser.add_argument("--wave", type=int, default=1)
    parser.add_argument("--ttl", type=int, default=60)
    parser.add_argument("--valid-at", default="2026-12-31T08:00:00+00:00")
    parser.add_argument("--recorded-cutoff", default="2026-12-31T23:59:59+00:00")
    parser.add_argument("--replay-check", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    frame = ProofFrame(
        spec_key=SPEC_NX04,
        spec_revision="1",
        subject_id=f"wave:{args.wave}",
        valid_at=args.valid_at,
        recorded_cutoff=args.recorded_cutoff,
        observer="fleet_rollout_cli",
    )
    policy = RolloutPolicy(probe_ttl_seconds=args.ttl)
    if args.snapshot_json:
        with open(args.snapshot_json, encoding="utf-8") as fh:
            snapshot = _snapshot_from_dict(json.load(fh))
    elif args.dsn:
        snapshot = load_fleet_rollout_snapshot_from_dsn(args.dsn)
    else:
        parser.error("one of --dsn or --snapshot-json is required")

    report = evaluate_nx04_wave(snapshot, frame, wave=args.wave, policy=policy)
    out = report.operator_throttler_view()
    if args.replay_check:
        rep = replay_frozen_receipt(report.nx04_receipt)
        out["replay_matches"] = rep.matches
        out["replay_reason"] = rep.reason
    if args.as_json:
        print(json.dumps(out, sort_keys=True))
    else:
        print(f"NX-04 wave={args.wave} verdict={out['verdict']} policy_allows={out['policy_allows']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
