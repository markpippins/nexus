-- V240 — Recovery, observability, and claimant fencing (Campaign 7).
--
-- Source: merged plan `docs/campaigns/2026-12-18-collaborative-workrequests-campaign-plan.md`,
-- Campaign 7. Ratified with owner amendment: architect record
-- b96ed196-395d-4750-94e2-9c469a60b78f. Scoped WorkRequest:
-- e7dee233-bee1-4242-afca-0163a08f1b1f.
--
-- What this adds, in the resolution schema only:
--   * Append-only resolution.work_request_recovery_event.
--   * resolution.work_request_recovery_sweep(p_actor, p_stale_after):
--       - releases expired ACTIVE claims via the existing
--         work_request_claim_release state machine (lease_expired);
--       - releases ACTIVE claims bound to terminal harness jobs with the
--         existing mapped reasons;
--       - owner amendment: releases orphaned ACTIVE claims (harness_job_id
--         with no nebula.harness_jobs row) only after the claim is older
--         than p_stale_after (bound_at/claimed_at age), never immediately;
--       - flags stale non-terminal harness jobs and stale ACTIVE role leases
--         without mutating those registry rows;
--       - records recovery events and is single-flight/idempotent.
--   * Claimant fencing: work_request_claim_bind_revision and the claim
--     revision guard now refuse a released or expired claim (the existing
--     outcome/bind paths already require ACTIVE + unexpired lease + matching
--     job/role).
--   * Read-only resolution.work_request_inflight_status view.
--   * Read-only resolution.work_request_registry_health view.
--
-- Protected surfaces are untouched: nebula.implementation_plans,
-- vision.tickets, execution.requests, typescript/conduit-mcp,
-- python/conduit/execution_worker.py, python/conduit/db_adapter.py, and
-- python/cascade/admission_subscriber.py are neither read nor written here.
-- No existing retry/dead-letter table, outcome, receipt, or revision is
-- mutated. Additive and idempotent. No DROP TABLE, TRUNCATE, or DELETE.

BEGIN;

-- 1. Append-only recovery events -------------------------------------------

