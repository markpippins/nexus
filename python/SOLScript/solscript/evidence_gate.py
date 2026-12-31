"""Reusable fail-closed evidence gate and proof receipt contract for SOLScript.

Implements the shared epistemic and framing controls across operational
specifications (OR-01..OR-03, NX-01..NX-05) without altering the canonical
``solscript.models.Disposition`` enum.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from uuid import uuid4

from .events import stable_digest
from .interpreter import ResolutionInterpreter
from .models import (
    Concept,
    ConceptAttribute,
    Disposition,
    Entity,
    Expression,
    ExpressionKind,
    FrameDimension,
    Operator,
    Proposition,
    PropositionFrameValue,
    Rule,
    RuleType,
    Severity,
)

EXPRESSION_VERSION = "1"
EVALUATOR_VERSION = "evidence_gate/1.0"
OPEN_UPPER_BOUNDS = frozenset({"", "infinity", "+infinity", "inf"})
INAPPLICABLE_CONTEXT_STATUSES = frozenset(
    {"unframed_required", "context_required", "context_mismatch"}
)
OPERATOR_MAP: Dict[str, Operator] = {
    "=": Operator.EQ,
    "<>": Operator.NEQ,
    ">": Operator.GT,
    "<": Operator.LT,
    ">=": Operator.GTE,
    "<=": Operator.LTE,
}


class Verdict(str, Enum):
    """Report-level epistemic verdict (distinct from ``models.Disposition``)."""

    SUPPORTED = "SUPPORTED"
    REFUTED = "REFUTED"
    UNDETERMINED = "UNDETERMINED"
    INAPPLICABLE = "INAPPLICABLE"
    CONFLICTING = "CONFLICTING"
    EVALUATION_FAILURE = "EVALUATION_FAILURE"


def parse_iso_timestamp(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp or ``datetime`` into a timezone-aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if not text or text.lower() in OPEN_UPPER_BOUNDS:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _is_open_upper(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, datetime):
        return False
    return str(value).strip().lower() in OPEN_UPPER_BOUNDS


def _to_plain(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "__dataclass_fields__"):
        return {k: _to_plain(v) for k, v in asdict(value).items()}
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, dict):
        return {str(k): _to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_plain(v) for v in value]
    return value


@dataclass(frozen=True)
class ProofFrame:
    """Explicit temporal, authority, observer, and provenance frame."""

    spec_key: str
    spec_revision: str
    subject_id: str
    valid_at: str
    recorded_cutoff: str
    observer: str
    authority: str = "advisory"
    policy_version: str = "1"
    subject_revision: Optional[str] = None
    source_ids: Tuple[str, ...] = ()
    representation_ids: Tuple[str, ...] = ()

    def validate(self) -> Optional[str]:
        """Return an error string if the frame is incomplete or malformed."""
        required_fields = (
            "spec_key",
            "spec_revision",
            "subject_id",
            "valid_at",
            "recorded_cutoff",
            "observer",
            "authority",
            "policy_version",
        )
        for field_name in required_fields:
            raw = getattr(self, field_name)
            if not isinstance(raw, str) or not raw.strip():
                return f"frame.{field_name} is required"
        if parse_iso_timestamp(self.valid_at) is None:
            return "frame.valid_at must be a valid ISO-8601 timestamp"
        if parse_iso_timestamp(self.recorded_cutoff) is None:
            return "frame.recorded_cutoff must be a valid ISO-8601 timestamp"
        return None

    def is_valid_in_frame(
        self,
        valid_from: Any,
        valid_until: Any,
        recorded_at: Any,
        recorded_until: Any = None,
    ) -> bool:
        """Enforce half-open ``[valid_from, valid_until)`` and reject hindsight."""
        at = parse_iso_timestamp(self.valid_at)
        cutoff = parse_iso_timestamp(self.recorded_cutoff)
        start = parse_iso_timestamp(valid_from)
        recorded = parse_iso_timestamp(recorded_at)
        if at is None or cutoff is None or start is None or recorded is None:
            return False
        if at < start or recorded > cutoff:
            return False
        if not _is_open_upper(valid_until):
            end = parse_iso_timestamp(valid_until)
            if end is None or at >= end:
                return False
        if not _is_open_upper(recorded_until):
            rec_end = parse_iso_timestamp(recorded_until)
            if rec_end is None or cutoff >= rec_end:
                return False
        return True


@dataclass(frozen=True)
class SourceRecordRef:
    """Reference to an observed source record and its version/digest."""

    source: str
    record_id: str
    version: str
    record_digest: str


@dataclass(frozen=True)
class PopulationWitness:
    """Complete population accounting including exclusions and unresolved keys."""

    total_observed: int
    included_ids: Tuple[str, ...] = ()
    excluded_ids: Tuple[str, ...] = ()
    unresolved_ids: Tuple[str, ...] = ()
    scope_complete: bool = True

    @property
    def included_count(self) -> int:
        return len(self.included_ids)

    @property
    def excluded_count(self) -> int:
        return len(self.excluded_ids)

    @property
    def unresolved_count(self) -> int:
        return len(self.unresolved_ids)

    @property
    def coverage_ratio(self) -> float:
        if self.total_observed <= 0:
            return 0.0
        return self.included_count / float(self.total_observed)


@dataclass(frozen=True)
class ComponentResult:
    """Independent per-predicate-component judgment preserved on receipts."""

    name: str
    verdict: Verdict
    attribute: str
    operator: str
    actual: Any
    expected: Any
    reason: str


@dataclass(frozen=True)
class ProofReceipt:
    """Immutable, replayable evidence receipt for a single operational evaluation."""

    spec_key: str
    spec_revision: str
    subject_id: str
    frame: ProofFrame
    source_refs: Tuple[SourceRecordRef, ...] = ()
    population: Optional[PopulationWitness] = None
    expression_version: str = EXPRESSION_VERSION
    evaluator_version: str = EVALUATOR_VERSION
    read_set_digest: str = ""
    verdict: Verdict = Verdict.UNDETERMINED
    reason: str = ""
    contrary_evidence: Tuple[Any, ...] = ()
    component_results: Tuple[ComponentResult, ...] = ()
    frozen_inputs: Optional[Dict[str, Any]] = None

    def __post_init__(self) -> None:
        if not self.read_set_digest:
            digest_payload = {
                "spec_key": self.spec_key,
                "spec_revision": self.spec_revision,
                "subject_id": self.subject_id,
                "frame": _to_plain(self.frame),
                "source_refs": _to_plain(self.source_refs),
                "population": _to_plain(self.population),
                "expression_version": self.expression_version,
                "evaluator_version": self.evaluator_version,
                "frozen_inputs": _to_plain(self.frozen_inputs),
            }
            object.__setattr__(self, "read_set_digest", stable_digest(digest_payload))

    def to_dict(self) -> Dict[str, Any]:
        payload = _to_plain(self)
        payload["read_set_digest"] = self.read_set_digest
        return payload


def _make_expr(kind: ExpressionKind, return_type: str = "any", **kwargs: Any) -> Expression:
    return Expression(id=str(uuid4()), kind=kind, return_type=return_type, **kwargs)


def _ensure_concept_and_attributes(
    interp: ResolutionInterpreter,
    concept_name: str,
    attribute_names: Iterable[str],
) -> Concept:
    concept = interp.get_concept_by_name(concept_name)
    if concept is None:
        concept = Concept(id=f"concept:{concept_name}", name=concept_name, description=None)
        interp.add_concept(concept)
    existing = {attr.name for attr in concept.attributes.values()}
    for name in attribute_names:
        if name not in existing:
            attr = ConceptAttribute(
                id=f"attribute:{concept_name}:{name}",
                concept_id=concept.id,
                name=name,
                description=None,
                value_type="any",
                is_state_attribute=False,
            )
            concept.attributes[attr.id] = attr
            existing.add(name)
    return concept


def _attach_frame_context(
    interp: ResolutionInterpreter,
    prop: Proposition,
    frame_context: Dict[str, str],
) -> None:
    for dim_name, dim_value in frame_context.items():
        dim = interp.get_frame_dimension_by_name(dim_name)
        if dim is None:
            dim = FrameDimension(
                id=f"frame_dim:{dim_name}",
                name=dim_name,
                description=None,
                value_kind="typed_scalar",
                scalar_type="text",
            )
            interp.add_frame_dimension(dim)
        prop.frame_values.append(
            PropositionFrameValue(
                id=f"pfv:{prop.id}:{dim_name}",
                proposition_id=prop.id,
                dimension_id=dim.id,
                scalar_value=str(dim_value),
            )
        )


def build_conjunction_proposition(
    interp: ResolutionInterpreter,
    *,
    concept_name: str,
    subject_id: str,
    attributes: Dict[str, Any],
    predicate_triples: Sequence[Tuple[str, str, Any]],
    frame_context: Optional[Dict[str, str]] = None,
) -> Proposition:
    """Compile predicate triples into a HARD invariant SOLScript ``Proposition``."""
    referenced_names: List[str] = list(attributes.keys())
    for lhs_name, _, rhs_spec in predicate_triples:
        referenced_names.append(lhs_name)
        if isinstance(rhs_spec, str) and rhs_spec.startswith("$"):
            referenced_names.append(rhs_spec[1:])

    concept = _ensure_concept_and_attributes(interp, concept_name, referenced_names)
    attr_by_name = {a.name: a for a in concept.attributes.values()}

    entity = interp.entities.get(subject_id)
    if entity is None:
        entity = Entity(id=subject_id, concept_id=concept.id, attributes=dict(attributes))
        interp.add_entity(entity)
    else:
        entity.attributes.update(attributes)

    comparisons: List[Expression] = []
    for lhs_name, op_symbol, rhs_spec in predicate_triples:
        if op_symbol not in OPERATOR_MAP:
            raise ValueError(f"unsupported operator: {op_symbol}")
        lhs_attr = attr_by_name[lhs_name]
        left = _make_expr(ExpressionKind.ATTRIBUTE_REF, attribute_id=lhs_attr.id, label=lhs_name)
        if isinstance(rhs_spec, str) and rhs_spec.startswith("$"):
            rhs_name = rhs_spec[1:]
            rhs_attr = attr_by_name[rhs_name]
            right = _make_expr(ExpressionKind.ATTRIBUTE_REF, attribute_id=rhs_attr.id, label=rhs_name)
        else:
            right = _make_expr(ExpressionKind.LITERAL, literal_value=rhs_spec)
        comparisons.append(
            _make_expr(
                ExpressionKind.OPERATOR,
                return_type="boolean",
                operator=OPERATOR_MAP[op_symbol],
                operands=[left, right],
                label=lhs_name,
            )
        )

    assertions: List[Rule] = []
    if comparisons:
        root_expr = comparisons[0]
        for extra in comparisons[1:]:
            root_expr = _make_expr(
                ExpressionKind.OPERATOR,
                return_type="boolean",
                operator=Operator.AND,
                operands=[root_expr, extra],
            )
        assertions.append(
            Rule(
                id=f"rule:{uuid4()}",
                name=f"{concept_name}_conjunction",
                rule_type=RuleType.INVARIANT,
                expression=root_expr,
                severity=Severity.HARD,
                concept_id=concept.id,
            )
        )

    prop = Proposition(
        id=f"proposition:{uuid4()}",
        title=concept_name,
        description=None,
        asset_concept_id=concept.id,
        subject_entity_id=subject_id,
        disposition=Disposition.PENDING,
        assertions=assertions,
    )
    if frame_context:
        _attach_frame_context(interp, prop, frame_context)
    interp.add_proposition(prop)
    return prop


def _leaf_comparisons(expr: Optional[Expression]) -> Iterable[Expression]:
    if expr is None:
        return ()
    if expr.kind == ExpressionKind.OPERATOR and expr.operator == Operator.AND:
        leaves: List[Expression] = []
        for operand in expr.operands:
            leaves.extend(_leaf_comparisons(operand))
        return tuple(leaves)
    return (expr,)


def _evaluate_components(
    interp: ResolutionInterpreter,
    prop: Proposition,
    entity: Entity,
) -> List[ComponentResult]:
    results: List[ComponentResult] = []
    eval_ctx = {"entity": entity}
    for rule in prop.assertions:
        for leaf in _leaf_comparisons(rule.expression):
            if leaf.kind != ExpressionKind.OPERATOR or len(leaf.operands) != 2 or leaf.operator is None:
                continue
            actual = interp.evaluate(leaf.operands[0], eval_ctx)
            expected = interp.evaluate(leaf.operands[1], eval_ctx)
            attr_name = leaf.label or leaf.operands[0].label or "component"
            if actual is None or expected is None:
                results.append(
                    ComponentResult(
                        name=attr_name,
                        verdict=Verdict.UNDETERMINED,
                        attribute=attr_name,
                        operator=leaf.operator.value,
                        actual=actual,
                        expected=expected,
                        reason="missing_or_null_operand",
                    )
                )
                continue
            passed = bool(interp.evaluate(leaf, eval_ctx))
            results.append(
                ComponentResult(
                    name=attr_name,
                    verdict=Verdict.SUPPORTED if passed else Verdict.REFUTED,
                    attribute=attr_name,
                    operator=leaf.operator.value,
                    actual=actual,
                    expected=expected,
                    reason="matched" if passed else "counterexample",
                )
            )
    return results


def _make_receipt(
    frame: ProofFrame,
    verdict: Verdict,
    reason: str,
    *,
    population: Optional[PopulationWitness],
    source_refs: Sequence[SourceRecordRef],
    contrary_evidence: Sequence[Any] = (),
    component_results: Sequence[ComponentResult] = (),
    frozen_inputs: Optional[Dict[str, Any]] = None,
) -> ProofReceipt:
    return ProofReceipt(
        spec_key=frame.spec_key,
        spec_revision=frame.spec_revision,
        subject_id=frame.subject_id,
        frame=frame,
        source_refs=tuple(source_refs),
        population=population,
        verdict=verdict,
        reason=reason,
        contrary_evidence=tuple(contrary_evidence),
        component_results=tuple(component_results),
        frozen_inputs=frozen_inputs,
    )


def evaluate_evidence_gate(
    interp: ResolutionInterpreter,
    prop: Optional[Proposition],
    frame: ProofFrame,
    *,
    population: Optional[PopulationWitness] = None,
    source_refs: Sequence[SourceRecordRef] = (),
    context: Optional[Dict[str, Any]] = None,
    inapplicable_reason: Optional[str] = None,
    authoritative_conflicts: Sequence[Any] = (),
    explicit_negative_claim: bool = False,
    reader_error: Optional[str] = None,
    frozen_inputs: Optional[Dict[str, Any]] = None,
) -> ProofReceipt:
    """Evaluate a proposition through the mandatory fail-closed evidence gates."""
    common = {
        "population": population,
        "source_refs": source_refs,
        "frozen_inputs": frozen_inputs,
    }
    if reader_error:
        return _make_receipt(frame, Verdict.EVALUATION_FAILURE, f"reader_error:{reader_error}", **common)
    if prop is not None and any(rule.severity == Severity.SOFT for rule in prop.assertions):
        return _make_receipt(frame, Verdict.EVALUATION_FAILURE, "soft_rule_not_admissible", **common)

    frame_err = frame.validate()
    if frame_err or inapplicable_reason:
        return _make_receipt(frame, Verdict.INAPPLICABLE, frame_err or inapplicable_reason or "inapplicable", **common)

    if authoritative_conflicts:
        return _make_receipt(
            frame,
            Verdict.CONFLICTING,
            "authoritative_conflict",
            contrary_evidence=authoritative_conflicts,
            **common,
        )

    if prop is None or not prop.assertions:
        return _make_receipt(frame, Verdict.UNDETERMINED, "missing_subject_or_assertions", **common)

    try:
        _, prop_passed, ctx_status = interp.evaluate_proposition(prop, context)
    except Exception as exc:
        return _make_receipt(frame, Verdict.EVALUATION_FAILURE, f"evaluation_exception:{exc}", **common)

    if ctx_status in INAPPLICABLE_CONTEXT_STATUSES:
        return _make_receipt(frame, Verdict.INAPPLICABLE, ctx_status, **common)

    entity = interp.get_entity(prop.subject_entity_id)
    if entity is None:
        return _make_receipt(frame, Verdict.UNDETERMINED, "missing_subject", **common)

    if population is not None and population.included_count == 0:
        empty_negative_ok = (
            explicit_negative_claim and population.scope_complete and population.unresolved_count == 0
        )
        if not empty_negative_ok:
            return _make_receipt(frame, Verdict.UNDETERMINED, "empty_population", **common)

    try:
        components = _evaluate_components(interp, prop, entity)
    except Exception as exc:
        return _make_receipt(frame, Verdict.EVALUATION_FAILURE, f"component_exception:{exc}", **common)

    if any(c.verdict == Verdict.REFUTED for c in components):
        return _make_receipt(
            frame, Verdict.REFUTED, "decisive_counterexample", component_results=components, **common
        )

    incomplete_population = population is not None and (
        not population.scope_complete or population.unresolved_count > 0
    )
    if not components or any(c.verdict == Verdict.UNDETERMINED for c in components) or incomplete_population:
        return _make_receipt(
            frame, Verdict.UNDETERMINED, "missing_or_incomplete_evidence", component_results=components, **common
        )

    if prop_passed:
        return _make_receipt(
            frame, Verdict.SUPPORTED, "all_assertions_supported", component_results=components, **common
        )
    return _make_receipt(
        frame, Verdict.REFUTED, "interpreter_rejected_assertion", component_results=components, **common
    )
