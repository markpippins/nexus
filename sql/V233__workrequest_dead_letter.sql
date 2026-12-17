-- V233 — Retry limit and dead-letter state for WorkRequest lane claims.
--
-- Plan: docs/workrequest-first-proof-build-plan.md
-- Follow-up request: stop WorkRequests whose harness jobs finish, time out, or
-- fail without a recorded outcome from being re-claimed every minute forever.
--
-- Additive schema changes:
--   * tackle.workrequest_lane.max_attempts (default 3) sets the per-role
--     retry limit. A value of 3 allows 3 claims; the release of the 3rd claim
--     dead-letters the request. Invalid values (<= 0) are rejected by a CHECK.
--   * resolution.work_request_dead_letter records one row per dead-lettered
--     WorkRequest with its role, attempt count, limit, last claim/job/reason,
--     and timestamp.
--
-- Function replacements:
--   * resolution.work_request_claim_next skips any request with a dead-letter
--     row (belt-and-braces in addition to its CANCELLED business_status).
--   * resolution.work_request_claim_release counts the request's claims after
--     releasing the active claim. Below max_attempts it restores the prior
--     business_status as before. At or above max_attempts it inserts one
--     dead-letter row and sets the request business_status to CANCELLED so the
--     scheduled lane cannot re-claim it.
--
-- Only resolution.work_request, resolution.work_request_claim,
-- resolution.work_request_dead_letter, and tackle.workrequest_lane are
-- touched. The existing plan/ticket pipeline and protected tables are not
-- read or written. No DROP, TRUNCATE, or DELETE. Idempotent.

BEGIN;

ALTER TABLE tackle.workrequest_lane
    ADD COLUMN IF NOT EXISTS max_attempts integer NOT NULL DEFAULT 3;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'tackle.workrequest_lane'::regclass
           AND conname = 'workrequest_lane_max_attempts_check'
    ) THEN
        ALTER TABLE tackle.workrequest_lane
            ADD CONSTRAINT workrequest_lane_max_attempts_check
            CHECK (max_attempts > 0);
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS resolution.work_request_dead_letter (
    request_id          uuid        PRIMARY KEY
                                    REFERENCES resolution.work_request (id) ON DELETE CASCADE,
    role                text        NOT NULL,
    attempts            integer     NOT NULL CHECK (attempts > 0),
    max_attempts        integer     NOT NULL CHECK (max_attempts > 0),
    last_claim_id       uuid        REFERENCES resolution.work_request_claim (id),
    last_harness_job_id text,
    last_reason         text        NOT NULL,
    dead_lettered_at    timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_work_request_dead_letter_role
    ON resolution.work_request_dead_letter (role);

COMMENT ON TABLE resolution.work_request_dead_letter IS
    'Terminal WorkRequests whose lane claims exhausted tackle.workrequest_lane.max_attempts without a recorded outcome.';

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

    SELECT count(*)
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
        ON CONFLICT (request_id) DO NOTHING;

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

COMMIT;