CREATE TABLE IF NOT EXISTS resolution.work_request_recovery_event (
    id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    sweep_id        uuid        NOT NULL,
    observed_at     timestamptz NOT NULL DEFAULT now(),
    action          text        NOT NULL CHECK (action IN ('sweep', 'release', 'flag')),
    kind            text        NOT NULL,
    request_id      uuid        NULL,
    claim_id        uuid        NULL,
    harness_job_id  text        NULL,
    role            text        NULL,
    reason          text        NULL,
    details         jsonb       NOT NULL DEFAULT '{}'::jsonb,
    actor           text        NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_work_request_recovery_event_sweep
    ON resolution.work_request_recovery_event (sweep_id, observed_at);
CREATE INDEX IF NOT EXISTS idx_work_request_recovery_event_claim
    ON resolution.work_request_recovery_event (claim_id)
    WHERE claim_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_work_request_recovery_event_request
    ON resolution.work_request_recovery_event (request_id)
    WHERE request_id IS NOT NULL;

CREATE OR REPLACE FUNCTION resolution.forbid_work_request_recovery_event_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION
        'resolution.work_request_recovery_event rows are append-only: % refused', TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$;

DROP TRIGGER IF EXISTS trg_work_request_recovery_event_append_only
    ON resolution.work_request_recovery_event;
CREATE TRIGGER trg_work_request_recovery_event_append_only
    BEFORE UPDATE OR DELETE ON resolution.work_request_recovery_event
    FOR EACH ROW
    EXECUTE FUNCTION resolution.forbid_work_request_recovery_event_mutation();

COMMENT ON TABLE resolution.work_request_recovery_event IS
    'Campaign 7: append-only recovery audit events (sweep summaries, claim releases, stale-registry flags).';

-- 2. Claimant fencing -------------------------------------------------------
-- The existing outcome and job-bind paths already fence stale claimants
-- (state ACTIVE, unexpired lease, matching job/role). Bind-revision did not
-- check claim state or lease; close that gap so a still-running harness
-- cannot act under a released or expired claim.

CREATE OR REPLACE FUNCTION resolution.work_request_claim_revision_guard()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_rev resolution.work_request_revision%ROWTYPE;
    v_current uuid;
BEGIN
    IF TG_OP = 'UPDATE'
       AND NEW.revision_id IS DISTINCT FROM OLD.revision_id
       AND (NEW.state <> 'ACTIVE' OR NEW.lease_expires_at <= now()) THEN
        RAISE EXCEPTION 'work_request_claim_revision_guard: claim_not_active';
    END IF;

    IF NEW.revision_id IS NOT NULL THEN
        SELECT * INTO v_rev
          FROM resolution.work_request_revision WHERE id = NEW.revision_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'work_request_claim_revision_guard: revision_not_found';
        END IF;
        IF v_rev.work_request_id <> NEW.request_id THEN
            RAISE EXCEPTION 'work_request_claim_revision_guard: revision_request_mismatch';
        END IF;
        IF v_rev.retired_at IS NOT NULL THEN
            RAISE EXCEPTION 'work_request_claim_revision_guard: revision_retired';
        END IF;
    ELSE
        v_current := resolution.work_request_current_revision(NEW.request_id);
        IF v_current IS NOT NULL THEN
            NEW.revision_id := v_current;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_claim_bind_revision(
    p_claim_id uuid,
    p_revision_id uuid
)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    v_claim resolution.work_request_claim%ROWTYPE;
BEGIN
    IF p_claim_id IS NULL THEN
        RAISE EXCEPTION 'work_request_claim_bind_revision: claim_not_found';
    END IF;
    SELECT * INTO v_claim
      FROM resolution.work_request_claim
     WHERE id = p_claim_id
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_claim_bind_revision: claim_not_found';
    END IF;
    IF v_claim.state <> 'ACTIVE' THEN
        RAISE EXCEPTION 'work_request_claim_bind_revision: claim_not_active';
    END IF;
    IF v_claim.lease_expires_at <= now() THEN
        RAISE EXCEPTION 'work_request_claim_bind_revision: claim_expired';
    END IF;
    IF p_revision_id IS NULL THEN
        RAISE EXCEPTION 'work_request_claim_bind_revision: revision_not_found';
    END IF;
    UPDATE resolution.work_request_claim
       SET revision_id = p_revision_id
     WHERE id = p_claim_id;
END;
$$;

-- 3. Recovery sweep ---------------------------------------------------------

CREATE OR REPLACE FUNCTION resolution.work_request_recovery_sweep(
    p_actor text,
    p_stale_after interval DEFAULT interval '15 minutes'
)
RETURNS TABLE (
    sweep_id uuid,
    released_claims integer,
    flagged_stale_jobs integer,
    flagged_stale_leases integer,
    event_count integer
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_sweep_id uuid := gen_random_uuid();
    v_now timestamptz := now();
    v_actor text := NULLIF(btrim(COALESCE(p_actor, '')), '');
    v_rec record;
    v_released integer := 0;
    v_jobs integer := 0;
    v_leases integer := 0;
    v_events integer := 0;
    v_reason text;
    v_job_state text;
BEGIN
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'work_request_recovery_sweep: invalid_actor';
    END IF;
    IF p_stale_after IS NULL OR p_stale_after <= interval '0' THEN
        RAISE EXCEPTION 'work_request_recovery_sweep: invalid_stale_after';
    END IF;

    PERFORM pg_advisory_xact_lock(hashtext('work_request_recovery_sweep'));

    -- 1) Expired ACTIVE claims: reuse the existing claim state machine.
    FOR v_rec IN
        SELECT c.id AS claim_id, c.request_id, c.role, c.harness_job_id
          FROM resolution.work_request_claim c
         WHERE c.state = 'ACTIVE'
           AND c.lease_expires_at <= v_now
         ORDER BY c.claimed_at ASC, c.id ASC
         FOR UPDATE
    LOOP
        PERFORM resolution.work_request_claim_release(v_rec.claim_id, 'lease_expired');
        INSERT INTO resolution.work_request_recovery_event
            (sweep_id, observed_at, action, kind, request_id, claim_id,
             harness_job_id, role, reason, details, actor)
        VALUES
            (v_sweep_id, v_now, 'release', 'expired_claim', v_rec.request_id,
             v_rec.claim_id, v_rec.harness_job_id, v_rec.role, 'lease_expired',
             jsonb_build_object('source', 'lease_expired'), v_actor);
        v_released := v_released + 1;
        v_events := v_events + 1;
    END LOOP;

    -- 2) ACTIVE claims bound to terminal harness jobs: mapped reasons.
    FOR v_rec IN
        SELECT c.id AS claim_id, c.request_id, c.role, c.harness_job_id,
               j.state AS job_state
          FROM resolution.work_request_claim c
          JOIN nebula.harness_jobs j ON j.job_id = c.harness_job_id
         WHERE c.state = 'ACTIVE'
           AND j.state IN ('completed', 'failed', 'timed_out', 'cancelled')
         ORDER BY c.claimed_at ASC, c.id ASC
         FOR UPDATE OF c
    LOOP
        v_job_state := v_rec.job_state;
        v_reason := CASE v_job_state
            WHEN 'failed'    THEN 'job_failed'
            WHEN 'timed_out' THEN 'job_timed_out'
            WHEN 'cancelled' THEN 'job_cancelled'
            ELSE 'no_outcome'
        END;
        PERFORM resolution.work_request_claim_release(v_rec.claim_id, v_reason);
        INSERT INTO resolution.work_request_recovery_event
            (sweep_id, observed_at, action, kind, request_id, claim_id,
             harness_job_id, role, reason, details, actor)
        VALUES
            (v_sweep_id, v_now, 'release', 'terminal_job_claim',
             v_rec.request_id, v_rec.claim_id, v_rec.harness_job_id,
             v_rec.role, v_reason,
             jsonb_build_object('job_state', v_job_state), v_actor);
        v_released := v_released + 1;
        v_events := v_events + 1;
    END LOOP;

    -- 3) Orphaned ACTIVE claims (missing harness job row). Owner amendment:
    --    a missing job row alone must not immediately release the claim.
    --    Release as no_outcome only after p_stale_after since bound/claimed.
    FOR v_rec IN
        SELECT c.id AS claim_id, c.request_id, c.role, c.harness_job_id,
               c.bound_at, c.claimed_at
          FROM resolution.work_request_claim c
         WHERE c.state = 'ACTIVE'
           AND c.harness_job_id IS NOT NULL
           AND NOT EXISTS (
                 SELECT 1 FROM nebula.harness_jobs j
                  WHERE j.job_id = c.harness_job_id
               )
           AND COALESCE(c.bound_at, c.claimed_at) <= v_now - p_stale_after
         ORDER BY c.claimed_at ASC, c.id ASC
         FOR UPDATE
    LOOP
        PERFORM resolution.work_request_claim_release(v_rec.claim_id, 'no_outcome');
        INSERT INTO resolution.work_request_recovery_event
            (sweep_id, observed_at, action, kind, request_id, claim_id,
             harness_job_id, role, reason, details, actor)
        VALUES
            (v_sweep_id, v_now, 'release', 'orphaned_claim', v_rec.request_id,
             v_rec.claim_id, v_rec.harness_job_id, v_rec.role, 'no_outcome',
             jsonb_build_object(
                 'bound_at', v_rec.bound_at,
                 'claimed_at', v_rec.claimed_at,
                 'stale_after_seconds',
                 EXTRACT(EPOCH FROM p_stale_after)
             ), v_actor);
        v_released := v_released + 1;
        v_events := v_events + 1;
    END LOOP;

    -- 4) Stale non-terminal harness jobs: flag only, never mutate.
    FOR v_rec IN
        SELECT j.job_id, j.role, j.state,
               COALESCE(j.updated_at, j.started_at) AS last_seen
          FROM nebula.harness_jobs j
         WHERE j.state NOT IN ('completed', 'failed', 'timed_out', 'cancelled')
           AND COALESCE(j.updated_at, j.started_at) IS NOT NULL
           AND COALESCE(j.updated_at, j.started_at) <= v_now - p_stale_after
         ORDER BY j.job_id ASC
    LOOP
        INSERT INTO resolution.work_request_recovery_event
            (sweep_id, observed_at, action, kind, harness_job_id, role,
             reason, details, actor)
        VALUES
            (v_sweep_id, v_now, 'flag', 'stale_harness_job', v_rec.job_id,
             v_rec.role, 'stale_job',
             jsonb_build_object('state', v_rec.state, 'last_seen', v_rec.last_seen),
             v_actor);
        v_jobs := v_jobs + 1;
        v_events := v_events + 1;
    END LOOP;

    -- 5) Stale ACTIVE role leases past expires_at: flag only, never mutate.
    FOR v_rec IN
        SELECT l.id AS lease_id, l.role, l.channel, l.expires_at
          FROM tackle.role_leases l
         WHERE l.status = 'ACTIVE'
           AND l.expires_at <= v_now
         ORDER BY l.expires_at ASC, l.id ASC
    LOOP
        INSERT INTO resolution.work_request_recovery_event
            (sweep_id, observed_at, action, kind, role, reason,
             details, actor)
        VALUES
            (v_sweep_id, v_now, 'flag', 'stale_role_lease', v_rec.role,
             'lease_expired',
             jsonb_build_object('lease_id', v_rec.lease_id,
                                'channel', v_rec.channel,
                                'expires_at', v_rec.expires_at),
             v_actor);
        v_leases := v_leases + 1;
        v_events := v_events + 1;
    END LOOP;

    -- Sweep summary row.
    INSERT INTO resolution.work_request_recovery_event
        (sweep_id, observed_at, action, kind, details, actor)
    VALUES
        (v_sweep_id, v_now, 'sweep', 'sweep',
         jsonb_build_object(
             'released_claims', v_released,
             'flagged_stale_jobs', v_jobs,
             'flagged_stale_leases', v_leases,
             'stale_after_seconds', EXTRACT(EPOCH FROM p_stale_after)
         ), v_actor);
    v_events := v_events + 1;

    RETURN QUERY
    SELECT v_sweep_id, v_released, v_jobs, v_leases, v_events;
