-- V241 — Top-level WorkRequest creation guardrails.
--
-- Gap: resolution.work_request_create (V232) inserted an APPROVED top-level
-- WorkRequest for any non-empty created_by string, with no duplicate check
-- and no cap on independent root requests. Anyone with SQL/CLI access could
-- create unbounded roots or repeat the same open request.
--
-- This migration replaces resolution.work_request_create with the same
-- V232 signature and adds three guardrails for top-level creation:
--
--   1. Verify the creating role. p_created_by must name an enabled row in
--      resolution.work_request_creator_role. The table seeds planner and
--      architect, so those are the default authorized creators. Blank actor
--      still raises work_request_create: invalid_created_by; any other
--      non-authorized actor raises
--      work_request_create: creator_role_not_authorized.
--
--   2. Reject duplicate open requests. Before insert, the function computes
--      resolution.work_request_question_fingerprint(v_context, title,
--      description) and refuses with work_request_create: duplicate_request
--      when an open request exists for the same target role, same request
--      kind (IS NOT DISTINCT FROM), and same fingerprint. Open means
--      business_status NOT IN ('COMPLETED','CANCELLED') and consumed_at IS
--      NULL. Completed, cancelled, or consumed requests do not block a
--      later create; a different target role or different request kind is
--      not a duplicate.
--
--   3. Cap independent roots. resolution.work_request_root_limit holds one
--      global row (scope = 'global', default max_open_roots = 25, enabled =
--      true). An independent root is an open request that IS NOT a child in
--      an active caused_followup edge (edge_type = 'caused_followup' and
--      valid_until = 'infinity'). If the enabled cap is reached, creation
--      raises work_request_create: root_limit_reached. If the config row is
--      absent, the function falls back to enabled = true and max = 25.
--
-- Duplicate and root-cap checks run under
-- pg_advisory_xact_lock(hashtext('work_request_create:top_level')), so
-- concurrent top-level creates are serialized and cannot both pass the
-- checks. Existing V232 validation order and behavior are preserved for
-- title, target role, request kind, JSON shapes, acceptance criteria,
-- blank actor, objective derivation, and the APPROVED request plus
-- eligibility insert.
--
-- Existing plan/ticket pipeline is untouched. Only resolution.work_request,
-- resolution.work_request_edge, resolution.request_role_eligibility,
-- resolution.work_request_creator_role, resolution.work_request_root_limit,
-- and resolution.work_request_create / work_request_question_fingerprint
-- are read or written.
--
-- Additive and idempotent. No DROP, TRUNCATE, or DELETE.

BEGIN;

-- 1. Authorized top-level creator roles ------------------------------------

