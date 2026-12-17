-- V231 — WorkRequest follow-up prompt context: source outcome evidence and live URLs.
--
-- V230 generates linked follow-up WorkRequests with only the source outcome id
-- and a short description. Scheduled agents then need manual request
-- enrichment to learn what to check, even when the source outcome evidence
-- already carries the live URLs and observed results.
--
-- This migration replaces resolution.work_request_followup_create so every
-- follow-up stores the source outcome summary, role, type, evidence JSON, and
-- the live http(s) URLs extracted from that evidence in its context. The lane
-- prompt builder renders these fields for the scheduled agent.
--
-- The existing plan/ticket pipeline is untouched: nebula.implementation_plans,
-- vision.tickets, and execution.requests are neither read nor written here.
--
-- Additive and idempotent. No DROP, TRUNCATE, or DELETE.

BEGIN;

-- Collect distinct http(s) URL strings from anywhere in an evidence object.
CREATE OR REPLACE FUNCTION resolution.work_request_evidence_urls(
    p_evidence jsonb
)
RETURNS jsonb
LANGUAGE sql
AS $$
    SELECT COALESCE(
        jsonb_agg(url ORDER BY url),
        '[]'::jsonb
    )
    FROM (
        SELECT DISTINCT (val #>> '{}') AS url
          FROM jsonb_path_query(
                   COALESCE(p_evidence, '{}'::jsonb),
                   '$.**'
               ) AS val
         WHERE jsonb_typeof(val) = 'string'
           AND (val #>> '{}') ~ '^https?://'
    ) urls;
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_followup_create(
    p_outcome_id uuid,
    p_title text,
    p_description text,
    p_role text,
    p_request_kind text,
    p_acceptance_criteria jsonb,
    p_created_by text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_outcome resolution.work_request_outcome%ROWTYPE;
    v_source resolution.work_request%ROWTYPE;
    v_new_id uuid := gen_random_uuid();
    v_actor text := NULLIF(btrim(COALESCE(p_created_by, '')), '');
    v_evidence jsonb;
    v_live_urls jsonb;
BEGIN
    IF p_outcome_id IS NULL THEN
        RAISE EXCEPTION 'work_request_followup_create: outcome_not_found';
    END IF;

    SELECT *
      INTO v_outcome
      FROM resolution.work_request_outcome
     WHERE id = p_outcome_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_followup_create: outcome_not_found';
    END IF;

    SELECT *
      INTO v_source
      FROM resolution.work_request
     WHERE id = v_outcome.request_id;

    IF NOT FOUND OR v_source.business_status <> 'COMPLETED' OR v_source.consumed_at IS NULL THEN
        RAISE EXCEPTION 'work_request_followup_create: source_not_settled';
    END IF;
    IF p_title IS NULL OR btrim(p_title) = '' THEN
        RAISE EXCEPTION 'work_request_followup_create: invalid_title';
    END IF;
    IF p_description IS NULL OR btrim(p_description) = '' THEN
        RAISE EXCEPTION 'work_request_followup_create: invalid_description';
    END IF;
    IF p_role IS NULL OR btrim(p_role) = ''
       OR NOT EXISTS (SELECT 1 FROM tackle.roles r WHERE r.name = p_role) THEN
        RAISE EXCEPTION 'work_request_followup_create: role_unknown';
    END IF;
    IF p_request_kind IS NULL
       OR NOT EXISTS (
            SELECT 1
              FROM resolution.request_kind_registry k
             WHERE k.request_kind = p_request_kind
       ) THEN
        RAISE EXCEPTION 'work_request_followup_create: request_kind_unknown';
    END IF;
    IF p_acceptance_criteria IS NOT NULL
       AND jsonb_typeof(p_acceptance_criteria) <> 'array' THEN
        RAISE EXCEPTION 'work_request_followup_create: invalid_acceptance_criteria';
    END IF;
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'work_request_followup_create: invalid_created_by';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM resolution.work_request_edge e
         WHERE e.edge_type = 'caused_followup'
           AND e.metadata->>'outcome_id' = p_outcome_id::text
    ) THEN
        RAISE EXCEPTION 'work_request_followup_create: followup_exists';
    END IF;

    v_evidence := COALESCE(v_outcome.evidence, '{}'::jsonb);
    v_live_urls := resolution.work_request_evidence_urls(v_evidence);

    INSERT INTO resolution.work_request
        (id, title, description, business_status, intent, context,
         constraints, created_by, request_kind, recorded_on_dt, updated_at)
    VALUES
        (v_new_id, btrim(p_title), p_description, 'APPROVED', NULL,
         jsonb_build_object(
             'objective', p_description,
             'acceptance_criteria', COALESCE(p_acceptance_criteria, '[]'::jsonb),
             'source_outcome_id', p_outcome_id::text,
             'source_work_request_id', v_outcome.request_id::text,
             'source_outcome_role', v_outcome.role,
             'source_outcome_type', v_outcome.outcome_type,
             'source_outcome_summary', v_outcome.summary,
             'source_outcome_evidence', v_evidence,
             'live_urls', v_live_urls
         ),
         '{}'::jsonb, v_actor, p_request_kind, now(), now());

    INSERT INTO resolution.request_role_eligibility (request_id, role)
    VALUES (v_new_id, p_role);

    INSERT INTO resolution.work_request_edge
        (parent_work_request_id, child_work_request_id, edge_type, metadata)
    VALUES
        (v_outcome.request_id, v_new_id, 'caused_followup',
         jsonb_build_object('outcome_id', p_outcome_id::text, 'created_by', v_actor));

    RETURN v_new_id;
EXCEPTION
    WHEN unique_violation THEN
        IF SQLERRM LIKE '%uq_work_request_edge_caused_outcome%' THEN
            RAISE EXCEPTION 'work_request_followup_create: followup_exists';
        END IF;
        RAISE;
END;
$$;

COMMIT;
