-- =============================================================================
-- MIGRATION: resolution v40 — Shrapnel concept bridge POC (option (a))
--
-- Purpose (plan 0015):
--   Prove the seam that lets a DB-side Resolution proposition reach a
--   Shrapnel-sourced fact end-to-end, without copying EAV instance values
--   into resolution.concept_attribute_value.
--
-- Model (option (a), bounded POC):
--   * One concept: ShrapnelFact.
--   * A handful of Shrapnel fields are mapped to ShrapnelFact
--     concept_attribute rows (get-or-create by name) using v37's replayable
--     sync. asset_id is the reserved identity attribute, not a data column.
--   * A closed field_type_code -> value_type mapping
--     (1 bigint, 2 text, 3 double precision, 4 boolean, 5 timestamptz,
--      6 jsonb, 7 uuid) is owned by shrapnel.value_type_name() (0011).
--   * A function_binding reads the Shrapnel EAV value tables live through
--     shrapnel.resolution_fact_view (0011). Nothing is copied.
--   * resolution.evaluate_proposition can evaluate an assertion built from
--     that binding; the assertion draws on exactly one Shrapnel fact.
--
-- Membership:
--   object_instance -> Concept membership is modelled as Resolution
--   Propositions with semantic_type='concept_membership'. The bitemporal
--   columns (valid_from/valid_until/recorded_on_dt/recorded_until_dt) and the
--   disposition lifecycle (disposition_value_id) are inherited from the
--   existing proposition table. Multiplicity is allowed by design: there is
--   deliberately NO unique index on (subject, concept). This migration does
--   NOT add a *_binding table.
--
-- Option (b) — attributes on the membership Concept — is evaluated in
--   shrapnel_bridge_poc.md as the generalization; it is NOT implemented here.
--
-- Dependencies: v36 (compile_root function-call root support), v37
--   (sync_shrapnel_field), and shrapnel migration 0011 (fact view +
--   value_type_name). All are idempotent; this migration is too.
-- =============================================================================

BEGIN;

-- ── One concept: ShrapnelFact ────────────────────────────────────────────────
INSERT INTO resolution.concept (name, description)
VALUES (
    'ShrapnelFact',
    'A Shrapnel EAV object_instance; identity is the reserved asset_id attribute.'
)
ON CONFLICT (name) DO NOTHING;

-- Reserved identity attribute. asset_id identifies the Shrapnel object and is
-- never returned as a regular read-through data column.
INSERT INTO resolution.concept_attribute
    (concept_id, name, description, value_type, is_state_attribute)
SELECT c.id,
       'asset_id',
       'Reserved identity of a Shrapnel object_instance (not a data column).',
       'text',
       false
FROM resolution.concept c
WHERE c.name = 'ShrapnelFact'
  AND c.expired_at IS NULL
ON CONFLICT (concept_id, name) DO NOTHING;

DO $guard$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM resolution.concept_attribute ca
        JOIN resolution.concept c ON c.id = ca.concept_id
        WHERE c.name = 'ShrapnelFact'
          AND ca.name = 'asset_id'
          AND ca.value_type = 'text'
    ) THEN
        RAISE EXCEPTION
            'ShrapnelFact.asset_id is not the expected text identity attribute';
    END IF;
END;
$guard$;

-- ── Bounded POC field allow-list (option (a)) ────────────────────────────────
-- Only a handful of fields are mapped for the POC. This is a declared
-- projection, not the full generic strategy. asset_id is handled separately
-- as identity.
CREATE OR REPLACE FUNCTION resolution.shrapnel_poc_fields()
RETURNS text[]
LANGUAGE sql
IMMUTABLE
AS $function$
    SELECT ARRAY['age', 'ratio', 'profile', 'active', 'joined']::text[];
$function$;

COMMENT ON FUNCTION resolution.shrapnel_poc_fields() IS
    'Bounded ShrapnelFact data-field allow-list for the plan 0015 POC. asset_id is the reserved identity and is not included.';

