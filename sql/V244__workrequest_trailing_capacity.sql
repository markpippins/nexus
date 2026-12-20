-- An outcome can release the claim while the process is still running.
-- Keep the request dimensions until the registry or confirmed exit says otherwise.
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
    WITH units AS (
        -- Count active claims even before launch or after a premature exit.
        SELECT c.id AS claim_id, c.harness_job_id AS job_id, c.request_id,
               c.role, c.claimed_at AS started_at, j.model_used, j.model
          FROM resolution.work_request_claim c
          LEFT JOIN nebula.harness_jobs j ON j.job_id = c.harness_job_id
         WHERE c.state = 'ACTIVE'
        UNION ALL
        -- uq_work_request_claim_job guarantees at most one binding. A trailing
        -- job is not an active claim, so claim self-exclusion cannot hide it.
        SELECT NULL::uuid, j.job_id, c.request_id, j.role,
               COALESCE(c.claimed_at, j.started_at, j.updated_at, now()),
               j.model_used, j.model
          FROM nebula.harness_jobs j
          LEFT JOIN resolution.work_request_claim c ON c.harness_job_id = j.job_id
         WHERE c.state IS DISTINCT FROM 'ACTIVE'
           AND j.state NOT IN ('completed', 'failed', 'timed_out', 'cancelled')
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
    )
    SELECT u.claim_id, u.job_id, u.request_id, u.role,
           COALESCE(u.model_used, u.model, NULLIF(wr.context->>'provider_model', ''), 'unknown'),
           COALESCE(NULLIF(wr.context->>'campaign', ''), 'default'),
           NULLIF(btrim(wr.context->>'resource'), ''),
           COALESCE(NULLIF(wr.context->>'lineage', ''), u.request_id::text, u.job_id),
           COALESCE(NULLIF(wr.context->>'priority', ''), 'normal'),
           -- Match work_request_admission_check for boolean and named writers.
           CASE WHEN lower(btrim(wr.context->>'writer')) IN ('true', 'yes', '1') THEN 'writer'
                ELSE NULLIF(btrim(wr.context->>'writer'), '') END,
           COALESCE(NULLIF(wr.context->>'time_window', ''), to_char(u.started_at, 'YYYY-MM-DD"T"HH24'))
      FROM units u
      LEFT JOIN resolution.work_request wr ON wr.id = u.request_id;
$$;

DO $$
BEGIN
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger
            (schema_name, migration_label, description, applied_by)
        VALUES
            ('sql', 'V244__workrequest_trailing_capacity',
             'Preserve admission dimensions until a bound harness job exits.',
             current_user)
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;

COMMIT;
