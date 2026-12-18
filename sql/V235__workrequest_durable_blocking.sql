-- V235 — WorkRequest durable blocking and resumption (Campaign 2).
--
-- Gap: resolution.work_request_outcome_record settled every typed outcome
-- the same way — the claim was COMPLETED and the WorkRequest was
-- business_status = 'COMPLETED' with consumed_at set. A 'blocked' or
-- 'failed' outcome therefore consumed the WorkRequest, and there was no
-- durable wait-and-resume lifecycle: a WorkRequest that needed a decision
-- could never be picked up again.
--
-- This migration defines the blocked outcome as non-terminal:
--   * 'completed' — unchanged: claim COMPLETED, WorkRequest COMPLETED and
--     consumed. resolution.work_request_outcome_record_with_followup still
--     creates exactly one caused_followup for a different suggested role
--     (V230 self-role suppression is untouched).
--   * 'blocked' / 'failed' — the claim is released (state RELEASED,
--     release_reason 'outcome_blocked' / 'outcome_failed') and the
--     WorkRequest returns to its prior business_status with consumed_at
--     still NULL, so resolution.work_request_claim_next can claim it again
--     once its blockers resolve. No follow-up is created for these types
--     and no revision is written; the outcome row itself is the durable
--     wait record. Outcomes are not releases, so they do not count toward
--     the V233/V234 dead-letter retry budget.
--   * resolution.work_request_claim_next already honours directed
--     blocked_by edges (parent = blocked request, child = blocker) and
--     treats a blocker as resolved when it is COMPLETED or CANCELLED.
--     That selection behaviour is unchanged.
--   * New resolution.work_request_blocked_by_create(blocked, blocker,
--     created_by) creates one active blocked_by edge with duplicate-edge
--     and cycle protection. The partial unique index below is the
--     database backstop; the function also refuses a second active edge
--     for the same pair and any edge that would close a blocked_by cycle.
--   * Campaign 1 follow-up fix: resolution.work_request_claim_release
--     now accepts 'task_unresolved' (the reason the Python lane already
--     passes when a named Tackle task cannot be resolved). Previously
--     that release raised invalid_reason and the claim stayed ACTIVE.
--
-- Existing plan/ticket pipeline is untouched: nebula.implementation_plans,
-- vision.tickets, and execution.requests are neither read nor written
-- here. Only resolution.work_request, resolution.work_request_claim,
-- resolution.work_request_outcome, resolution.work_request_edge, and
-- resolution.work_request_outcome_record / work_request_claim_release /
-- work_request_blocked_by_create are touched.
--
-- Additive and idempotent. No DROP, TRUNCATE, or DELETE.

BEGIN;

-- Duplicate-edge protection for active blocked_by edges.
CREATE UNIQUE INDEX IF NOT EXISTS uq_work_request_edge_blocked_by_active
    ON resolution.work_request_edge (parent_work_request_id, child_work_request_id)
    WHERE edge_type = 'blocked_by'
      AND valid_until = 'infinity'::timestamptz;