-- Get-or-create the mapped concept_attribute rows using the v37 replayable
-- metadata sync. Existing rows are verified (not silently reshaped).
DO $mapping$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT f.id, f.property_name
        FROM shrapnel.field f
        WHERE f.property_name = ANY (resolution.shrapnel_poc_fields())
          AND f.property_name <> 'asset_id'
        ORDER BY f.id
    LOOP
        PERFORM resolution.sync_shrapnel_field(r.id);
    END LOOP;
END;
$mapping$;

CREATE OR REPLACE FUNCTION resolution.shrapnel_fact_poc_attributes()
RETURNS TABLE (
    attribute_name text,
    value_type     text,
    is_identity    boolean
)
LANGUAGE sql
STABLE
AS $function$
    SELECT ca.name,
           ca.value_type,
           ca.name = 'asset_id'
    FROM resolution.concept_attribute ca
    JOIN resolution.concept c ON c.id = ca.concept_id
    WHERE c.name = 'ShrapnelFact'
      AND c.expired_at IS NULL
      AND (ca.name = 'asset_id' OR ca.name = ANY (resolution.shrapnel_poc_fields()))
    ORDER BY ca.name = 'asset_id' DESC, ca.name;
$function$;

COMMENT ON FUNCTION resolution.shrapnel_fact_poc_attributes() IS
    'The bounded ShrapnelFact attribute projection for the POC: reserved identity plus the declared data fields.';

-- ── Live EAV read-through (no copy) ──────────────────────────────────────────
-- Reads shrapnel.resolution_fact_view (0011), which is a live projection over
-- the authoritative EAV tables. This function never writes anything.
CREATE OR REPLACE FUNCTION resolution.read_shrapnel_fact_attribute(
    p_asset_id       text,
    p_attribute_name text,
    p_as_of          timestamptz
) RETURNS jsonb
LANGUAGE plpgsql
STABLE
AS $function$
DECLARE
    v_object_count integer;
    v_object_id    bigint;
    v_created_at   timestamptz;
    v_field_count  integer;
    v_value        jsonb;
    v_value_type   text;
    v_mapped_type  text;
    v_asserted_at  timestamptz;