END;
$$;

COMMENT ON FUNCTION resolution.work_request_recovery_sweep(text, interval) IS
    'Campaign 7: single-flight recovery sweep for expired/terminal/orphaned claims (orphans only after p_stale_after) and stale-registry flags without mutation.';

-- 4. Observability: in-flight status view -----------------------------------

CREATE OR REPLACE VIEW resolution.work_request_inflight_status AS
SELECT
    wr.id AS request_id,
    wr.title,
    wr.request_kind,
    wr.business_status,
    wr.consumed_at,
    wr.created_at,
    EXTRACT(EPOCH FROM (COALESCE(c.claimed_at, now()) - wr.created_at))::bigint
        AS queue_wait_seconds,
    c.id AS latest_claim_id,
    c.state AS latest_claim_state,
    c.role AS latest_claim_role,
    c.harness_job_id AS latest_claim_harness_job_id,
    c.claimed_at AS latest_claim_claimed_at,
    c.bound_at AS latest_claim_bound_at,
    c.lease_expires_at AS latest_claim_lease_expires_at,
    c.released_at AS latest_claim_released_at,
    c.release_reason AS latest_claim_release_reason,
    (c.state = 'ACTIVE' AND c.lease_expires_at <= now()) AS claim_lease_expired,
    j.state AS harness_job_state,
    COALESCE(bl.active_blocker_count, 0) AS active_blocker_count,
    COALESCE(bl.active_blockers, '[]'::jsonb) AS active_blockers,
    COALESCE(tt.open_decision_tickets, 0) AS open_decision_tickets,
    dr.receipt_id AS latest_decision_receipt_id,
    dr.verdict AS latest_decision_verdict,
    dr.created_at AS latest_decision_at,
    rev.id AS current_revision_id,
    rev.revision_number AS current_revision_number,
    rf.id AS latest_refinement_revision_id,
    rf.decision_receipt_id AS latest_refinement_receipt_id,
    rf.revision_number AS latest_refinement_revision_number,
    COALESCE(lineage.root_request_id, wr.id) AS root_request_id,
    bs.state AS budget_state,
    bs.generated_requests_used,
    bs.max_total_requests_limit,
    bs.harness_executions_used,
    bs.max_harness_executions_limit,
    bs.inference_spend_used_usd,
    bs.holds_waiting,
    bs.holds_cycle_blocked,
    ae.allowed AS latest_admission_allowed,
    ae.dimension AS latest_admission_dimension,
    ae.reason AS latest_admission_reason
