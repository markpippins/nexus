-- V228 — WorkRequest CLI lane: job-bound claims, typed outcomes, linked follow-ups.
--
-- Plan record: c85fe1ea-0baa-4f88-a976-b7aa76b9eba4
-- Architect ruling: 5c2f1432-9d17-4cd1-abc5-a7e293df7ac4 (APPROVE)
--
-- Narrow authority (workrequest_cli lane only):
--   A scheduled claim is authorized by (a) an open, unconsumed
--   resolution.work_request (DRAFT/APPROVED, consumed_at IS NULL) with a
--   matching resolution.request_role_eligibility row for the lane role and no
--   open blocked_by edge, plus (b) one ACTIVE resolution.work_request_claim
--   row under the partial unique index on request_id.
--
-- Existing plan/ticket pipeline is untouched: nebula.implementation_plans
-- remains authoritative for plans, and vision.tickets / execution.requests
-- are neither read nor written here. This migration adds new tables,
-- functions, and one additive unique partial index on the existing
-- resolution.work_request_edge table. No existing column, row, or view is
-- changed.
--
-- Additive and idempotent. No DROP, TRUNCATE, or DELETE.

BEGIN;

-- 1. Job-bound claim: at most one ACTIVE claim per request, and one harness
--    job can bind to at most one claim.
CREATE TABLE IF NOT EXISTS resolution.work_request_claim (
    id                    uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id            uuid        NOT NULL REFERENCES resolution.work_request (id) ON DELETE CASCADE,
    role                  text        NOT NULL,
    state                 text        NOT NULL DEFAULT 'ACTIVE'
                                      CHECK (state IN ('ACTIVE', 'COMPLETED', 'RELEASED', 'EXPIRED')),
    prior_business_status text        NOT NULL
                                      CHECK (prior_business_status IN ('DRAFT', 'APPROVED')),
    harness_job_id        text        NULL,
    claimed_at            timestamptz NOT NULL DEFAULT now(),
    bound_at              timestamptz NULL,
    lease_expires_at      timestamptz NOT NULL,
    released_at           timestamptz NULL,
    release_reason        text        NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_work_request_claim_active_request
    ON resolution.work_request_claim (request_id)
    WHERE state = 'ACTIVE';

CREATE UNIQUE INDEX IF NOT EXISTS uq_work_request_claim_job
    ON resolution.work_request_claim (harness_job_id)
    WHERE harness_job_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_work_request_claim_role_state
    ON resolution.work_request_claim (role, state);

-- 2. Typed outcome vocabulary: extension is a registry row, not a migration.
CREATE TABLE IF NOT EXISTS resolution.work_request_outcome_type (
    outcome_type text        PRIMARY KEY,
    description  text        NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);

INSERT INTO resolution.work_request_outcome_type (outcome_type, description) VALUES
    ('completed', 'Objective reached; evidence records the observed result'),
    ('blocked',   'Could not complete without a decision or unblocking dependency'),
    ('failed',    'Attempt failed; retryable')
ON CONFLICT (outcome_type) DO NOTHING;

-- 3. Durable outcome: one outcome per claim, linked to the bound harness job.
CREATE TABLE IF NOT EXISTS resolution.work_request_outcome (
    id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id      uuid        NOT NULL REFERENCES resolution.work_request (id),
    claim_id        uuid        NOT NULL REFERENCES resolution.work_request_claim (id),
    harness_job_id  text        NOT NULL,
    role            text        NOT NULL,
    outcome_type    text        NOT NULL REFERENCES resolution.work_request_outcome_type (outcome_type),
    summary         text        NOT NULL,
    evidence        jsonb       NOT NULL DEFAULT '{}'::jsonb,
    suggested_role  text        NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (claim_id)
);

CREATE INDEX IF NOT EXISTS idx_work_request_outcome_request
    ON resolution.work_request_outcome (request_id);

-- 4. Lane configuration: enabled rows are polled by the scheduled CLI lane.
CREATE TABLE IF NOT EXISTS tackle.workrequest_lane (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    role          text        NOT NULL UNIQUE,
    enabled       boolean     NOT NULL DEFAULT false,
    project_dir   text        NOT NULL DEFAULT '/home/codex/dev/nexus',
    timeout_ms    integer     NOT NULL DEFAULT 600000,
    lease_seconds integer     NOT NULL DEFAULT 900
                              CHECK (lease_seconds * 1000 > timeout_ms),
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

-- 5. Exactly one causal follow-up per outcome. Blocking dependencies use
--    edge_type='blocked_by' and are deliberately a separate edge kind.
CREATE UNIQUE INDEX IF NOT EXISTS uq_work_request_edge_caused_outcome
    ON resolution.work_request_edge ((metadata->>'outcome_id'))
    WHERE edge_type = 'caused_followup'
      AND metadata ? 'outcome_id';

-- 6. Atomic state transitions.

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

CREATE OR REPLACE FUNCTION resolution.work_request_claim_bind_job(
    p_claim_id uuid,
    p_harness_job_id text,
    p_role text
)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    v_claim resolution.work_request_claim%ROWTYPE;
BEGIN
    IF p_claim_id IS NULL THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_not_found';
    END IF;
    IF p_harness_job_id IS NULL OR btrim(p_harness_job_id) = '' THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: invalid_job_id';
    END IF;

    SELECT *
      INTO v_claim
      FROM resolution.work_request_claim
     WHERE id = p_claim_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_not_found';
    END IF;
    IF v_claim.state <> 'ACTIVE' THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_not_active';
    END IF;
    IF v_claim.lease_expires_at <= now() THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_expired';
    END IF;
    IF p_role IS NULL OR v_claim.role <> p_role THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: role_mismatch';
    END IF;
    IF NOT EXISTS (
        SELECT 1
          FROM resolution.request_role_eligibility e
         WHERE e.request_id = v_claim.request_id
           AND e.role = p_role
    ) THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: role_not_eligible';
    END IF;
    IF v_claim.harness_job_id IS NOT NULL THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_already_bound';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM resolution.work_request_claim c
         WHERE c.harness_job_id = p_harness_job_id
    ) THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: job_already_bound';
    END IF;

    UPDATE resolution.work_request_claim
       SET harness_job_id = p_harness_job_id,
           bound_at = now()
     WHERE id = p_claim_id;
END;
$$;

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

    RETURN v_outcome_id;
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

    UPDATE resolution.work_request
       SET business_status = v_claim.prior_business_status,
           updated_at = now()
     WHERE id = v_claim.request_id
       AND business_status = 'DISPATCHED'
       AND consumed_at IS NULL;
END;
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

    INSERT INTO resolution.work_request
        (id, title, description, business_status, intent, context,
         constraints, created_by, request_kind, recorded_on_dt, updated_at)
    VALUES
        (v_new_id, btrim(p_title), p_description, 'APPROVED', NULL,
         jsonb_build_object(
             'objective', p_description,
             'acceptance_criteria', COALESCE(p_acceptance_criteria, '[]'::jsonb),
             'source_outcome_id', p_outcome_id::text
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
