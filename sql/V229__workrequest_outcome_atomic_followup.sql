-- V229 — WorkRequest CLI lane: atomic completed outcome and linked follow-up.
--
-- V228 defined resolution.work_request_outcome_record(...) and
-- resolution.work_request_followup_create(...) as separate SQL operations.
-- The HTTP route called them in sequence, so a follow-up failure left a
-- settled outcome with no follow-up and a retry could not record the outcome.
--
-- This migration adds one function that performs both state transitions in a
-- single SQL statement. Any error raised by follow-up creation rolls back the
-- outcome insert, claim settlement, and request settlement, so the claim can
-- be retried after the cause is fixed.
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

    RETURN QUERY SELECT v_outcome_id, v_followup_id;
END;
$$;

COMMIT;