BEGIN
    IF p_asset_id IS NULL OR btrim(p_asset_id) = '' THEN
        RETURN jsonb_build_object(
            'status', 'refusal',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'asset_id is required'
        );
    END IF;

    IF p_attribute_name IS NULL OR btrim(p_attribute_name) = '' THEN
        RETURN jsonb_build_object(
            'status', 'refusal',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'attribute_name is required'
        );
    END IF;

    -- asset_id is identity, never a read-through data attribute.
    IF p_attribute_name = 'asset_id' THEN
        RETURN jsonb_build_object(
            'status', 'refusal',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'asset_id_is_reserved_identity'
        );
    END IF;

    IF p_as_of IS NULL THEN
        RETURN jsonb_build_object(
            'status', 'refusal',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'reason', 'as_of is required'
        );
    END IF;

    -- Resolve identity against the authoritative asset_id EAV row.
    SELECT count(*), min(v.object_id), min(v.object_created_at)
    INTO v_object_count, v_object_id, v_created_at
    FROM shrapnel.resolution_fact_view v
    WHERE v.property_name = 'asset_id'
      AND v.value_json = to_jsonb(p_asset_id);

    IF v_object_count = 0 THEN
        RETURN jsonb_build_object(
            'status', 'unknown',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'shrapnel_fact_not_found'
        );
    END IF;

    IF v_object_count <> 1 THEN
        RETURN jsonb_build_object(
            'status', 'unavailable',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'ambiguous_shrapnel_membership'
        );
    END IF;

    -- The EAV store has no valid_until column; object_instance.created_at is
    -- the only temporal boundary available. A later object is stale, never
    -- silently visible.
    IF v_created_at > p_as_of THEN
        RETURN jsonb_build_object(
            'status', 'stale',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'shrapnel_fact_not_effective_at_as_of'
        );
    END IF;

    SELECT count(*), min(v.asserted_at)
    INTO v_field_count, v_asserted_at
    FROM shrapnel.resolution_fact_view v
    WHERE v.object_id = v_object_id
      AND v.property_name = p_attribute_name;

    IF v_field_count = 0 THEN
        RETURN jsonb_build_object(
            'status', 'unavailable',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'required_field_missing'
        );
    END IF;

    IF v_field_count <> 1 THEN
        RETURN jsonb_build_object(
            'status', 'unavailable',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'ambiguous_field_value'
        );
    END IF;

    SELECT v.value_json, v.value_type
    INTO v_value, v_value_type
    FROM shrapnel.resolution_fact_view v
    WHERE v.object_id = v_object_id
      AND v.property_name = p_attribute_name
    LIMIT 1;

    IF v_value IS NULL OR v_value_type IS NULL THEN
        RETURN jsonb_build_object(
            'status', 'unavailable',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'typed_value_missing'
        );
    END IF;

    -- The field must be mapped to the ShrapnelFact concept, and the declared
    -- concept_attribute type must agree with the authoritative EAV type.
    SELECT ca.value_type
    INTO v_mapped_type
    FROM resolution.concept_attribute ca
    JOIN resolution.concept c ON c.id = ca.concept_id
    WHERE c.name = 'ShrapnelFact'
      AND c.expired_at IS NULL
      AND ca.name = p_attribute_name
    LIMIT 1;

    IF v_mapped_type IS NULL THEN
        RETURN jsonb_build_object(
            'status', 'refusal',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'attribute_not_mapped'
        );
    END IF;

    IF v_mapped_type <> v_value_type THEN
        RETURN jsonb_build_object(
            'status', 'unavailable',
            'asset_id', p_asset_id,
            'attribute_name', p_attribute_name,
            'as_of', p_as_of,
            'reason', 'attribute_metadata_mismatch'
        );
    END IF;

    RETURN jsonb_build_object(
        'status', 'resolved',
        'asset_id', p_asset_id,
        'attribute_name', p_attribute_name,
        'as_of', p_as_of,
        'value', v_value,
        'value_type', v_value_type,
        'source_refs', jsonb_build_array(
            jsonb_build_object(
                'source', 'shrapnel',
                'object_id', v_object_id,
                'field', p_attribute_name,
                'asserted_at', v_asserted_at,
                'object_created_at', v_created_at,
                'as_of', p_as_of
            )
        ),
        'reason', 'bridge_read_resolved'
    );
END;
$function$;

COMMENT ON FUNCTION resolution.read_shrapnel_fact_attribute(text, text, timestamptz) IS
    'Read-only typed read-through of one mapped ShrapnelFact attribute via the live EAV view. Shrapnel remains authoritative; no value is copied into Resolution.';

CREATE OR REPLACE FUNCTION resolution.shrapnel_fact_attribute_true(
    p_asset_id       text,
    p_attribute_name text,
    p_as_of          timestamptz
) RETURNS boolean
LANGUAGE plpgsql
STABLE
AS $function$
DECLARE
    v_read jsonb;
BEGIN
    v_read := resolution.read_shrapnel_fact_attribute(
        p_asset_id, p_attribute_name, p_as_of
    );
    RETURN v_read->>'status' = 'resolved'
       AND v_read->'value' = 'true'::jsonb;
END;
$function$;

COMMENT ON FUNCTION resolution.shrapnel_fact_attribute_true(text, text, timestamptz) IS
    'Fail-closed boolean projection: only a resolved JSON boolean true returns true.';

CREATE OR REPLACE FUNCTION resolution.shrapnel_fact_matches(
    p_asset_id       text,
    p_attribute_name text,
    p_as_of          timestamptz,
    p_expected       jsonb
) RETURNS boolean
LANGUAGE plpgsql
STABLE
AS $function$
DECLARE
    v_read jsonb;
BEGIN
    v_read := resolution.read_shrapnel_fact_attribute(
        p_asset_id, p_attribute_name, p_as_of
    );
    RETURN v_read->>'status' = 'resolved'
       AND (v_read->'value') IS NOT DISTINCT FROM p_expected;
END;
$function$;

COMMENT ON FUNCTION resolution.shrapnel_fact_matches(text, text, timestamptz, jsonb) IS
    'Fail-closed typed equality predicate used by Resolution proposition assertions.';

