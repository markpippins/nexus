# Shrapnel → Resolution concept bridge — POC decisions (plan 0015)

This note records the bounded proof of the seam implemented by:

- `typescript/shrapnel/migrations/0011_resolution_fact_view.sql` — live,
  read-only EAV projection (`shrapnel.resolution_fact_view`) and the closed
  `shrapnel.value_type_name(field_type_code)` mapping.
- `schemas/migrations/resolution/resolution_migration_v40_shrapnel_concept_bridge_poc.sql`
  — `ShrapnelFact` concept-attribute mapping, read-through functions,
  `function_binding` rows, membership propositions, assertion binder.
- `python/SOLScript/solscript/shrapnel_concept_bridge.py` — the in-memory
  interpreter-side read/assertion path.
- `python/SOLScript/tests/test_shrapnel_concept_bridge.py` — both paths and
  their parity.

## Decision: option (a) for the POC

All mapped Shrapnel data fields live as attributes on the single
`ShrapnelFact` concept:

```
resolution.concept  ShrapnelFact
  ├─ asset_id        text      (reserved identity)
  ├─ age             bigint
  ├─ ratio           double precision
  ├─ profile         jsonb
  ├─ active          boolean
  └─ joined          timestamptz
```

`asset_id` is the reserved identity attribute. It maps to a
`concept_attribute` so the shape is discoverable, but
`resolution.read_shrapnel_fact_attribute` refuses to return it as a data
column (`asset_id_is_reserved_identity`). Identity is the join key, not a
payload value.

The field set is deliberately bounded (`resolution.shrapnel_poc_fields()`);
it is not the generic strategy. `resolution.shrapnel_fact_poc_attributes()`
exposes the projection.

## Option (b) — evaluated, not implemented

Option (b) would attach each mapped field to the membership Concept rather
than to `ShrapnelFact` (i.e. attributes are contextual to the
object-instance → Concept membership). It is the correct generalization when
the same Shrapnel field means different things under different concepts
(polymorphic attribute semantics), because the membership proposition then
owns the attribute interpretation.

It is **not** implemented in the POC because:

1. It requires a membership Concept per asserted classification and a rule
   for disambiguating overlapping memberships — beyond a one-concept POC.
2. The POC's purpose is to prove the *read seam*, not the final attribute
   ownership model. Option (a) keeps the seam observable with one concept.
3. Option (a) can be migrated to option (b) additively later: field metadata
   stays on `ShrapnelFact`, while membership-scoped attributes become
   additional `concept_attribute` rows on the membership Concept.

The membership/lifecycle model itself is already option-(b)-ready: membership
is modelled as `resolution.proposition` rows with
`semantic_type = 'concept_membership'`, inheriting bitemporal columns and the
disposition lifecycle. No `*_binding` table is introduced.

## Closed field-type mapping

Derived from authoritative `shrapnel.field_type`:

| `field_type_code` | `value_type` |
|---|---|
| 1 | `bigint` |
| 2 | `text` |
| 3 | `double precision` |
| 4 | `boolean` |
| 5 | `timestamptz` |
| 6 | `jsonb` |
| 7 | `uuid` |

Unsupported codes produce `NULL` from `shrapnel.value_type_name()` and the
read path fails closed. `resolution.sync_shrapnel_field` (v37) uses the same
map when it get-or-creates `concept_attribute` rows.

## Read-through, not copy

`resolution.read_shrapnel_fact_attribute(asset_id, attribute_name, as_of)`
selects from `shrapnel.resolution_fact_view`, a live join over
`object_instance` → `object_attribute_value` → `field` → `value`/`value_<type>`.
There is no write to `resolution.concept_attribute_value`; the tests assert
that the fixture attribute has zero rows there before and after a read.

Statuses are explicit and fail closed: `resolved`, `unknown`, `stale`,
`unavailable`, `refusal`.

## End-to-end proposition evaluation

`resolution.bind_shrapnel_fact_assertion(...)` attaches a single
`function_call` expression (`shrapnel_fact_matches`) as a rule assertion.
`resolution.evaluate_proposition` compiles it through `compile_root` and
executes it against the live EAV view. The result is a non-null disposition
(`Asserted` / `Rejected`; `Disputed` is reserved for relational checks in the
evaluator).

## DB path vs in-memory interpreter path — recorded divergence

Both paths are exercised by the POC tests. Known, intentional divergence:

1. **Type vocabulary.** The DB path returns PostgreSQL `value_type` names
   (`bigint`, `double precision`, `timestamptz`, …). The SOLScript bridge
   vocabulary is abstract (`integer`, `numeric`, `timestamp`, …). The mapping
   is explicit and lossless:
   `bigint→integer`, `text→text`, `double precision→numeric`,
   `boolean→boolean`, `timestamptz→timestamp`, `jsonb→jsonb`, `uuid→uuid`.
2. **Temporal boundary.** The DB path uses `object_instance.created_at`
   because the Shrapnel EAV store has no `valid_from`/`valid_until`. The
   in-memory bridge can honour explicit `valid_from`/`valid_until` when the
   caller supplies them. For EAV-backed facts the two agree; for
   caller-supplied temporal facts the in-memory path is strictly richer.
3. **Disposition on unreadable fact.** Both paths fail closed. The DB
   evaluator turns an unresolved `false` into `Rejected`; the in-memory
   helper mirrors that (`Asserted` only on resolved-and-equal, else
   `Rejected`).

No other divergence is asserted; the parity test checks positive and negative
cases against the same fixtures.
