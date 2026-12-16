-- V230 — WorkRequest outcome follow-up: stop self-role follow-up loops.
--
-- V229 made a completed outcome create one linked follow-up and defaulted the
-- follow-up role to the completing role when suggested_role was omitted or
-- equal to it. An enabled lane then picks up its own follow-up and repeats
-- forever (the reviewer attestation loop).
--
-- This migration replaces resolution.work_request_outcome_record_with_followup
-- so a completed outcome creates a follow-up only when the resolved follow-up
-- role is different from the role that completed the request. A same-role
-- suggestion (or no suggestion) still records the outcome and settles the
-- claim/request, but returns a null followup_id and creates no child request
-- or caused_followup edge.
--
-- Existing plan/ticket pipeline is untouched: nebula.implementation_plans,
-- vision.tickets, and execution.requests are neither read nor written here.
--
-- Additive and idempotent. No DROP, TRUNCATE, or DELETE.

BEGIN;

CREATE OR REPLACE FUNCTION resolution.work_request_outcome_record_with_followup(
    p_request_id uuid,
    p_claim_id uuid,
    p_harness_job_id text,
    p_role text,
    p_outcome_type text,
    p_summary text,
    p_evidence jsonb,
    p_suggested_role text
)
RETURNS TABLE (
    outcome_id uuid,
    followup_id uuid
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_outcome_id uuid;
    v_followup_id uuid;
    v_summary text;
    v_role text;
    v_actor text;
    v_request_kind text;
    v_acceptance_criteria jsonb;
BEGIN
    v_outcome_id := resolution.work_request_outcome_record(
        p_request_id,
        p_claim_id,
        p_harness_job_id,
        p_role,
        p_outcome_type,
        p_summary,
        p_evidence,
        p_suggested_role
    );

    IF p_outcome_type = 'completed' THEN
        v_summary := btrim(p_summary);
        v_role := COALESCE(
            NULLIF(btrim(COALESCE(p_suggested_role, '')), ''),
            btrim(p_role)
        );

        -- Loop guard: one completed outcome never creates a follow-up for the
        -- role that just completed it. Self-suggestions and omitted
        -- suggestions settle without a follow-up so an enabled role lane
        -- becomes idle instead of claiming its own follow-up forever.
        IF lower(btrim(v_role)) = lower(btrim(COALESCE(p_role, ''))) THEN
            v_followup_id := NULL;
        ELSE
            v_actor := COALESCE(
                NULLIF(btrim(COALESCE(p_role, '')), ''),
                'workrequest-lane'
            );
            v_request_kind := CASE
                WHEN lower(v_role) IN ('reviewer', 'inspector', 'analyst') THEN 'attestation'
                WHEN lower(v_role) IN ('architect', 'planner') THEN 'decision'
                ELSE 'build'
            END;
            v_acceptance_criteria := jsonb_build_array(
                'Complete the follow-up work from outcome ' || v_outcome_id::text || '.',
                'Record a typed outcome for this follow-up WorkRequest.'
            );

            v_followup_id := resolution.work_request_followup_create(
                v_outcome_id,
                'Follow-up: ' || v_summary,
                v_summary || E'\n\nSource WorkRequest: ' || p_request_id::text
                    || E'\nOutcome: ' || v_outcome_id::text,
                v_role,
                v_request_kind,
                v_acceptance_criteria,
                v_actor
            );
        END IF;
    END IF;

    RETURN QUERY SELECT v_outcome_id, v_followup_id;
END;
$$;

COMMIT;