FROM resolution.work_request wr
LEFT JOIN LATERAL (
    SELECT c1.*
      FROM resolution.work_request_claim c1
     WHERE c1.request_id = wr.id
     ORDER BY c1.claimed_at DESC, c1.id DESC
     LIMIT 1
) c ON true
LEFT JOIN nebula.harness_jobs j ON j.job_id = c.harness_job_id
LEFT JOIN resolution.work_request_lineage lineage
    ON lineage.request_id = wr.id
LEFT JOIN LATERAL (
    SELECT count(*)::integer AS active_blocker_count,
           COALESCE(
               jsonb_agg(
                   jsonb_build_object(
                       'request_id', b.id,
                       'title', b.title,
                       'business_status', b.business_status
                   )
                   ORDER BY e.created_at ASC, e.id ASC
               ),
               '[]'::jsonb
           ) AS active_blockers
      FROM resolution.work_request_edge e
      JOIN resolution.work_request b
        ON b.id = e.child_work_request_id
     WHERE e.parent_work_request_id = wr.id
       AND e.edge_type = 'blocked_by'
       AND e.valid_until = 'infinity'::timestamptz
       AND b.business_status NOT IN ('COMPLETED', 'CANCELLED')
) bl ON true
LEFT JOIN LATERAL (
    SELECT count(*)::integer AS open_decision_tickets
      FROM resolution.ticket t
     WHERE t.workflow_ref = 'work_request:' || wr.id::text
       AND t.status <> 'closed'
) tt ON true
LEFT JOIN LATERAL (
    SELECT r.id AS receipt_id,
           r.payload->>'decision' AS verdict,
           r.created_at
      FROM resolution.receipt r
     WHERE r.kind = 'work_request_decision'
       AND (r.payload->>'affected_work_request_id')::uuid = wr.id
     ORDER BY r.created_at DESC, r.id DESC
     LIMIT 1
) dr ON true
LEFT JOIN LATERAL (
    SELECT rv.id, rv.revision_number
      FROM resolution.work_request_revision rv
     WHERE rv.work_request_id = wr.id
       AND rv.retired_at IS NULL
     ORDER BY rv.revision_number DESC
     LIMIT 1
) rev ON true
LEFT JOIN LATERAL (
    SELECT rv.id, rv.decision_receipt_id, rv.revision_number
      FROM resolution.work_request_revision rv
     WHERE rv.work_request_id = wr.id
       AND rv.decision_receipt_id IS NOT NULL
     ORDER BY rv.revision_number DESC
     LIMIT 1
) rf ON true
LEFT JOIN LATERAL (
    SELECT bs1.*
      FROM resolution.work_request_budget_status bs1
     WHERE bs1.root_request_id = COALESCE(lineage.root_request_id, wr.id)
     LIMIT 1
) bs ON true
LEFT JOIN LATERAL (
    SELECT e.allowed, e.dimension, e.reason
      FROM resolution.work_request_admission_event e
     WHERE e.request_id = wr.id
     ORDER BY e.observed_at DESC, e.id DESC
     LIMIT 1
) ae ON true
WHERE wr.consumed_at IS NULL
  AND wr.business_status NOT IN ('COMPLETED', 'CANCELLED');

