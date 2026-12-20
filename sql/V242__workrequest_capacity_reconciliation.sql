-- V242: retain stale registry evidence, release only confirmed dead capacity.
-- Replays V238 admission with a row-version-specific exclusion and lock.
BEGIN;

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
           -- Only positive, operator-confirmed termination evidence for
           -- this exact observation can retire a slot. A new heartbeat
           -- invalidates that evidence. Active claims remain counted.
           AND NOT EXISTS (
                 SELECT 1 FROM resolution.work_request_recovery_event r
                  WHERE r.action = 'release' AND r.kind = 'confirmed_job_exit'
                    AND r.harness_job_id = j.job_id AND r.role = j.role
                    AND r.details->>'state' = j.state
                    AND r.details->'updated_epoch' = to_jsonb(extract(epoch FROM j.updated_at))
                    AND NULLIF(btrim(r.details->>'evidence'), '') IS NOT NULL
               )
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

    -- Shared by lane claims and both harness reservation paths.
    PERFORM pg_advisory_xact_lock(hashtext('resolution.work_request_admission'));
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

DO $$
BEGIN
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger
            (schema_name, migration_label, description, applied_by)
        VALUES
            ('sql', 'V242__workrequest_capacity_reconciliation',
             'Serialize capacity accounting and honor confirmed job exits.',
             current_user)
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;

COMMIT;
