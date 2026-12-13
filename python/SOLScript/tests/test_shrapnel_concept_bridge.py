"""POC tests: Shrapnel -> Resolution concept bridge (plan 0015).

Two paths are exercised:

* in-memory interpreter path —
  ``solscript.shrapnel_concept_bridge`` over hydrated facts;
* DB evaluation path — the v40 read-through functions, the
  ``function_binding`` assertion, and ``resolution.evaluate_proposition``
  against a rollback-scoped fixture.

The DB tests skip when PostgreSQL or psycopg2 is unavailable. Every DB write
happens inside a transaction that is rolled back, so no fixture or POC
proposition is persisted by the test run.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from solscript import (
    SHRAPNEL_CONCEPT_BRIDGE_DIVERGENCES,
    SHRAPNEL_POC_FIELDS,
    VALUE_TYPE_BY_FIELD_TYPE_CODE,
    ShrapnelObjectFact,
    evaluate_shrapnel_fact_assertion,
    read_shrapnel_fact_attribute,
    shrapnel_fact_attribute_true,
    shrapnel_fact_matches,
    solscript_value_type,
    value_type_for_field_type_code,
)

try:
    import psycopg2
except ImportError:  # pragma: no cover - optional local integration dependency
    psycopg2 = None  # type: ignore[assignment]


_REPO_ROOT = Path(__file__).resolve().parents[3]
_SHRAPNEL_VIEW_MIGRATION = (
    _REPO_ROOT / "typescript/shrapnel/migrations/0011_resolution_fact_view.sql"
)
_V37_MIGRATION = (
    _REPO_ROOT
    / "schemas/migrations/resolution/resolution_migration_v37_shrapnel_field_metadata_sync.sql"
)
_V40_MIGRATION = (
    _REPO_ROOT
    / "schemas/migrations/resolution/resolution_migration_v40_shrapnel_concept_bridge_poc.sql"
)
_POC_DECISIONS = _REPO_ROOT / "schemas/migrations/resolution/shrapnel_bridge_poc.md"
_DSN = os.environ.get(
    "CONDUIT_PG_DSN", "postgresql://pguser:pgpass@localhost:5432/nexus"
)

_AS_OF = "2026-09-10T00:00:00Z"


def _migration_body(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    return "\n".join(
        line for line in lines if line.strip() not in {"BEGIN;", "COMMIT;"}
    )


# ── In-memory interpreter path ───────────────────────────────────────────────


def _fact(
    *,
    object_id: str = "101",
    asset_id: str = "asset:poc:1",
    active: Any = True,
    ratio: Any = 0.75,
    created_at: Optional[Any] = None,
    codes: Optional[Dict[str, int]] = None,
) -> ShrapnelObjectFact:
    attributes: Dict[str, Any] = {"asset_id": asset_id}
    if active is not None:
        attributes["active"] = active
    if ratio is not None:
        attributes["ratio"] = ratio
    return ShrapnelObjectFact(
        object_id=object_id,
        attributes=attributes,
        field_type_codes=codes
        if codes is not None
        else {"asset_id": 2, "active": 4, "ratio": 3},
        created_at=created_at,
    )


def test_closed_field_type_mapping_is_total() -> None:
    assert VALUE_TYPE_BY_FIELD_TYPE_CODE == {
        1: "bigint",
        2: "text",
        3: "double precision",
        4: "boolean",
        5: "timestamptz",
        6: "jsonb",
        7: "uuid",
    }
    for code, expected in VALUE_TYPE_BY_FIELD_TYPE_CODE.items():
        assert value_type_for_field_type_code(code) == expected
    assert value_type_for_field_type_code(8) is None
    assert solscript_value_type("bigint") == "integer"
    assert solscript_value_type("double precision") == "numeric"
    assert solscript_value_type("timestamptz") == "timestamp"
    assert solscript_value_type("not-a-type") is None


def test_in_memory_read_resolves_typed_value_with_provenance() -> None:
    read = read_shrapnel_fact_attribute(
        [_fact()], "asset:poc:1", "active", _AS_OF
    )
    assert read.status == "resolved"
    assert read.value is True
    assert read.value_type == "boolean"
    assert read.solscript_value_type == "boolean"
    assert read.source_refs[0]["source"] == "shrapnel"
    assert read.source_refs[0]["object_id"] == "101"
    assert shrapnel_fact_attribute_true(
        [_fact()], "asset:poc:1", "active", _AS_OF
    ) is True
    assert shrapnel_fact_matches(
        [_fact()], "asset:poc:1", "ratio", _AS_OF, 0.75
    ) is True


def test_in_memory_fails_closed_and_refuses_identity_as_data() -> None:
    facts = [_fact()]
    assert read_shrapnel_fact_attribute(
        facts, "", "active", _AS_OF
    ).reason == "asset_id is required"
    assert read_shrapnel_fact_attribute(
        facts, "asset:poc:1", "", _AS_OF
    ).reason == "attribute_name is required"
    assert read_shrapnel_fact_attribute(
        facts, "asset:poc:1", "asset_id", _AS_OF
    ).reason == "asset_id_is_reserved_identity"
    assert read_shrapnel_fact_attribute(
        facts, "asset:poc:1", "active", None
    ).reason == "as_of is required"

    unknown = read_shrapnel_fact_attribute(
        facts, "asset:missing", "active", _AS_OF
    )
    assert unknown.status == "unknown"
    assert unknown.reason == "shrapnel_fact_not_found"

    missing = read_shrapnel_fact_attribute(
        facts, "asset:poc:1", "joined", _AS_OF
    )
    assert missing.status == "unavailable"
    assert missing.reason == "required_field_missing"

    unmapped = read_shrapnel_fact_attribute(
        [_fact(codes={"asset_id": 2, "active": 4})], "asset:poc:1", "ratio", _AS_OF
    )
    assert unmapped.status == "refusal"
    assert unmapped.reason == "attribute_not_mapped"

    mismatch = read_shrapnel_fact_attribute(
        [_fact(active="yes")], "asset:poc:1", "active", _AS_OF
    )
    assert mismatch.status == "unavailable"
    assert mismatch.reason == "attribute_metadata_mismatch"

    ambiguous = read_shrapnel_fact_attribute(
        [_fact(), _fact(object_id="102")], "asset:poc:1", "active", _AS_OF
    )
    assert ambiguous.status == "unavailable"
    assert ambiguous.reason == "ambiguous_shrapnel_membership"


def test_in_memory_temporal_boundary_is_fail_closed() -> None:
    later = datetime(2026, 9, 11, tzinfo=timezone.utc)
    stale = read_shrapnel_fact_attribute(
        [_fact(created_at=later)], "asset:poc:1", "active", _AS_OF
    )
    assert stale.status == "stale"
    assert stale.reason == "shrapnel_fact_not_effective_at_as_of"


def test_in_memory_assertion_mirrors_db_dispositions() -> None:
    positive = evaluate_shrapnel_fact_assertion(
        [_fact()], "asset:poc:1", "active", _AS_OF, True
    )
    assert positive.disposition == "Asserted"
    assert positive.matches is True

    negative = evaluate_shrapnel_fact_assertion(
        [_fact()], "asset:poc:1", "active", _AS_OF, False
    )
    assert negative.disposition == "Rejected"
    assert negative.matches is False

    unresolved = evaluate_shrapnel_fact_assertion(
        [_fact()], "asset:poc:1", "joined", _AS_OF, True
    )
    assert unresolved.disposition == "Rejected"
    assert unresolved.read.resolved is False


def test_known_divergences_and_decisions_are_recorded() -> None:
    assert len(SHRAPNEL_CONCEPT_BRIDGE_DIVERGENCES) >= 3
    assert isinstance(SHRAPNEL_POC_FIELDS, tuple)
    assert "asset_id" not in SHRAPNEL_POC_FIELDS
    assert _POC_DECISIONS.exists()
    body = _POC_DECISIONS.read_text(encoding="utf-8")
    assert "option (b)" in body.lower()
    assert "not implemented" in body.lower()
    assert "divergence" in body.lower()


# ── DB evaluation path ───────────────────────────────────────────────────────


@pytest.mark.skipif(psycopg2 is None, reason="psycopg2 is not installed")
def test_db_readthrough_membership_and_proposition_evaluation() -> None:
    try:
        conn = psycopg2.connect(_DSN)
    except Exception as exc:  # pragma: no cover - depends on local services
        pytest.skip(f"PostgreSQL is unavailable: {exc}")

    conn.autocommit = False
    cur = conn.cursor()
    asset_id = f"asset:poc:0015:{uuid.uuid4()}"
    suffix = uuid.uuid4().hex[:10]
    active_field = f"__poc_active_{suffix}"
    ratio_field = f"__poc_ratio_{suffix}"
    object_id: Optional[int] = None
    try:
        cur.execute(_migration_body(_SHRAPNEL_VIEW_MIGRATION))
        cur.execute(
            "SELECT to_regprocedure('resolution.sync_shrapnel_field(bigint)') IS NOT NULL"
        )
        if not cur.fetchone()[0]:
            cur.execute(_migration_body(_V37_MIGRATION))
        cur.execute(_migration_body(_V40_MIGRATION))

        # Bounded option-(a) projection: asset_id is reserved identity and the
        # declared POC attributes are mapped on the single ShrapnelFact concept.
        cur.execute(
            "SELECT attribute_name, value_type FROM resolution.shrapnel_fact_poc_attributes()"
        )
        projection = dict(cur.fetchall())
        assert projection.get("asset_id") == "text"

        # Disable the authoritative metadata trigger only for fixture inserts;
        # the sync is then called explicitly below (rollback-scoped fixture).
        cur.execute("ALTER TABLE shrapnel.field DISABLE TRIGGER USER")

        def add_field(property_name: str, type_code: int) -> int:
            cur.execute(
                """
                INSERT INTO shrapnel.field
                    (is_calculated, field_index, label, name, property_name, field_type_code)
                VALUES (false, 0, %s, %s, %s, %s)
                ON CONFLICT (property_name) DO UPDATE
                    SET property_name = EXCLUDED.property_name
                RETURNING id
                """,
                (property_name, property_name, property_name, type_code),
            )
            return cur.fetchone()[0]

        def add_value(object_id: int, field_id: int, type_code: int, value_sql: str, value: Any) -> None:
            cur.execute(
                "INSERT INTO shrapnel.value (value_type_code) VALUES (%s) RETURNING id",
                (type_code,),
            )
            value_id = cur.fetchone()[0]
            cur.execute(value_sql, (value_id, value))
            cur.execute(
                """
                INSERT INTO shrapnel.object_attribute_value (object_id, field_id, value_id)
                VALUES (%s, %s, %s)
                """,
                (object_id, field_id, value_id),
            )

        asset_field_id = add_field("asset_id", 2)
        active_field_id = add_field(active_field, 4)
        ratio_field_id = add_field(ratio_field, 3)

        cur.execute("INSERT INTO shrapnel.object_instance DEFAULT VALUES RETURNING id, created_at")
        object_id, object_created_at = cur.fetchone()

        add_value(object_id, asset_field_id, 2, "INSERT INTO shrapnel.value_string (id, value) VALUES (%s, %s)", asset_id)
        add_value(object_id, active_field_id, 4, "INSERT INTO shrapnel.value_boolean (id, value) VALUES (%s, %s)", True)
        add_value(object_id, ratio_field_id, 3, "INSERT INTO shrapnel.value_double (id, value) VALUES (%s, %s)", 0.75)

        # Map the fixture fields through the authoritative v37 path.
        cur.execute("SELECT resolution.sync_shrapnel_field(%s)", (active_field_id,))
        cur.execute("SELECT resolution.sync_shrapnel_field(%s)", (ratio_field_id,))
        cur.execute("ALTER TABLE shrapnel.field ENABLE TRIGGER USER")

        cur.execute("SELECT now()")
        as_of = cur.fetchone()[0]

        # Live read-through, typed value, no copy into concept_attribute_value.
        cur.execute(
            "SELECT resolution.read_shrapnel_fact_attribute(%s, %s, %s)",
            (asset_id, active_field, as_of),
        )
        read = cur.fetchone()[0]
        assert read["status"] == "resolved"
        assert read["value"] is True
        assert read["value_type"] == "boolean"
        assert read["source_refs"][0]["object_id"] == object_id

        cur.execute(
            """
            SELECT cav.id
            FROM resolution.concept_attribute_value cav
            JOIN resolution.concept_attribute ca ON ca.id = cav.attribute_id
            WHERE ca.name = %s
            """,
            (active_field,),
        )
        assert cur.fetchall() == []

        # asset_id is identity, never a data read.
        cur.execute(
            "SELECT resolution.read_shrapnel_fact_attribute(%s, 'asset_id', %s)",
            (asset_id, as_of),
        )
        assert cur.fetchone()[0]["reason"] == "asset_id_is_reserved_identity"

        cur.execute(
            "SELECT resolution.read_shrapnel_fact_attribute(%s, %s, %s)",
            (f"asset:missing:{uuid.uuid4()}", active_field, as_of),
        )
        assert cur.fetchone()[0]["status"] == "unknown"

        cur.execute(
            "SELECT resolution.read_shrapnel_fact_attribute(%s, %s, %s)",
            (asset_id, "joined", as_of),
        )
        missing = cur.fetchone()[0]
        assert missing["status"] == "unavailable"
        assert missing["reason"] in {"required_field_missing", "attribute_not_mapped"}

        # Compiler metadata is registered.
        cur.execute(
            "SELECT function_name, arg_count, return_type FROM resolution.function_binding "
            "WHERE function_name IN ('shrapnel_fact_attribute','shrapnel_fact_attribute_true','shrapnel_fact_matches')"
        )
        bindings = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
        assert bindings["shrapnel_fact_attribute"] == (3, "jsonb")
        assert bindings["shrapnel_fact_attribute_true"] == (3, "boolean")
        assert bindings["shrapnel_fact_matches"] == (4, "boolean")

        # End-to-end: a proposition assertion that draws on one Shrapnel fact.
        cur.execute("SELECT id FROM resolution.concept WHERE name = 'ShrapnelFact'")
        shrapnel_fact_concept_id = str(cur.fetchone()[0])
        cur.execute("SELECT id FROM resolution.semantic_type WHERE name = 'concept_membership'")
        membership_type_id = str(cur.fetchone()[0])
        cur.execute("SELECT resolution.shrapnel_subject_uuid(%s)", (asset_id,))
        subject_uuid = str(cur.fetchone()[0])

        def make_proposition(title: str) -> Any:
            proposition_id = str(uuid.uuid4())
            cur.execute(
                """
                INSERT INTO resolution.proposition
                    (id, title, description, asset_concept_id, subject_entity_id, semantic_type_id)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    proposition_id,
                    title,
                    "Rollback-scoped plan 0015 POC proposition",
                    shrapnel_fact_concept_id,
                    subject_uuid,
                    membership_type_id,
                ),
            )
            return proposition_id

        positive_id = make_proposition("POC: shrapnel active is true")
        cur.execute(
            "SELECT resolution.bind_shrapnel_fact_assertion(%s, %s, %s, %s, %s::jsonb)",
            (positive_id, asset_id, active_field, as_of, "true"),
        )
        cur.execute(
            "SELECT disposition FROM resolution.evaluate_proposition(%s, 'manual', NULL)",
            (positive_id,),
        )
        positive_disposition = cur.fetchone()[0]
        assert positive_disposition == "Asserted"

        negative_id = make_proposition("POC: shrapnel active is false")
        cur.execute(
            "SELECT resolution.bind_shrapnel_fact_assertion(%s, %s, %s, %s, %s::jsonb)",
            (negative_id, asset_id, active_field, as_of, "false"),
        )
        cur.execute(
            "SELECT disposition FROM resolution.evaluate_proposition(%s, 'manual', NULL)",
            (negative_id,),
        )
        negative_disposition = cur.fetchone()[0]
        assert negative_disposition in {"Asserted", "Disputed", "Rejected"}
        assert negative_disposition == "Rejected"

        # Membership is a Proposition, not a binding table: get-or-create is
        # idempotent, bitemporal columns are inherited, and a second
        # membership proposition for the same subject+concept is allowed.
        cur.execute(
            "SELECT resolution.ensure_concept_membership_proposition(%s, 'ShrapnelFact', %s)",
            (asset_id, as_of),
        )
        membership_one = str(cur.fetchone()[0])
        cur.execute(
            "SELECT resolution.ensure_concept_membership_proposition(%s, 'ShrapnelFact', %s)",
            (asset_id, as_of),
        )
        membership_two = str(cur.fetchone()[0])
        assert membership_one == membership_two
        cur.execute(
            """
            SELECT p.semantic_type_id = %s,
                   p.valid_from IS NOT NULL,
                   p.valid_until IS NOT NULL,
                   p.recorded_on_dt IS NOT NULL,
                   p.recorded_until_dt IS NOT NULL
            FROM resolution.proposition p
            WHERE p.id = %s
            """,
            (membership_type_id, membership_one),
        )
        assert cur.fetchone() == (True, True, True, True, True)
        cur.execute(
            """
            INSERT INTO resolution.proposition
                (title, description, asset_concept_id, subject_entity_id, semantic_type_id)
            VALUES ('duplicate membership allowed', 'multiplicity POC', %s, %s, %s)
            """,
            (shrapnel_fact_concept_id, subject_uuid, membership_type_id),
        )
        cur.execute(
            "SELECT count(*) FROM resolution.proposition WHERE subject_entity_id = %s AND asset_concept_id = %s",
            (subject_uuid, shrapnel_fact_concept_id),
        )
        assert cur.fetchone()[0] >= 2

        # ── Cross-path parity: same fixture through the in-memory path ──────
        fact = ShrapnelObjectFact(
            object_id=str(object_id),
            attributes={"asset_id": asset_id, active_field: True, ratio_field: 0.75},
            field_type_codes={"asset_id": 2, active_field: 4, ratio_field: 3},
            created_at=object_created_at,
        )
        memory_read = read_shrapnel_fact_attribute(
            [fact], asset_id, active_field, as_of.isoformat()
        )
        assert memory_read.status == read["status"]
        assert memory_read.value == read["value"]
        assert memory_read.value_type == read["value_type"]
        memory_assertion = evaluate_shrapnel_fact_assertion(
            [fact], asset_id, active_field, as_of.isoformat(), True
        )
        assert memory_assertion.disposition == positive_disposition
    finally:
        conn.rollback()
        cur.close()
        conn.close()