COMMENT ON VIEW resolution.work_request_inflight_status IS
    'Campaign 7: read-only in-flight WorkRequest state across queue, claims, blockers, decision tickets, revisions/refinements, budget, and latest admission outcome.';

-- 5. Observability: registry health view ------------------------------------

CREATE OR REPLACE VIEW resolution.work_request_registry_health AS
SELECT
    'stale_harness_job'::text AS kind,
    j.job_id AS ref_id,
    NULL::uuid AS request_id,
    NULL::uuid AS claim_id,
    j.role,
    EXTRACT(EPOCH FROM (now() - COALESCE(j.updated_at, j.started_at)))::bigint
        AS age_seconds,
    900::bigint AS stale_after_seconds,
    (COALESCE(j.updated_at, j.started_at) IS NOT NULL
     AND COALESCE(j.updated_at, j.started_at) <= now() - interval '15 minutes')
        AS stale,
    jsonb_build_object(
        'state', j.state,
        'started_at', j.started_at,
        'updated_at', j.updated_at
    ) AS details
FROM nebula.harness_jobs j
WHERE j.state NOT IN ('completed', 'failed', 'timed_out', 'cancelled')

UNION ALL

SELECT
    'stale_role_lease'::text AS kind,
    l.id::text AS ref_id,
    NULL::uuid AS request_id,
    NULL::uuid AS claim_id,
    l.role,
    EXTRACT(EPOCH FROM (now() - l.expires_at))::bigint AS age_seconds,
    0::bigint AS stale_after_seconds,
    (l.expires_at <= now()) AS stale,
    jsonb_build_object(
        'channel', l.channel,
        'status', l.status,
        'expires_at', l.expires_at
    ) AS details