CREATE OR REPLACE FUNCTION resolution.work_request_outcome_record(
    p_request_id uuid,
    p_claim_id uuid,
    p_harness_job_id text,
    p_role text,
    p_outcome_type text,
    p_summary text,
    p_evidence jsonb,
    p_suggested_role text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_claim resolution.work_request_claim%ROWTYPE;
    v_outcome_id uuid;
    v_suggested_role text;
    v_prior_status text;
BEGIN
    IF p_claim_id IS NULL OR p_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_outcome_record: claim_not_found';
    END IF;

    SELECT *
      INTO v_claim
      FROM resolution.work_request_claim
     WHERE id = p_claim_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_outcome_record: claim_not_found';
    END IF;
    IF v_claim.request_id <> p_request_id THEN
        RAISE EXCEPTION 'work_request_outcome_record: request_mismatch';
    END IF;
    IF v_claim.state <> 'ACTIVE' THEN
        RAISE EXCEPTION 'work_request_outcome_record: claim_not_active';
    END IF;
    IF v_claim.lease_expires_at <= now() THEN
        RAISE EXCEPTION 'work_request_outcome_record: claim_expired';
    END IF;
    IF p_harness_job_id IS NULL
       OR v_claim.harness_job_id IS NULL
       OR v_claim.harness_job_id <> p_harness_job_id THEN
        RAISE EXCEPTION 'work_request_outcome_record: job_mismatch';
    END IF;
    IF p_role IS NULL OR v_claim.role <> p_role THEN
        RAISE EXCEPTION 'work_request_outcome_record: role_mismatch';
    END IF;
    IF NOT EXISTS (
        SELECT 1
          FROM resolution.request_role_eligibility e
         WHERE e.request_id = v_claim.request_id
           AND e.role = p_role
    ) THEN
        RAISE EXCEPTION 'work_request_outcome_record: role_not_eligible';
    END IF;
    IF p_outcome_type IS NULL OR NOT EXISTS (
        SELECT 1
          FROM resolution.work_request_outcome_type t
         WHERE t.outcome_type = p_outcome_type
    ) THEN
        RAISE EXCEPTION 'work_request_outcome_record: unknown_outcome_type';
    END IF;
    IF p_summary IS NULL OR btrim(p_summary) = '' THEN
        RAISE EXCEPTION 'work_request_outcome_record: invalid_summary';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM resolution.work_request_outcome o
         WHERE o.claim_id = p_claim_id
    ) THEN
        RAISE EXCEPTION 'work_request_outcome_record: outcome_exists';
    END IF;

    v_suggested_role := NULLIF(btrim(COALESCE(p_suggested_role, '')), '');

    INSERT INTO resolution.work_request_outcome
        (request_id, claim_id, harness_job_id, role, outcome_type,
         summary, evidence, suggested_role)
    VALUES
        (p_request_id, p_claim_id, p_harness_job_id, p_role, p_outcome_type,
         btrim(p_summary), COALESCE(p_evidence, '{}'::jsonb), v_suggested_role)
    RETURNING id INTO v_outcome_id;

    IF p_outcome_type = 'completed' THEN
        -- Terminal: settle the claim and consume the WorkRequest.
        UPDATE resolution.work_request_claim
           SET state = 'COMPLETED',
               released_at = now(),
               release_reason = NULL
         WHERE id = p_claim_id;

        UPDATE resolution.work_request
           SET business_status = 'COMPLETED',
               consumed_at = now(),
               updated_at = now()
         WHERE id = p_request_id;
    ELSE
        -- Non-terminal (blocked / failed): release the claim with the
        -- outcome reason and restore the prior status. The WorkRequest
        -- stays unconsumed and resumable; blocked_by edges are untouched
        -- so claim selection still honours them on the next claim.
        v_prior_status := COALESCE(
            NULLIF(btrim(v_claim.prior_business_status), ''),
            'APPROVED'
        );

        UPDATE resolution.work_request_claim
           SET state = 'RELEASED',
               released_at = now(),
               release_reason = CASE
                   WHEN p_outcome_type = 'blocked' THEN 'outcome_blocked'
                   ELSE 'outcome_failed'
               END
         WHERE id = p_claim_id;

        UPDATE resolution.work_request
           SET business_status = v_prior_status,
               updated_at = now()
         WHERE id = p_request_id
           AND consumed_at IS NULL;
    END IF;

    RETURN v_outcome_id;
END;
$$;

-- Add the Campaign 1 release reason; otherwise identical to V234.
CREATE OR REPLACE FUNCTION resolution.work_request_claim_release(
    p_claim_id uuid,
    p_reason text
)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    v_claim resolution.work_request_claim%ROWTYPE;
    v_state text;
    v_attempts integer;
    v_max_attempts integer;
    v_retry_base integer;
BEGIN
    IF p_reason IS NULL OR p_reason NOT IN (
        'launch_failed',
        'job_failed',
        'job_timed_out',
        'job_cancelled',
        'no_outcome',
        'lease_expired',
        'task_unresolved'
    ) THEN
        RAISE EXCEPTION 'work_request_claim_release: invalid_reason';
    END IF;
    IF p_claim_id IS NULL THEN
        RAISE EXCEPTION 'work_request_claim_release: claim_not_found';
    END IF;

    SELECT *
      INTO v_claim
      FROM resolution.work_request_claim
     WHERE id = p_claim_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_claim_release: claim_not_found';
    END IF;
    IF v_claim.state <> 'ACTIVE' THEN
        RAISE EXCEPTION 'work_request_claim_release: claim_not_active';
    END IF;

    v_state := CASE WHEN p_reason = 'lease_expired' THEN 'EXPIRED' ELSE 'RELEASED' END;

    UPDATE resolution.work_request_claim
       SET state = v_state,
           released_at = now(),
           release_reason = p_reason
     WHERE id = p_claim_id;

    SELECT COALESCE(retry_attempt_base, 0)
      INTO v_retry_base
      FROM resolution.work_request
     WHERE id = v_claim.request_id;

    SELECT GREATEST(
               count(*) - COALESCE(v_retry_base, 0),
               0
           )
      INTO v_attempts
      FROM resolution.work_request_claim c
     WHERE c.request_id = v_claim.request_id;

    SELECT l.max_attempts
      INTO v_max_attempts
      FROM tackle.workrequest_lane l
     WHERE l.role = v_claim.role
     LIMIT 1;
    IF v_max_attempts IS NULL OR v_max_attempts < 1 THEN
        v_max_attempts := 3;
    END IF;

    IF v_attempts >= v_max_attempts THEN
        INSERT INTO resolution.work_request_dead_letter
            (request_id, role, attempts, max_attempts, last_claim_id,
             last_harness_job_id, last_reason)
        VALUES
            (v_claim.request_id, v_claim.role, v_attempts, v_max_attempts,
             v_claim.id, v_claim.harness_job_id, p_reason)
        ON CONFLICT (request_id) DO UPDATE
           SET role = EXCLUDED.role,
               attempts = EXCLUDED.attempts,
               max_attempts = EXCLUDED.max_attempts,
               last_claim_id = EXCLUDED.last_claim_id,
               last_harness_job_id = EXCLUDED.last_harness_job_id,
               last_reason = EXCLUDED.last_reason,
               dead_lettered_at = now(),
               requeued_at = NULL,
               requeued_by = NULL;

        UPDATE resolution.work_request
           SET business_status = 'CANCELLED',
               updated_at = now()
         WHERE id = v_claim.request_id
           AND consumed_at IS NULL;
    ELSE
        UPDATE resolution.work_request
           SET business_status = v_claim.prior_business_status,
               updated_at = now()
         WHERE id = v_claim.request_id
           AND business_status = 'DISPATCHED'
           AND consumed_at IS NULL;
    END IF;
