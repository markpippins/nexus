-- V232 — Role-targeted WorkRequest creation helper.
--
-- Plan record: c85fe1ea-0baa-4f88-a976-b7aa76b9eba4
-- First proof build plan: docs/workrequest-first-proof-build-plan.md
--
-- Adds one SQL helper that creates an APPROVED resolution.work_request and
-- its resolution.request_role_eligibility row in one atomic call. This lets an
-- architect seed the WorkRequest CLI lane queue without hand-written SQL.
--
-- Validation uses the existing registries:
--   * p_role must exist in tackle.roles.
--   * p_request_kind, when provided, must exist in
--     resolution.request_kind_registry. NULL is preserved as NULL (V219:
--     absent is not a value).
--   * context and constraints must be JSON objects.
--   * acceptance_criteria must be a JSON array when provided.
--
-- The helper writes only resolution.work_request and
-- resolution.request_role_eligibility. It never reads or writes
-- nebula.implementation_plans, vision.tickets, or execution.requests.
-- Additive only: no DROP, TRUNCATE, or DELETE. Idempotent via CREATE OR REPLACE.

BEGIN;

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

    v_objective := NULLIF(btrim(COALESCE(v_context->>'objective', '')), '');
    IF v_objective IS NULL THEN
        v_objective := COALESCE(v_description, v_title);
    END IF;
    v_context := v_context || jsonb_build_object(
        'objective', v_objective,
        'acceptance_criteria', v_acceptance
    );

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

COMMIT;