-- ── Compiler bindings ────────────────────────────────────────────────────────
INSERT INTO resolution.function_binding
    (function_name, sql_template, arg_count, return_type, notes)
VALUES
    (
        'shrapnel_fact_attribute',
        'resolution.read_shrapnel_fact_attribute(%s, %s, %s)',
        3,
        'jsonb',
        'v40 live ShrapnelFact read-through; args are asset_id, mapped attribute_name, as_of'
    ),
    (
        'shrapnel_fact_attribute_true',
        'resolution.shrapnel_fact_attribute_true(%s, %s, %s)',
        3,
        'boolean',
        'v40 fail-closed boolean projection of one mapped ShrapnelFact attribute'
    ),
    (
        'shrapnel_fact_matches',
        'resolution.shrapnel_fact_matches(%s, %s, %s, %s)',
        4,
        'boolean',
        'v40 fail-closed typed equality assertion over one mapped ShrapnelFact attribute'
    )
ON CONFLICT (function_name) DO UPDATE SET
    sql_template = EXCLUDED.sql_template,
    arg_count = EXCLUDED.arg_count,
    return_type = EXCLUDED.return_type,
    notes = EXCLUDED.notes;

-- ── Membership as propositions (no *_binding table) ──────────────────────────
INSERT INTO resolution.semantic_type (name, description)
VALUES (
    'concept_membership',
    'An object_instance is asserted to instantiate a Concept. Multiplicity and the disposition lifecycle are first-class.'
)
ON CONFLICT (name) DO NOTHING;

-- Deterministic subject identity for a Shrapnel object. object_instance.id is
-- a bigint while proposition.subject_entity_id is a uuid; the POC derives a
-- stable uuid from the reserved asset_id without inventing a new table.
CREATE OR REPLACE FUNCTION resolution.shrapnel_subject_uuid(p_asset_id text)
RETURNS uuid
LANGUAGE sql
IMMUTABLE
AS $function$
    SELECT (
        substr(h, 1, 8) || '-' ||
        substr(h, 9, 4) || '-5' ||
        substr(h, 14, 3) || '-8' ||
        substr(h, 18, 3) || '-' ||
        substr(h, 21, 12)
    )::uuid
    FROM (SELECT md5('shrapnel-subject:' || coalesce(p_asset_id, '')) AS h) s;
$function$;

COMMENT ON FUNCTION resolution.shrapnel_subject_uuid(text) IS
    'Stable uuid derived from the reserved Shrapnel asset_id for proposition.subject_entity_id (POC identity mapping).';

-- Get-or-create one membership proposition for (asset_id, concept). The
-- proposition table has no unique constraint on (subject, concept): extra
-- membership propositions are allowed (bitemporal / disposition lifecycle),
-- and this helper simply reuses the oldest existing one for idempotent POC
-- setup.
CREATE OR REPLACE FUNCTION resolution.ensure_concept_membership_proposition(
    p_asset_id      text,
    p_concept_name  text,
    p_valid_from    timestamptz DEFAULT now()
) RETURNS uuid
LANGUAGE plpgsql
AS $function$
DECLARE
    v_concept_id uuid;
    v_semantic_id uuid;
    v_subject_id uuid;
    v_proposition_id uuid;
BEGIN
    IF p_asset_id IS NULL OR btrim(p_asset_id) = '' THEN
        RAISE EXCEPTION 'asset_id is required';
    END IF;

    IF p_concept_name IS NULL OR btrim(p_concept_name) = '' THEN
        RAISE EXCEPTION 'concept_name is required';
    END IF;

    SELECT id INTO v_concept_id
    FROM resolution.concept
    WHERE name = p_concept_name
      AND expired_at IS NULL
    LIMIT 1;

    IF v_concept_id IS NULL THEN
        RAISE EXCEPTION 'concept % is not registered', p_concept_name;
    END IF;

    SELECT id INTO v_semantic_id
    FROM resolution.semantic_type
    WHERE name = 'concept_membership';

    IF v_semantic_id IS NULL THEN
        RAISE EXCEPTION 'semantic_type concept_membership is not registered';
    END IF;

    v_subject_id := resolution.shrapnel_subject_uuid(p_asset_id);

    SELECT id INTO v_proposition_id
    FROM resolution.proposition
    WHERE subject_entity_id = v_subject_id
      AND asset_concept_id = v_concept_id
      AND semantic_type_id = v_semantic_id
    ORDER BY created_at, id
    LIMIT 1;

    IF v_proposition_id IS NOT NULL THEN
        RETURN v_proposition_id;
    END IF;

    INSERT INTO resolution.proposition
        (title, description, asset_concept_id, subject_entity_id,
         semantic_type_id, valid_from)
    VALUES (
        'shrapnel asset ' || p_asset_id || ' is a ' || p_concept_name,
        'POC concept-membership proposition; bitemporal columns and disposition lifecycle are inherited from resolution.proposition.',
        v_concept_id,
        v_subject_id,
        v_semantic_id,
        coalesce(p_valid_from, now())
    )
    RETURNING id INTO v_proposition_id;

    RETURN v_proposition_id;
