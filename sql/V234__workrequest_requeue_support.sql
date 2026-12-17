-- V234 — Explicit dead-letter requeue support.
--
-- Adds the operator requeue path on top of V233:
--   * resolution.work_request.retry_attempt_base records the claim count when
--     an operator last requeued a dead-lettered request. Release attempts are
--     counted from that baseline, so requeue grants a fresh retry budget.
--   * resolution.work_request_dead_letter.requeued_at / requeued_by mark a
--     dead-letter row as requeued while keeping the audit history row.
--   * resolution.work_request_requeue(request_id, requeued_by) validates an
--     active dead-letter row, resets the attempt baseline, restores APPROVED,
--     and marks the dead-letter row requeued.
--   * resolution.work_request_claim_next skips only non-requeued dead letters.
--   * resolution.work_request_claim_release counts attempts from the retry
--     baseline and upserts a fresh dead-letter row when the limit is reached
--     again.
--
-- Only resolution.work_request, resolution.work_request_claim,
-- resolution.work_request_dead_letter, and tackle.workrequest_lane are
-- touched. No protected plan/ticket tables. No DROP, TRUNCATE, or DELETE.
-- Idempotent.

BEGIN;

ALTER TABLE resolution.work_request
    ADD COLUMN IF NOT EXISTS retry_attempt_base integer NOT NULL DEFAULT 0;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'resolution.work_request'::regclass
           AND conname = 'work_request_retry_attempt_base_check'
    ) THEN
        ALTER TABLE resolution.work_request
            ADD CONSTRAINT work_request_retry_attempt_base_check
            CHECK (retry_attempt_base >= 0);
    END IF;
END
$$;

ALTER TABLE resolution.work_request_dead_letter
    ADD COLUMN IF NOT EXISTS requeued_at timestamptz;

ALTER TABLE resolution.work_request_dead_letter
    ADD COLUMN IF NOT EXISTS requeued_by text;

CREATE INDEX IF NOT EXISTS idx_work_request_dead_letter_active
    ON resolution.work_request_dead_letter (dead_lettered_at DESC)
    WHERE requeued_at IS NULL;

CREATE OR REPLACE FUNCTION resolution.work_request_claim_next(
    p_role text,
    p_lease_seconds integer DEFAULT 900
)
RETURNS TABLE (
    claim_id uuid,
    request_id uuid,
    role text,
    title text,
    description text,
    context jsonb,
    constraints jsonb,
    request_kind text,
    prior_business_status text,
    lease_expires_at timestamptz
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_request_id uuid;
    v_prior_status text;
    v_claim_id uuid;
    v_lease_expires_at timestamptz;
BEGIN
    IF p_role IS NULL OR btrim(p_role) = '' THEN
        RAISE EXCEPTION 'work_request_claim_next: invalid_role';
    END IF;
    IF p_lease_seconds IS NULL OR p_lease_seconds <= 0 THEN
        RAISE EXCEPTION 'work_request_claim_next: invalid_lease_seconds';
    END IF;

    SELECT wr.id, wr.business_status
      INTO v_request_id, v_prior_status
      FROM resolution.work_request wr
     WHERE wr.business_status IN ('DRAFT', 'APPROVED')
       AND wr.consumed_at IS NULL
       AND EXISTS (
             SELECT 1
               FROM resolution.request_role_eligibility e
              WHERE e.request_id = wr.id
                AND e.role = p_role
           )
       AND NOT EXISTS (
             SELECT 1
               FROM resolution.work_request_claim c
              WHERE c.request_id = wr.id
                AND c.state = 'ACTIVE'
           )
       AND NOT EXISTS (
             SELECT 1
               FROM resolution.work_request_dead_letter dl
              WHERE dl.request_id = wr.id
                AND dl.requeued_at IS NULL
           )
       AND NOT EXISTS (
             SELECT 1
               FROM resolution.work_request_edge e
               JOIN resolution.work_request blocker
                 ON blocker.id = e.child_work_request_id
              WHERE e.parent_work_request_id = wr.id
                AND e.edge_type = 'blocked_by'
                AND e.valid_until = 'infinity'::timestamptz
                AND blocker.business_status NOT IN ('COMPLETED', 'CANCELLED')
           )
     ORDER BY wr.created_at ASC, wr.id ASC
     LIMIT 1
     FOR UPDATE OF wr SKIP LOCKED;

    IF v_request_id IS NULL THEN
        RETURN;
    END IF;

    v_lease_expires_at := now() + make_interval(secs => p_lease_seconds);

    INSERT INTO resolution.work_request_claim
        (request_id, role, state, prior_business_status, lease_expires_at)
    VALUES
        (v_request_id, p_role, 'ACTIVE', v_prior_status, v_lease_expires_at)
    RETURNING id INTO v_claim_id;

    UPDATE resolution.work_request
       SET business_status = 'DISPATCHED',
           updated_at = now()
     WHERE id = v_request_id;

    RETURN QUERY
    SELECT v_claim_id,
           wr.id,
           p_role,
           wr.title,
           wr.description,
           wr.context,
           wr.constraints,
           wr.request_kind,
           v_prior_status,
           v_lease_expires_at
      FROM resolution.work_request wr
     WHERE wr.id = v_request_id;
END;
$$;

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
        'lease_expired'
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

CREATE OR REPLACE FUNCTION resolution.work_request_requeue(
    p_request_id uuid,
    p_requeued_by text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_dead_letter resolution.work_request_dead_letter%ROWTYPE;
    v_request resolution.work_request%ROWTYPE;
    v_actor text := NULLIF(btrim(COALESCE(p_requeued_by, '')), '');
    v_claim_count integer;
BEGIN
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'work_request_requeue: invalid_requeued_by';
    END IF;
    IF p_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_requeue: not_dead_lettered';
    END IF;

    SELECT *
      INTO v_dead_letter
      FROM resolution.work_request_dead_letter
     WHERE request_id = p_request_id
     FOR UPDATE;

    IF NOT FOUND OR v_dead_letter.requeued_at IS NOT NULL THEN
        RAISE EXCEPTION 'work_request_requeue: not_dead_lettered';
    END IF;

    SELECT *
      INTO v_request
      FROM resolution.work_request
     WHERE id = p_request_id
     FOR UPDATE;

    IF NOT FOUND OR v_request.consumed_at IS NOT NULL THEN
        RAISE EXCEPTION 'work_request_requeue: request_not_open';
    END IF;

    SELECT count(*)
      INTO v_claim_count
      FROM resolution.work_request_claim c
     WHERE c.request_id = p_request_id;

    UPDATE resolution.work_request
       SET business_status = 'APPROVED',
           retry_attempt_base = v_claim_count,
           updated_at = now()
     WHERE id = p_request_id;

    UPDATE resolution.work_request_dead_letter
       SET requeued_at = now(),
           requeued_by = v_actor
     WHERE request_id = p_request_id;

    RETURN p_request_id;
END;
$$;

COMMIT;