CREATE TABLE IF NOT EXISTS resolution.work_request_creator_role (
    role        text        PRIMARY KEY REFERENCES tackle.roles (name),
    enabled     boolean     NOT NULL DEFAULT true,
    updated_by  text,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO resolution.work_request_creator_role
    (role, enabled, updated_by)
VALUES
    ('planner', true, 'migration:V241'),
    ('architect', true, 'migration:V241')
ON CONFLICT (role) DO NOTHING;

-- 2. Independent-root cap ---------------------------------------------------

CREATE TABLE IF NOT EXISTS resolution.work_request_root_limit (
    scope            text        PRIMARY KEY CHECK (scope = 'global'),
    max_open_roots   integer     NOT NULL CHECK (max_open_roots >= 0),
    enabled          boolean     NOT NULL DEFAULT true,
    updated_by       text,
    updated_at       timestamptz NOT NULL DEFAULT now()
);

INSERT INTO resolution.work_request_root_limit
    (scope, max_open_roots, enabled, updated_by)
VALUES
    ('global', 25, true, 'migration:V241')
ON CONFLICT (scope) DO NOTHING;

-- 3. Guarded top-level create helper ---------------------------------------

CREATE OR REPLACE FUNCTION resolution.work_request_create(
    p_title text,
    p_description text,
    p_role text,
    p_request_kind text,
    p_context jsonb,
    p_constraints jsonb,
    p_acceptance_criteria jsonb,
    p_created_by text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_request_id uuid := gen_random_uuid();
    v_title text := btrim(COALESCE(p_title, ''));
    v_description text := NULLIF(btrim(COALESCE(p_description, '')), '');
    v_role text := btrim(COALESCE(p_role, ''));
    v_request_kind text := NULLIF(btrim(COALESCE(p_request_kind, '')), '');
    v_context jsonb := COALESCE(p_context, '{}'::jsonb);
    v_constraints jsonb := COALESCE(p_constraints, '{}'::jsonb);
    v_acceptance jsonb;
    v_actor text := NULLIF(btrim(COALESCE(p_created_by, '')), '');
    v_objective text;
    v_fingerprint text;
    v_duplicate_id uuid;
    v_limit_enabled boolean;
    v_max_open_roots integer;
    v_open_roots integer;
BEGIN
    IF v_title = '' THEN
        RAISE EXCEPTION 'work_request_create: invalid_title';
    END IF;
    IF v_role = ''
       OR NOT EXISTS (SELECT 1 FROM tackle.roles r WHERE r.name = v_role) THEN
        RAISE EXCEPTION 'work_request_create: role_unknown';
    END IF;
    IF v_request_kind IS NOT NULL
       AND NOT EXISTS (
           SELECT 1
             FROM resolution.request_kind_registry k
            WHERE k.request_kind = v_request_kind
       ) THEN
        RAISE EXCEPTION 'work_request_create: request_kind_unknown';
    END IF;
    IF jsonb_typeof(v_context) <> 'object' THEN
        RAISE EXCEPTION 'work_request_create: invalid_context';
    END IF;
    IF jsonb_typeof(v_constraints) <> 'object' THEN
        RAISE EXCEPTION 'work_request_create: invalid_constraints';
    END IF;

    v_acceptance := COALESCE(
        p_acceptance_criteria,
        v_context->'acceptance_criteria',
        '[]'::jsonb
    );
    IF jsonb_typeof(v_acceptance) <> 'array' THEN
        RAISE EXCEPTION 'work_request_create: invalid_acceptance_criteria';
    END IF;
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'work_request_create: invalid_created_by';
    END IF;

    -- Guardrail 1: the creating role must be an enabled authorized creator.
    IF NOT EXISTS (
        SELECT 1
          FROM resolution.work_request_creator_role cr
          JOIN tackle.roles r ON r.name = cr.role
         WHERE cr.role = v_actor
           AND cr.enabled
    ) THEN
        RAISE EXCEPTION 'work_request_create: creator_role_not_authorized';
    END IF;

    v_objective := NULLIF(btrim(COALESCE(v_context->>'objective', '')), '');
    IF v_objective IS NULL THEN
        v_objective := COALESCE(v_description, v_title);
    END IF;
    v_context := v_context || jsonb_build_object(
        'objective', v_objective,
        'acceptance_criteria', v_acceptance
    );
    v_fingerprint := resolution.work_request_question_fingerprint(
        v_context, v_title, v_description
    );

    -- Serialize top-level creates so duplicate and root-cap checks are atomic.
    PERFORM pg_advisory_xact_lock(hashtext('work_request_create:top_level'));

    -- Guardrail 2: reject a duplicate open top-level request.
    SELECT wr.id
      INTO v_duplicate_id
      FROM resolution.work_request wr
      JOIN resolution.request_role_eligibility e
        ON e.request_id = wr.id
       AND e.role = v_role
     WHERE wr.request_kind IS NOT DISTINCT FROM v_request_kind
       AND wr.business_status NOT IN ('COMPLETED', 'CANCELLED')
       AND wr.consumed_at IS NULL
       AND resolution.work_request_question_fingerprint(
               wr.context, wr.title, wr.description
           ) = v_fingerprint
     LIMIT 1;

    IF v_duplicate_id IS NOT NULL THEN
        RAISE EXCEPTION 'work_request_create: duplicate_request'
            USING DETAIL = 'existing_request_id=' || v_duplicate_id::text;
    END IF;

    -- Guardrail 3: cap open independent root WorkRequests.
    SELECT enabled, max_open_roots
      INTO v_limit_enabled, v_max_open_roots
      FROM resolution.work_request_root_limit
     WHERE scope = 'global';
    IF NOT FOUND THEN
        -- Fail safe: missing config means the default cap is active.
        v_limit_enabled := true;
        v_max_open_roots := 25;
    END IF;

    IF v_limit_enabled THEN
        SELECT count(*)
          INTO v_open_roots
          FROM resolution.work_request wr
         WHERE wr.business_status NOT IN ('COMPLETED', 'CANCELLED')
           AND wr.consumed_at IS NULL
           AND NOT EXISTS (
               SELECT 1
                 FROM resolution.work_request_edge e
                WHERE e.child_work_request_id = wr.id
                  AND e.edge_type = 'caused_followup'
                  AND e.valid_until = 'infinity'::timestamptz
           );

        IF v_open_roots >= v_max_open_roots THEN
            RAISE EXCEPTION 'work_request_create: root_limit_reached'
                USING DETAIL = 'open_independent_roots=' || v_open_roots
                    || ', max_open_roots=' || v_max_open_roots;
        END IF;
    END IF;

    INSERT INTO resolution.work_request
        (id, title, description, business_status, intent, context,
         constraints, created_by, request_kind, recorded_on_dt, updated_at)
    VALUES
        (v_request_id, v_title, v_description, 'APPROVED', NULL, v_context,
         v_constraints, v_actor, v_request_kind, now(), now());

    INSERT INTO resolution.request_role_eligibility (request_id, role)
    VALUES (v_request_id, v_role);

    RETURN v_request_id;
END;
$$;

-- Ledger the apply (idempotent).
DO $$
BEGIN
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger
            (schema_name, migration_label, description, applied_by)
        VALUES
            ('sql', 'V241__workrequest_top_level_guardrails',
             'Top-level WorkRequest creation guardrails: creator-role verification, duplicate open-request rejection, and open independent-root cap.',
             current_user)
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;

COMMIT;

-- Rollback sketch (not applied): remove the guarded work_request_create
-- function and replace it with the V232 body, then drop the two additive
-- config tables (resolution.work_request_creator_role and
-- resolution.work_request_root_limit) after confirming no callers depend on
-- them. Do not delete existing WorkRequests, eligibility rows, or edges.