END;
$function$;

COMMENT ON FUNCTION resolution.ensure_concept_membership_proposition(text, text, timestamptz) IS
    'Get-or-create a semantic_type=concept_membership Proposition for a Shrapnel object and Concept. No binding table is introduced.';

-- Build the end-to-end assertion for one Shrapnel fact. The expression is a
-- single function_call so evaluate_proposition can execute it through
-- compile_root without a concept_attribute_binding (the Shrapnel value is not
-- in a Resolution table).
CREATE OR REPLACE FUNCTION resolution.bind_shrapnel_fact_assertion(
    p_proposition_id uuid,
    p_asset_id       text,
    p_attribute_name text,
    p_as_of          timestamptz,
    p_expected       jsonb
) RETURNS uuid
LANGUAGE plpgsql
AS $function$
DECLARE
    v_concept_id  uuid;
    v_expression_id uuid;
    v_rule_id     uuid;
    v_literal_id  uuid;
    v_literals    text[];
    i             integer;
BEGIN
    IF p_proposition_id IS NULL THEN
        RAISE EXCEPTION 'proposition_id is required';
    END IF;

    SELECT id INTO v_concept_id
    FROM resolution.concept
    WHERE name = 'ShrapnelFact'
      AND expired_at IS NULL
    LIMIT 1;

    IF v_concept_id IS NULL THEN
        RAISE EXCEPTION 'ShrapnelFact concept is not registered';
    END IF;

    v_literals := ARRAY[
        p_asset_id,
        p_attribute_name,
        p_as_of::text,
        p_expected::text
    ];

    INSERT INTO resolution.expression
        (id, kind, function_name, return_type, label)
    VALUES (
        gen_random_uuid(),
        'function_call',
        'shrapnel_fact_matches',
        'boolean',
        'v40 shrapnel fact assertion'
    )
    RETURNING id INTO v_expression_id;

    FOR i IN 1..array_length(v_literals, 1) LOOP
        INSERT INTO resolution.expression (id, kind, literal_value, return_type)
        VALUES (gen_random_uuid(), 'literal', v_literals[i], 'text')
        RETURNING id INTO v_literal_id;

        INSERT INTO resolution.expression_operand
            (parent_expression_id, child_expression_id, position)
        VALUES (v_expression_id, v_literal_id, i);
    END LOOP;

    INSERT INTO resolution.rule
        (id, name, rule_type, expression_id, severity, concept_id)
    VALUES (
        gen_random_uuid(),
        'v40 shrapnel fact assertion: ' || p_attribute_name,
        'invariant',
        v_expression_id,
        'hard',
        v_concept_id
    )
    RETURNING id INTO v_rule_id;

    INSERT INTO resolution.proposition_assertion (proposition_id, rule_id)
    VALUES (p_proposition_id, v_rule_id)
    ON CONFLICT (proposition_id, rule_id) DO NOTHING;

    RETURN v_expression_id;
END;
$function$;

COMMENT ON FUNCTION resolution.bind_shrapnel_fact_assertion(uuid, text, text, timestamptz, jsonb) IS
    'Attach a fail-closed one-fact Shrapnel assertion (through function_binding shrapnel_fact_matches) to a Resolution proposition.';

COMMIT;
