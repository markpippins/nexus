-- V238 — Shared concurrency admission governor (Campaign 5).
--
-- Source: collaborative WorkRequests campaign plan, Campaign 5, model
-- ratified by owner ("I ratify the Campaign 5 model as proposed, including
-- all harness paths and the shared SQL authority"), recorded as architect
-- decision e5d54ea2-39b2-4c2a-9a75-5400f1fd9d84 and engineer scoped
-- WorkRequest c911c839-5128-485a-9087-66ee12732933.
--
-- What this adds, in the resolution schema only:
--   * resolution.admission_limit — configuration table with one row per
--     (dimension, dimension_key). Dimensions: global, role, provider_model,
--     campaign, resource, writer, lineage, time, priority. max_active and
--     reserved set the cap; enabled turns a dimension on or off. The table is
--     read on every admission check, so changes take effect without a
--     service restart. Seeded values are initial configuration only.
--   * resolution.work_request_admission_active() — one row per active unit:
--     ACTIVE work_request_claim rows plus non-terminal nebula.harness_jobs
--     not already bound to an ACTIVE claim (claim + job counted once).
--   * resolution.work_request_admission_check(...) — one shared admission
--     decision across all configured dimensions. Denial returns
--     allowed=false with the denied dimension/key and appends an immutable
--     row to resolution.work_request_admission_event. Tightening a limit
--     never evicts in-flight work.
--   * resolution.work_request_admission_event — append-only admission
--     decisions; UPDATE and DELETE are refused by trigger.
--   * resolution.work_request_claim_next is admission-aware: a capacity
--     denial returns no claim, leaves the WorkRequest eligible, and creates
--     no claim, attempt, or dead-letter row.
--   * resolution.work_request_claim_release accepts the non-attempt reason
--     'capacity_denied': releases the claim, restores the prior status, and
--     skips attempt counting and dead-lettering. Capacity-denied claims are
--     excluded from future attempt counts.
--   * resolution.work_request_admission_metrics — read-only metrics view
--     exposing queue latency, completion rate, provider refusals, cost,
--     retries, and dependency wait time.
--
-- Additive and idempotent. No DROP, TRUNCATE, or DELETE of data. No change
-- to existing retry/dead-letter tables. No Conduit path changes.

BEGIN;

-- 1. Configuration table ----------------------------------------------------

CREATE TABLE IF NOT EXISTS resolution.admission_limit (
    dimension       text        NOT NULL CHECK (dimension IN (
                                    'global', 'role', 'provider_model',
                                    'campaign', 'resource', 'writer',
                                    'lineage', 'time', 'priority')),
    dimension_key   text        NOT NULL,
    max_active      integer     NOT NULL CHECK (max_active >= 0),
    reserved        integer     NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    enabled         boolean     NOT NULL DEFAULT true,
    updated_by      text,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (dimension, dimension_key),
    CHECK (reserved <= max_active)
);

COMMENT ON TABLE resolution.admission_limit IS
    'Shared concurrency admission limits per dimension key; read on every check so changes apply without restart.';

-- Initial configuration values only (owner-ratified proposals). No limit is
-- hard-coded in SQL functions or services.
INSERT INTO resolution.admission_limit
    (dimension, dimension_key, max_active, reserved, updated_by)
VALUES
    ('global',   '*', 6, 2, 'migration:V238'),
    ('campaign', '*', 3, 0, 'migration:V238'),
    ('role',     '*', 4, 0, 'migration:V238'),
    ('writer',   '*', 1, 0, 'migration:V238')
ON CONFLICT (dimension, dimension_key) DO NOTHING;

-- 2. Admission events (append-only) ----------------------------------------

CREATE TABLE IF NOT EXISTS resolution.work_request_admission_event (
    id               uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    observed_at      timestamptz NOT NULL DEFAULT now(),
    request_id       uuid,
    claim_id         uuid,
    role             text,
    provider_model   text,
    campaign         text,
    resource         text,
    lineage          text,
    priority         text,
    writer           text,
    time_window      text,
    dimension        text        NOT NULL,
    dimension_key    text,
    limit_value      integer,
    active_count     integer,
    allowed          boolean     NOT NULL,
    reason           text        NOT NULL,
    source           text
);

CREATE INDEX IF NOT EXISTS idx_work_request_admission_event_observed
    ON resolution.work_request_admission_event (observed_at DESC);
CREATE INDEX IF NOT EXISTS idx_work_request_admission_event_request
    ON resolution.work_request_admission_event (request_id)
    WHERE request_id IS NOT NULL;

CREATE OR REPLACE FUNCTION resolution.forbid_work_request_admission_event_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'work_request_admission_event is append-only: % refused', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_work_request_admission_event_append_only
    ON resolution.work_request_admission_event;
CREATE TRIGGER trg_work_request_admission_event_append_only
    BEFORE UPDATE OR DELETE ON resolution.work_request_admission_event
    FOR EACH ROW
    EXECUTE FUNCTION resolution.forbid_work_request_admission_event_mutation();

-- 3. Active units -----------------------------------------------------------

CREATE OR REPLACE FUNCTION resolution.work_request_admission_active()
RETURNS TABLE (
    claim_id       uuid,
    job_id         text,
    request_id     uuid,
    role           text,
    provider_model text,
    campaign       text,
    resource       text,
    lineage        text,
    priority       text,
    writer         text,
    time_key       text
)
LANGUAGE sql
STABLE
AS $$
    WITH claim_units AS (
        SELECT c.id AS claim_id,
               c.harness_job_id AS job_id,
               c.request_id,
               c.role,
               COALESCE(j.model_used, j.model,
                        wr.context->>'provider_model', 'unknown') AS provider_model,
               COALESCE(NULLIF(wr.context->>'campaign', ''), 'default') AS campaign,
               NULLIF(wr.context->>'resource', '') AS resource,
               COALESCE(NULLIF(wr.context->>'lineage', ''), wr.id::text) AS lineage,
               COALESCE(NULLIF(wr.context->>'priority', ''), 'normal') AS priority,
               NULLIF(wr.context->>'writer', '') AS writer,
               COALESCE(NULLIF(wr.context->>'time_window', ''),
                        to_char(c.claimed_at, 'YYYY-MM-DD"T"HH24')) AS time_key
          FROM resolution.work_request_claim c
          JOIN resolution.work_request wr ON wr.id = c.request_id
          LEFT JOIN nebula.harness_jobs j ON j.job_id = c.harness_job_id
         WHERE c.state = 'ACTIVE'
    ),
    job_units AS (
        SELECT NULL::uuid AS claim_id,
               j.job_id,
               NULL::uuid AS request_id,
               j.role,
               COALESCE(j.model_used, j.model, 'unknown') AS provider_model,
               'default'::text AS campaign,
               NULL::text AS resource,
               j.job_id AS lineage,
               'normal'::text AS priority,
               NULL::text AS writer,
               to_char(COALESCE(j.started_at, j.updated_at, now()),
                       'YYYY-MM-DD"T"HH24') AS time_key
          FROM nebula.harness_jobs j
         WHERE j.state NOT IN ('completed', 'failed', 'timed_out', 'cancelled')
           AND NOT EXISTS (
                 SELECT 1
                   FROM resolution.work_request_claim c
                  WHERE c.state = 'ACTIVE'
                    AND c.harness_job_id = j.job_id
               )
    )
    SELECT * FROM claim_units
    UNION ALL
    SELECT * FROM job_units;
$$;

-- 4. Shared admission check -------------------------------------------------

CREATE OR REPLACE FUNCTION resolution.work_request_admission_check(
    p_role text,
    p_request_id uuid DEFAULT NULL,
    p_provider_model text DEFAULT NULL,
    p_campaign text DEFAULT NULL,
    p_resource text DEFAULT NULL,
    p_lineage text DEFAULT NULL,
    p_priority text DEFAULT NULL,
    p_writer text DEFAULT NULL,
    p_time_window text DEFAULT NULL,
    p_claim_id uuid DEFAULT NULL
)
RETURNS TABLE (
    allowed          boolean,
    denied_dimension text,
    denied_key       text,
    limit_value      integer,
    active_count     integer,
    reason           text,
    event_id         uuid
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_role             text;
    v_request_id       uuid;
    v_provider_model   text;
    v_campaign         text;
    v_resource         text;
    v_lineage          text;
    v_priority         text;
    v_writer           text;
    v_time_window      text;
    v_dimension        text;
    v_key              text;
    v_limit            integer;
    v_reserved         integer;
    v_enabled          boolean;
    v_count            integer;
    v_cap              integer;
    v_priority_case    boolean;
    v_event_id         uuid;
    v_ctx              jsonb;
    v_dimensions       text[] := ARRAY[
        'global', 'role', 'provider_model', 'campaign',
        'resource', 'writer', 'lineage', 'time', 'priority'
    ];
BEGIN
    IF p_role IS NULL OR btrim(p_role) = '' THEN
        RAISE EXCEPTION 'work_request_admission_check: invalid_role';
    END IF;

    v_role := btrim(p_role);
    v_request_id := p_request_id;

    IF v_request_id IS NULL AND p_claim_id IS NOT NULL THEN
        SELECT c.request_id
          INTO v_request_id
          FROM resolution.work_request_claim c
         WHERE c.id = p_claim_id;
    END IF;

    v_ctx := '{}'::jsonb;
    IF v_request_id IS NOT NULL THEN
        SELECT wr.context
          INTO v_ctx
          FROM resolution.work_request wr
         WHERE wr.id = v_request_id;
        IF v_ctx IS NULL THEN
            v_ctx := '{}'::jsonb;
        END IF;
    END IF;

    v_provider_model := COALESCE(
        NULLIF(btrim(COALESCE(p_provider_model, '')), ''),
        NULLIF(v_ctx->>'provider_model', ''),
        'unknown'
    );
    v_campaign := COALESCE(
        NULLIF(btrim(COALESCE(p_campaign, '')), ''),
        NULLIF(v_ctx->>'campaign', ''),
        'default'
    );
    v_resource := NULLIF(btrim(COALESCE(p_resource, v_ctx->>'resource', '')), '');
    v_lineage := COALESCE(
        NULLIF(btrim(COALESCE(p_lineage, '')), ''),
        NULLIF(v_ctx->>'lineage', ''),
        CASE WHEN v_request_id IS NOT NULL THEN v_request_id::text ELSE NULL END
    );
    v_priority := COALESCE(
        NULLIF(btrim(COALESCE(p_priority, '')), ''),
        NULLIF(v_ctx->>'priority', ''),
        'normal'
    );
    v_writer := NULLIF(btrim(COALESCE(p_writer, v_ctx->>'writer', '')), '');
    IF lower(COALESCE(v_writer, '')) IN ('true', 'yes', '1') THEN
        v_writer := 'writer';
    END IF;
    v_time_window := COALESCE(
        NULLIF(btrim(COALESCE(p_time_window, '')), ''),
        to_char(now(), 'YYYY-MM-DD"T"HH24')
    );
    v_priority_case := lower(v_priority) IN ('high', 'critical', 'reserved');

    FOREACH v_dimension IN ARRAY v_dimensions LOOP
        v_key := CASE v_dimension
            WHEN 'global'         THEN '*'
            WHEN 'role'           THEN v_role
            WHEN 'provider_model' THEN v_provider_model
            WHEN 'campaign'       THEN v_campaign
            WHEN 'resource'       THEN v_resource
            WHEN 'writer'         THEN v_writer
            WHEN 'lineage'        THEN v_lineage
            WHEN 'time'           THEN v_time_window
            WHEN 'priority'       THEN v_priority
        END;
        -- A dimension without a value (for example resource/writer) is not
        -- applicable to this admission.
        IF v_dimension <> 'global' AND v_key IS NULL THEN
            CONTINUE;
        END IF;

        SELECT l.max_active, l.reserved, l.enabled
          INTO v_limit, v_reserved, v_enabled
          FROM resolution.admission_limit l
         WHERE l.dimension = v_dimension
           AND l.dimension_key = v_key;
        IF NOT FOUND THEN
            SELECT l.max_active, l.reserved, l.enabled
              INTO v_limit, v_reserved, v_enabled
              FROM resolution.admission_limit l
             WHERE l.dimension = v_dimension
               AND l.dimension_key = '*';
        END IF;
        IF NOT FOUND OR NOT COALESCE(v_enabled, false) THEN
            CONTINUE;
        END IF;

        SELECT count(*)
          INTO v_count
          FROM resolution.work_request_admission_active() u
         WHERE (p_claim_id IS NULL OR u.claim_id IS DISTINCT FROM p_claim_id)
           AND CASE v_dimension
                 WHEN 'global'         THEN true
                 WHEN 'role'           THEN u.role = v_role
                 WHEN 'provider_model' THEN u.provider_model = v_provider_model
                 WHEN 'campaign'       THEN u.campaign = v_campaign
                 WHEN 'resource'       THEN u.resource = v_resource
                 WHEN 'writer'         THEN u.writer = v_writer
                 WHEN 'lineage'        THEN u.lineage = v_lineage
                 WHEN 'time'           THEN u.time_key = v_time_window
                 WHEN 'priority'       THEN u.priority = v_priority
                 ELSE false
               END;

        v_cap := v_limit - CASE WHEN v_priority_case THEN 0 ELSE v_reserved END;
        IF v_count >= v_cap THEN
            INSERT INTO resolution.work_request_admission_event
                (request_id, claim_id, role, provider_model, campaign,
                 resource, lineage, priority, writer, time_window,
                 dimension, dimension_key, limit_value, active_count,
                 allowed, reason, source)
            VALUES
                (v_request_id, p_claim_id, v_role, v_provider_model, v_campaign,
                 v_resource, v_lineage, v_priority, v_writer, v_time_window,
                 v_dimension, v_key, v_limit, v_count,
                 false,
                 CASE WHEN v_priority_case THEN 'capacity_denied'
                      ELSE 'capacity_denied' END,
                 'work_request_admission_check')
            RETURNING id INTO v_event_id;

            RETURN QUERY SELECT false, v_dimension, v_key, v_limit, v_count,
                                'capacity_denied'::text, v_event_id;
            RETURN;
        END IF;
    END LOOP;

    RETURN QUERY SELECT true, NULL::text, NULL::text, NULL::integer, NULL::integer,
                        'allowed'::text, NULL::uuid;
END;
$$;

-- 5. Admission-aware claim_next --------------------------------------------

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
    v_allowed boolean;
    v_denied_dimension text;
    v_denied_key text;
    v_limit integer;
    v_active integer;
    v_reason text;
    v_event uuid;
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

    -- Shared admission governor: a capacity denial is a queue outcome, not a
    -- failed attempt. The request status is left unchanged and no claim is
    -- created, so it stays eligible on the next tick.
    SELECT ac.allowed, ac.denied_dimension, ac.denied_key,
           ac.limit_value, ac.active_count, ac.reason, ac.event_id
      INTO v_allowed, v_denied_dimension, v_denied_key,
           v_limit, v_active, v_reason, v_event
      FROM resolution.work_request_admission_check(p_role, v_request_id) ac;
    IF NOT COALESCE(v_allowed, false) THEN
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

-- 6. Non-attempt 'capacity_denied' release ----------------------------------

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
        'task_unresolved',
        'capacity_denied'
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

    -- Capacity denial is a queue outcome: restore the prior status and
    -- return without consuming an attempt or touching dead-letter state.
    IF p_reason = 'capacity_denied' THEN
        UPDATE resolution.work_request
           SET business_status = v_claim.prior_business_status,
               updated_at = now()
         WHERE id = v_claim.request_id
           AND business_status = 'DISPATCHED'
           AND consumed_at IS NULL;
        RETURN;
    END IF;

    SELECT COALESCE(retry_attempt_base, 0)
      INTO v_retry_base
      FROM resolution.work_request
     WHERE id = v_claim.request_id;

    SELECT GREATEST(
               count(*) FILTER (
                   WHERE COALESCE(c.release_reason, '') <> 'capacity_denied'
               ) - COALESCE(v_retry_base, 0),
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

-- 7. Metrics view -----------------------------------------------------------

CREATE OR REPLACE VIEW resolution.work_request_admission_metrics AS
SELECT
    (SELECT avg(EXTRACT(EPOCH FROM (c.claimed_at - wr.created_at)))
       FROM resolution.work_request_claim c
       JOIN resolution.work_request wr ON wr.id = c.request_id
      WHERE c.claimed_at >= wr.created_at) AS queue_latency_seconds,
    (SELECT CASE WHEN count(*) = 0 THEN NULL
                 ELSE count(*) FILTER (WHERE c.state = 'COMPLETED')::numeric
                      / count(*)::numeric
            END
       FROM resolution.work_request_claim c) AS completion_rate,
    (SELECT count(*)
       FROM resolution.work_request_admission_event e
      WHERE e.allowed = false
        AND (e.dimension = 'provider_model' OR e.reason = 'provider_refusal'))
        AS provider_refusals,
    (SELECT COALESCE(sum(
                COALESCE(
                    (o.evidence->>'cost_usd')::numeric,
                    (o.evidence->>'cost')::numeric,
                    0
                )), 0)
       FROM resolution.work_request_outcome o) AS total_cost,
    (SELECT GREATEST(count(*) - count(DISTINCT c.request_id), 0)
       FROM resolution.work_request_claim c
      WHERE COALESCE(c.release_reason, '') <> 'capacity_denied')
        AS retries,
    (SELECT avg(EXTRACT(EPOCH FROM (c.claimed_at - e.created_at)))
       FROM resolution.work_request_edge e
       JOIN resolution.work_request_claim c
         ON c.request_id = e.parent_work_request_id
      WHERE e.edge_type = 'blocked_by'
        AND c.claimed_at >= e.created_at) AS dependency_wait_seconds;

COMMENT ON VIEW resolution.work_request_admission_metrics IS
    'Shared admission governor readouts: queue latency, completion rate, provider refusals, cost, retries, dependency wait time.';

COMMIT;