FROM tackle.role_leases l
WHERE l.status = 'ACTIVE'
  AND l.expires_at <= now()

UNION ALL

SELECT
    'orphaned_claim'::text AS kind,
    c.id::text AS ref_id,
    c.request_id AS request_id,
    c.id AS claim_id,
    c.role,
    EXTRACT(EPOCH FROM (now() - COALESCE(c.bound_at, c.claimed_at)))::bigint
        AS age_seconds,
    900::bigint AS stale_after_seconds,
    (COALESCE(c.bound_at, c.claimed_at) <= now() - interval '15 minutes')
        AS stale,
    jsonb_build_object(
        'harness_job_id', c.harness_job_id,
        'claimed_at', c.claimed_at,
        'bound_at', c.bound_at,
        'lease_expires_at', c.lease_expires_at
    ) AS details
FROM resolution.work_request_claim c
WHERE c.state = 'ACTIVE'
  AND c.harness_job_id IS NOT NULL
  AND NOT EXISTS (
        SELECT 1 FROM nebula.harness_jobs j
         WHERE j.job_id = c.harness_job_id
      );

COMMENT ON VIEW resolution.work_request_registry_health IS
    'Campaign 7: read-only flags for stale harness jobs, stale active role leases, and orphaned ACTIVE claims; registry rows are not mutated.';

COMMIT;
