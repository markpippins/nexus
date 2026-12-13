-- ============================================================================
-- 0011_resolution_fact_view.sql
--
-- Read-only projection of the Shrapnel EAV store for the Resolution bridge
-- POC (plan 0015, option (a)).
--
-- PURPOSE
-- -------
-- Resolution propositions need to reach Shrapnel-sourced facts without
-- copying EAV instance values into resolution.concept_attribute_value. This
-- migration exposes one stable, typed view over the authoritative tables:
--
--   shrapnel.object_instance
--     -> shrapnel.object_attribute_value
--     -> shrapnel.field
--     -> shrapnel.value / value_<type>
--
-- The view is intentionally read-only. Shrapnel remains authoritative for
-- field definitions, type codes, and instance values. Resolution owns only
-- the read contract and the concept-attribute metadata that names a field.
--
-- TYPE MAPPING (closed, 1:1)
-- --------------------------
--   field_type_code 1 -> bigint
--   field_type_code 2 -> text
--   field_type_code 3 -> double precision
--   field_type_code 4 -> boolean
--   field_type_code 5 -> timestamptz
--   field_type_code 6 -> jsonb
--   field_type_code 7 -> uuid
--
-- Unsupported codes yield NULL from shrapnel.value_type_name(); the view
-- still exposes the row but leaves value_json NULL so consumers fail closed
-- rather than guessing a cast.
--
-- Idempotent: CREATE OR REPLACE (view + function). Safe to re-run.
-- ============================================================================

CREATE OR REPLACE FUNCTION shrapnel.value_type_name(p_field_type_code smallint)
RETURNS text
LANGUAGE sql
IMMUTABLE
AS $function$
    SELECT CASE p_field_type_code
        WHEN 1 THEN 'bigint'
        WHEN 2 THEN 'text'
        WHEN 3 THEN 'double precision'
        WHEN 4 THEN 'boolean'
        WHEN 5 THEN 'timestamptz'
        WHEN 6 THEN 'jsonb'
        WHEN 7 THEN 'uuid'
        ELSE NULL
    END;
$function$;

COMMENT ON FUNCTION shrapnel.value_type_name(smallint) IS
    'Closed 1:1 mapping from shrapnel.field_type_code to the Resolution value_type vocabulary. NULL for unsupported codes (fail closed).';

CREATE OR REPLACE VIEW shrapnel.resolution_fact_view AS
SELECT
    oi.id                         AS object_id,
    oi.created_at                 AS object_created_at,
    oav.id                        AS object_attribute_value_id,
    oav.created_at                AS asserted_at,
    f.id                          AS field_id,
    f.property_name               AS property_name,
    f.field_type_code             AS field_type_code,
    shrapnel.value_type_name(f.field_type_code) AS value_type,
    v.id                          AS value_id,
    v.value_type_code             AS value_type_code,
    CASE f.field_type_code
        WHEN 1 THEN to_jsonb(vl.value)
        WHEN 2 THEN to_jsonb(vs.value)
        WHEN 3 THEN to_jsonb(vd.value)
        WHEN 4 THEN to_jsonb(vb.value)
        WHEN 5 THEN to_jsonb(vt.value)
        WHEN 6 THEN vj.value
        WHEN 7 THEN to_jsonb(vu.value)
        ELSE NULL
    END                           AS value_json
FROM shrapnel.object_instance oi
JOIN shrapnel.object_attribute_value oav
  ON oav.object_id = oi.id
JOIN shrapnel.field f
  ON f.id = oav.field_id
JOIN shrapnel.value v
  ON v.id = oav.value_id
LEFT JOIN shrapnel.value_long vl
  ON f.field_type_code = 1 AND vl.id = v.id
LEFT JOIN shrapnel.value_string vs
  ON f.field_type_code = 2 AND vs.id = v.id
LEFT JOIN shrapnel.value_double vd
  ON f.field_type_code = 3 AND vd.id = v.id
LEFT JOIN shrapnel.value_boolean vb
  ON f.field_type_code = 4 AND vb.id = v.id
LEFT JOIN shrapnel.value_timestamp vt
  ON f.field_type_code = 5 AND vt.id = v.id
LEFT JOIN shrapnel.value_jsonb vj
  ON f.field_type_code = 6 AND vj.id = v.id
LEFT JOIN shrapnel.value_uuid vu
  ON f.field_type_code = 7 AND vu.id = v.id;

COMMENT ON VIEW shrapnel.resolution_fact_view IS
    'Read-only, typed projection of the Shrapnel EAV store for the Resolution concept bridge. No values are copied; every row is read live from the authoritative tables.';
