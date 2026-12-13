"""In-memory POC of the Shrapnel -> Resolution concept bridge (plan 0015).

This module is the interpreter-side counterpart of
``resolution.read_shrapnel_fact_attribute``. It reads a Shrapnel EAV fact from
caller-supplied, already-hydrated objects and evaluates a single-attribute
assertion with the same status vocabulary as the DB path:

    resolved | unknown | stale | unavailable | refusal

It deliberately owns no storage and never writes. The DB path reads
``shrapnel.resolution_fact_view`` live; this path reads the interpreter's
loaded ``ShrapnelFact`` attributes. Both fail closed: an unresolved read is
never turned into affirmative evidence.

Known DB/in-memory divergences are recorded in ``KNOWN_DIVERGENCES`` and in
``schemas/migrations/resolution/shrapnel_bridge_poc.md``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Literal, Optional, Tuple

BridgeStatus = Literal["resolved", "unknown", "stale", "unavailable", "refusal"]

# Closed 1:1 mapping from shrapnel.field_type_code to resolution value_type.
VALUE_TYPE_BY_FIELD_TYPE_CODE: Dict[int, str] = {
    1: "bigint",
    2: "text",
    3: "double precision",
    4: "boolean",
    5: "timestamptz",
    6: "jsonb",
    7: "uuid",
}

# DB vocabulary -> SOLScript's abstract bridge vocabulary.
SOLSCRIPT_VALUE_TYPE_BY_VALUE_TYPE: Dict[str, str] = {
    "bigint": "integer",
    "text": "text",
    "double precision": "numeric",
    "boolean": "boolean",
    "timestamptz": "timestamp",
    "jsonb": "jsonb",
    "uuid": "uuid",
}

# Bounded option-(a) data-field allow-list; asset_id is reserved identity.
POC_FIELDS: Tuple[str, ...] = ("age", "ratio", "profile", "active", "joined")
RESERVED_IDENTITY_ATTRIBUTE = "asset_id"

KNOWN_DIVERGENCES: Tuple[str, ...] = (
    "value_type vocabulary: DB uses PostgreSQL names (bigint/double precision/"
    "timestamptz); SOLScript uses abstract names (integer/numeric/timestamp). "
    "The mapping is explicit in SOLSCRIPT_VALUE_TYPE_BY_VALUE_TYPE.",
    "temporal boundary: the DB path uses object_instance.created_at because the "
    "EAV store has no valid_from/valid_until; the in-memory path can honour "
    "explicit valid_from/valid_until supplied by the caller.",
    "unreadable fact: both paths fail closed; the DB evaluator maps an "
    "unresolved assertion to Rejected and the in-memory helper mirrors that.",
)


def value_type_for_field_type_code(field_type_code: int) -> Optional[str]:
    """Closed 1:1 mapping; ``None`` for unsupported codes (fail closed)."""
    return VALUE_TYPE_BY_FIELD_TYPE_CODE.get(int(field_type_code))


def solscript_value_type(value_type: Optional[str]) -> Optional[str]:
    """Translate a DB value_type to the SOLScript bridge vocabulary."""
    if value_type is None:
        return None
    return SOLSCRIPT_VALUE_TYPE_BY_VALUE_TYPE.get(value_type)


@dataclass(frozen=True)
class ShrapnelObjectFact:
    """One hydrated Shrapnel ``object_instance``.

    ``attributes`` carries the EAV values keyed by ``property_name`` and must
    include the reserved ``asset_id`` identity. ``field_type_codes`` is the
    mapped field metadata (``property_name -> field_type_code``); an attribute
    without a mapped code is treated as unmapped, exactly like a missing
    ``resolution.concept_attribute`` row.
    """

    object_id: str
    attributes: Dict[str, Any] = field(default_factory=dict)
    field_type_codes: Dict[str, int] = field(default_factory=dict)
    created_at: Optional[Any] = None


@dataclass(frozen=True)
class FactAttributeRead:
    """Normalized read result mirroring the DB bridge's jsonb contract."""

    status: BridgeStatus
    asset_id: Optional[str]
    attribute_name: Optional[str]
    as_of: Optional[str]
    value: Any = None
    value_type: Optional[str] = None
    source_refs: Tuple[Dict[str, Any], ...] = ()
    reason: Optional[str] = None

    @property
    def resolved(self) -> bool:
        return self.status == "resolved"

    @property
    def solscript_value_type(self) -> Optional[str]:
        return solscript_value_type(self.value_type)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "asset_id": self.asset_id,
            "attribute_name": self.attribute_name,
            "as_of": self.as_of,
            "value": self.value,
            "value_type": self.value_type,
            "solscript_value_type": self.solscript_value_type,
            "source_refs": list(self.source_refs),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AssertionResult:
    """Outcome of a one-fact assertion, with the underlying read."""

    disposition: str
    read: FactAttributeRead
    matches: bool


def _parse_as_of(value: Optional[Any]) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError("as_of must be an ISO-8601 timestamp")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read(
    status: BridgeStatus,
    asset_id: Optional[str],
    attribute_name: Optional[str],
    as_of: Optional[str],
    reason: str,
    *,
    value: Any = None,
    value_type: Optional[str] = None,
    source_refs: Tuple[Dict[str, Any], ...] = (),
) -> FactAttributeRead:
    return FactAttributeRead(
        status=status,
        asset_id=asset_id,
        attribute_name=attribute_name,
        as_of=as_of,
        value=value,
        value_type=value_type,
        source_refs=source_refs,
        reason=reason,
    )