END;
$$;

-- Directed blocked_by edge with duplicate and cycle protection.
-- parent_work_request_id = the blocked request; child_work_request_id =
-- the blocker (the existing claim-selection direction).
CREATE OR REPLACE FUNCTION resolution.work_request_blocked_by_create(
    p_blocked_request_id uuid,
    p_blocker_request_id uuid,
    p_created_by text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_edge_id uuid;
    v_actor text := NULLIF(btrim(COALESCE(p_created_by, '')), '');
    v_blocked resolution.work_request%ROWTYPE;
    v_blocker resolution.work_request%ROWTYPE;
BEGIN
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'work_request_blocked_by_create: invalid_created_by';
    END IF;
    IF p_blocked_request_id IS NULL OR p_blocker_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_blocked_by_create: request_not_found';
    END IF;
    IF p_blocked_request_id = p_blocker_request_id THEN
        RAISE EXCEPTION 'work_request_blocked_by_create: blocked_by_self';
    END IF;

    SELECT *
      INTO v_blocked
      FROM resolution.work_request
     WHERE id = p_blocked_request_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_blocked_by_create: request_not_found';
    END IF;

    SELECT *
      INTO v_blocker
      FROM resolution.work_request
     WHERE id = p_blocker_request_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_blocked_by_create: request_not_found';
    END IF;

    IF v_blocked.consumed_at IS NOT NULL
       OR v_blocked.business_status IN ('COMPLETED', 'CANCELLED') THEN
        RAISE EXCEPTION 'work_request_blocked_by_create: blocked_request_settled';
    END IF;
    IF v_blocker.consumed_at IS NOT NULL
       OR v_blocker.business_status IN ('COMPLETED', 'CANCELLED') THEN
        RAISE EXCEPTION 'work_request_blocked_by_create: blocker_already_resolved';
    END IF;

    IF EXISTS (
        SELECT 1
          FROM resolution.work_request_edge e
         WHERE e.parent_work_request_id = p_blocked_request_id
           AND e.child_work_request_id = p_blocker_request_id
           AND e.edge_type = 'blocked_by'
           AND e.valid_until = 'infinity'::timestamptz
    ) THEN
        RAISE EXCEPTION 'work_request_blocked_by_create: blocked_by_exists';
    END IF;

    -- Cycle guard: the blocker must not already wait (transitively) on
    -- the blocked request, otherwise claim selection could never run
    -- either request. "Waits for" follows parent -> child edges.
    IF EXISTS (
        WITH RECURSIVE waits_for (request_id) AS (
            SELECT p_blocker_request_id
            UNION
            SELECT e.child_work_request_id
              FROM resolution.work_request_edge e
              JOIN waits_for w ON e.parent_work_request_id = w.request_id
             WHERE e.edge_type = 'blocked_by'
               AND e.valid_until = 'infinity'::timestamptz
        )
        SELECT 1 FROM waits_for WHERE request_id = p_blocked_request_id
    ) THEN
        RAISE EXCEPTION 'work_request_blocked_by_create: blocked_by_cycle';
    END IF;

    INSERT INTO resolution.work_request_edge
        (parent_work_request_id, child_work_request_id, edge_type, metadata)
    VALUES
        (p_blocked_request_id, p_blocker_request_id, 'blocked_by',
         jsonb_build_object('created_by', v_actor))
    RETURNING id INTO v_edge_id;

    RETURN v_edge_id;
EXCEPTION
    WHEN unique_violation THEN
        IF SQLERRM LIKE '%uq_work_request_edge_blocked_by_active%' THEN
            RAISE EXCEPTION 'work_request_blocked_by_create: blocked_by_exists';
        END IF;
        RAISE;
END;
$$;

COMMIT;