def _value_matches_type(value: Any, value_type: str) -> bool:
    if value_type == "jsonb":
        return True
    if value_type == "text":
        return isinstance(value, str)
    if value_type == "bigint":
        return isinstance(value, int) and not isinstance(value, bool)
    if value_type == "double precision":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if value_type == "boolean":
        return isinstance(value, bool)
    if value_type == "timestamptz":
        try:
            return _parse_as_of(value) is not None
        except ValueError:
            return False
    if value_type == "uuid":
        try:
            import uuid as _uuid

            _uuid.UUID(str(value))
            return True
        except (ValueError, AttributeError, TypeError):
            return False
    return False


def read_shrapnel_fact_attribute(
    facts: Iterable[ShrapnelObjectFact],
    asset_id: str,
    attribute_name: str,
    as_of: Optional[str],
) -> FactAttributeRead:
    """Read one mapped Shrapnel fact attribute from hydrated in-memory facts.

    Mirrors ``resolution.read_shrapnel_fact_attribute`` status semantics.
    """
    if not asset_id or not str(asset_id).strip():
        return _read("refusal", asset_id or None, attribute_name, as_of, "asset_id is required")
    if not attribute_name or not str(attribute_name).strip():
        return _read("refusal", asset_id, attribute_name, as_of, "attribute_name is required")
    if attribute_name == RESERVED_IDENTITY_ATTRIBUTE:
        return _read(
            "refusal",
            asset_id,
            attribute_name,
            as_of,
            "asset_id_is_reserved_identity",
        )
    if as_of is None:
        return _read("refusal", asset_id, attribute_name, as_of, "as_of is required")
    try:
        as_of_dt = _parse_as_of(as_of)
    except ValueError:
        return _read(
            "refusal", asset_id, attribute_name, as_of, "as_of must be an ISO-8601 timestamp"
        )
    assert as_of_dt is not None

    fact_list: List[ShrapnelObjectFact] = list(facts)
    matches = [
        fact
        for fact in fact_list
        if str(fact.attributes.get(RESERVED_IDENTITY_ATTRIBUTE)) == str(asset_id)
    ]
    if not matches:
        return _read("unknown", asset_id, attribute_name, as_of, "shrapnel_fact_not_found")
    if len(matches) != 1:
        return _read(
            "unavailable", asset_id, attribute_name, as_of, "ambiguous_shrapnel_membership"
        )

    fact = matches[0]
    if fact.created_at is not None:
        try:
            created_at = _parse_as_of(fact.created_at)
        except ValueError:
            return _read(
                "unavailable",
                asset_id,
                attribute_name,
                as_of,
                "malformed_shrapnel_temporal_bounds",
            )
        if created_at is not None and created_at > as_of_dt:
            return _read(
                "stale",
                asset_id,
                attribute_name,
                as_of,
                "shrapnel_fact_not_effective_at_as_of",
            )

    if attribute_name not in fact.attributes:
        return _read(
            "unavailable", asset_id, attribute_name, as_of, "required_field_missing"
        )

    code = fact.field_type_codes.get(attribute_name)
    if code is None:
        return _read("refusal", asset_id, attribute_name, as_of, "attribute_not_mapped")
    value_type = value_type_for_field_type_code(code)
    if value_type is None:
        return _read(
            "unavailable", asset_id, attribute_name, as_of, "attribute_metadata_mismatch"
        )

    value = fact.attributes.get(attribute_name)
    if value is None:
        return _read("unavailable", asset_id, attribute_name, as_of, "typed_value_missing")
    if not _value_matches_type(value, value_type):
        return _read(
            "unavailable", asset_id, attribute_name, as_of, "attribute_metadata_mismatch"
        )

    ref = {
        "source": "shrapnel",
        "object_id": fact.object_id,
        "field": attribute_name,
        "object_created_at": fact.created_at,
        "as_of": as_of,
    }
    return _read(
        "resolved",
        asset_id,
        attribute_name,
        as_of,
        "bridge_read_resolved",
        value=value,
        value_type=value_type,
        source_refs=(ref,),
    )


def shrapnel_fact_attribute_true(
    facts: Iterable[ShrapnelObjectFact],
    asset_id: str,
    attribute_name: str,
    as_of: Optional[str],
) -> bool:
    """Fail-closed boolean projection: only resolved JSON boolean true."""
    read = read_shrapnel_fact_attribute(facts, asset_id, attribute_name, as_of)
    return read.resolved and read.value is True


def shrapnel_fact_matches(
    facts: Iterable[ShrapnelObjectFact],
    asset_id: str,
    attribute_name: str,
    as_of: Optional[str],
    expected: Any,
) -> bool:
    """Fail-closed typed equality used by the in-memory assertion path."""
    read = read_shrapnel_fact_attribute(facts, asset_id, attribute_name, as_of)
    return read.resolved and read.value == expected


def evaluate_shrapnel_fact_assertion(
    facts: Iterable[ShrapnelObjectFact],
    asset_id: str,
    attribute_name: str,
    as_of: Optional[str],
    expected: Any,
) -> AssertionResult:
    """Evaluate a one-fact assertion with the DB evaluator's disposition shape.

    The DB ``evaluate_proposition`` turns a false assertion into ``Rejected``
    (``Disputed`` is reserved for relational checks). This helper mirrors that
    fail-closed outcome rather than inventing a distinct in-memory state.
    """
    read = read_shrapnel_fact_attribute(facts, asset_id, attribute_name, as_of)
    matches = read.resolved and read.value == expected
    return AssertionResult(
        disposition="Asserted" if matches else "Rejected",
        read=read,
        matches=matches,
    )
