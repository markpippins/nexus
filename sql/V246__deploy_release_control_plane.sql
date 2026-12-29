-- =============================================================================
-- V246: Fleet Release & Reconciliation Control Plane (`deploy` schema).
--
-- Plan #8261681 (Slice 1, Part A):
--   Additive-only control-plane schema for Nexus fleet releases:
--     - deploy.releases               (canonical release ledger + single active release invariant)
--     - deploy.service_specs          (topology-independent service build/wave/health/probe contracts)
--     - deploy.receipts               (append-only per-(release_id, host, service, attempt) receipts)
--     - deploy.v_fleet_release_status (dynamic topology join against terrain.servers &
--                                      terrain.service_endpoints + latest passing receipt)
--
-- Design invariants:
--   - Additive-only: creates `deploy` objects only; touches no existing tables.
--   - Zero seed rows: service_specs and releases are populated via API/CLI.
--   - Runtime host membership is derived dynamically from terrain.servers
--     (active_flag IS TRUE) and terrain.service_endpoints — never hardcoded.
--   - Idempotent & transactional-replay safe (single transaction, no
--     CREATE INDEX CONCURRENTLY) so bin/check-migration-ledger.py replays
--     cleanly with 0 object changes.
-- =============================================================================

BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- ── 1. Preflight checks (fail-closed before any DDL) ────────────────────────
DO $$
DECLARE
    v_missing_tbl text;
    v_missing_col text;
    v_has_ledger_uq boolean := false;
BEGIN
    SELECT string_agg(req.tbl, ', ')
      INTO v_missing_tbl
      FROM (VALUES
          ('terrain.servers'),
          ('terrain.service_endpoints'),
          ('terrain.runnable_services'),
          ('resolution.migration_ledger')
      ) AS req(tbl)
     WHERE to_regclass(req.tbl) IS NULL;

    IF v_missing_tbl IS NOT NULL THEN
        RAISE EXCEPTION 'V246 preflight failed: missing required base relation(s): %', v_missing_tbl;
    END IF;

    SELECT string_agg(req.sch || '.' || req.tbl || '.' || req.col, ', ')
      INTO v_missing_col
      FROM (VALUES
          ('terrain', 'servers', 'hostname'),
          ('terrain', 'servers', 'ip_address'),
          ('terrain', 'servers', 'active_flag'),
          ('terrain', 'service_endpoints', 'host'),
          ('terrain', 'service_endpoints', 'instance'),
          ('terrain', 'service_endpoints', 'unit'),
          ('terrain', 'service_endpoints', 'ip'),
          ('terrain', 'service_endpoints', 'port'),
          ('terrain', 'service_endpoints', 'status'),
          ('terrain', 'runnable_services', 'name'),
          ('resolution', 'migration_ledger', 'schema_name'),
          ('resolution', 'migration_ledger', 'migration_label')
      ) AS req(sch, tbl, col)
     WHERE NOT EXISTS (
         SELECT 1
           FROM information_schema.columns c
          WHERE c.table_schema = req.sch
            AND c.table_name   = req.tbl
            AND c.column_name  = req.col
     );

    IF v_missing_col IS NOT NULL THEN
        RAISE EXCEPTION 'V246 preflight failed: missing required column(s): %', v_missing_col;
    END IF;

    SELECT EXISTS (
        SELECT 1
          FROM pg_index i
          JOIN pg_class c ON c.oid = i.indrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = 'resolution'
           AND c.relname = 'migration_ledger'
           AND i.indisunique
           AND (
               SELECT array_agg(a.attname::text ORDER BY k.ord)
                 FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord)
                 JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
           ) = ARRAY['schema_name', 'migration_label']
    ) INTO v_has_ledger_uq;

    IF NOT v_has_ledger_uq THEN
        RAISE EXCEPTION 'V246 preflight failed: resolution.migration_ledger lacks a UNIQUE index/constraint on (schema_name, migration_label)';
    END IF;
END $$;

-- ── 2. Schema ───────────────────────────────────────────────────────────────
CREATE SCHEMA IF NOT EXISTS deploy;

COMMENT ON SCHEMA deploy IS
    'Fleet release & reconciliation control-plane schema (Plan #8261681 / V246).';

-- ── 3. deploy.releases ──────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS deploy.releases (
    release_id              uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    release_key             text        NOT NULL UNIQUE,
    repository              text        NOT NULL DEFAULT 'markpippins/nexus',
    branch                  text        NOT NULL DEFAULT 'main',
    merged_sha              text        NOT NULL,
    desired_sha             text        NOT NULL,
    min_migration_label     text,
    ci_run_id               text,
    state                   text        NOT NULL DEFAULT 'draft',
    requested_by            text,
    approved_by             text,
    approved_at             timestamptz,
    reason                  text,
    idempotency_key         text        UNIQUE,
    rollback_of_release_id  uuid        REFERENCES deploy.releases(release_id) ON DELETE RESTRICT,
    wave_policy             jsonb       NOT NULL DEFAULT '{}'::jsonb,
    halted_reason           text,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT releases_release_key_ck
        CHECK (release_key = btrim(release_key) AND release_key <> ''),

    CONSTRAINT releases_repository_ck
        CHECK (btrim(repository) <> ''),

    CONSTRAINT releases_branch_ck
        CHECK (btrim(branch) <> ''),

    CONSTRAINT releases_merged_sha_ck
        CHECK (merged_sha ~ '^[0-9a-f]{7,64}$'),

    CONSTRAINT releases_desired_sha_ck
        CHECK (desired_sha ~ '^[0-9a-f]{7,64}$'),

    CONSTRAINT releases_min_migration_label_ck
        CHECK (min_migration_label IS NULL OR min_migration_label ~ '^V[0-9]+__[A-Za-z0-9_.-]+$'),

    CONSTRAINT releases_state_ck
        CHECK (state IN ('draft', 'approved', 'running', 'halted', 'succeeded', 'failed', 'cancelled')),

    CONSTRAINT releases_approval_ck
        CHECK (
            (state IN ('approved', 'running', 'succeeded')
             AND approved_by IS NOT NULL
             AND approved_at IS NOT NULL)
            OR
            (state IN ('draft', 'halted', 'failed', 'cancelled'))
        ),

    CONSTRAINT releases_halt_reason_ck
        CHECK (
            (state = 'halted' AND NULLIF(btrim(halted_reason), '') IS NOT NULL)
            OR
            (state <> 'halted')
        ),

    CONSTRAINT releases_wave_policy_object_ck
        CHECK (jsonb_typeof(wave_policy) = 'object')
);

COMMENT ON TABLE deploy.releases IS
    'Canonical fleet release ledger. Separates merged_sha from approved desired_sha and enforces at most one active (approved or running) release via uq_releases_single_active.';

CREATE UNIQUE INDEX IF NOT EXISTS uq_releases_single_active
    ON deploy.releases ((true))
    WHERE state IN ('approved', 'running');

CREATE INDEX IF NOT EXISTS idx_releases_state_created
    ON deploy.releases (state, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_releases_desired_sha
    ON deploy.releases (desired_sha);

-- ── 4. deploy.service_specs ─────────────────────────────────────────────────
-- Deliberately carries NO host column: runtime host membership is derived
-- dynamically from terrain.servers (active_flag IS TRUE) + terrain.service_endpoints.
CREATE TABLE IF NOT EXISTS deploy.service_specs (
    service_name      text        PRIMARY KEY,
    enabled           boolean     NOT NULL DEFAULT true,
    build_command     text,
    unit_name         text,
    wave              integer     NOT NULL,
    dependencies      text[]      NOT NULL DEFAULT '{}'::text[],
    restart_policy    text        NOT NULL DEFAULT 'halt_on_failure',
    health_url        text,
    health_timeout_ms integer     NOT NULL DEFAULT 15000,
    health_retries    integer     NOT NULL DEFAULT 3,
    contract_probe    jsonb       NOT NULL DEFAULT '{}'::jsonb,
    drain_metadata    jsonb       NOT NULL DEFAULT '{}'::jsonb,
    metadata_json     jsonb       NOT NULL DEFAULT '{}'::jsonb,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT service_specs_name_ck
        CHECK (service_name = btrim(service_name) AND service_name <> ''),

    CONSTRAINT service_specs_wave_ck
        CHECK (wave BETWEEN 0 AND 3),

    CONSTRAINT service_specs_restart_policy_ck
        CHECK (restart_policy IN ('halt_on_failure', 'retry_once', 'manual')),

    CONSTRAINT service_specs_health_timeout_ck
        CHECK (health_timeout_ms > 0),

    CONSTRAINT service_specs_health_retries_ck
        CHECK (health_retries > 0),

    CONSTRAINT service_specs_contract_probe_object_ck
        CHECK (jsonb_typeof(contract_probe) = 'object'),

    CONSTRAINT service_specs_drain_metadata_object_ck
        CHECK (jsonb_typeof(drain_metadata) = 'object'),

    CONSTRAINT service_specs_metadata_object_ck
        CHECK (jsonb_typeof(metadata_json) = 'object')
);

COMMENT ON TABLE deploy.service_specs IS
    'Per-service deployment, wave, dependency, health, and drain specifications. Carries no host column; host membership comes from terrain.servers + terrain.service_endpoints.';

CREATE INDEX IF NOT EXISTS idx_service_specs_wave_enabled
    ON deploy.service_specs (wave, service_name)
    WHERE enabled IS TRUE;

-- ── 5. deploy.receipts (append-only) ────────────────────────────────────────
CREATE TABLE IF NOT EXISTS deploy.receipts (
    receipt_id   uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    release_id   uuid        NOT NULL REFERENCES deploy.releases(release_id) ON DELETE RESTRICT,
    host         text        NOT NULL,
    service      text        NOT NULL,
    attempt      integer     NOT NULL DEFAULT 1,
    from_sha     text,
    to_sha       text        NOT NULL,
    build_ms     integer,
    drained_ok   boolean,
    health_ok    boolean,
    probe_ok     boolean,
    outcome      text        NOT NULL,
    verified_at  timestamptz,
    detail_json  jsonb       NOT NULL DEFAULT '{}'::jsonb,
    recorded_at  timestamptz NOT NULL DEFAULT now(),

    CONSTRAINT receipts_release_host_service_attempt_uq
        UNIQUE (release_id, host, service, attempt),

    CONSTRAINT receipts_host_ck
        CHECK (host = btrim(host) AND host <> ''),

    CONSTRAINT receipts_service_ck
        CHECK (service = btrim(service) AND service <> ''),

    CONSTRAINT receipts_attempt_ck
        CHECK (attempt >= 1),

    CONSTRAINT receipts_from_sha_ck
        CHECK (from_sha IS NULL OR from_sha ~ '^[0-9a-f]{7,64}$'),

    CONSTRAINT receipts_to_sha_ck
        CHECK (to_sha ~ '^[0-9a-f]{7,64}$'),

    CONSTRAINT receipts_build_ms_ck
        CHECK (build_ms IS NULL OR build_ms >= 0),

    CONSTRAINT receipts_outcome_ck
        CHECK (outcome IN (
            'pass',
            'skipped',
            'drain_timeout',
            'build_failed',
            'restart_failed',
            'health_failed',
            'contract_failed',
            'self_update_failed',
            'halted',
            'rolled_back'
        )),

    CONSTRAINT receipts_detail_object_ck
        CHECK (jsonb_typeof(detail_json) = 'object')
);

COMMENT ON TABLE deploy.receipts IS
    'Append-only host/service reconciliation receipts keyed by (release_id, host, service, attempt). UPDATE and DELETE are prohibited by trg_receipts_append_only.';

CREATE INDEX IF NOT EXISTS idx_receipts_host_service_pass
    ON deploy.receipts (host, service, verified_at DESC, recorded_at DESC)
    WHERE outcome = 'pass';

CREATE INDEX IF NOT EXISTS idx_receipts_release_host_service
    ON deploy.receipts (release_id, host, service, attempt DESC);

CREATE INDEX IF NOT EXISTS idx_receipts_host_recorded
    ON deploy.receipts (host, recorded_at DESC);

CREATE INDEX IF NOT EXISTS idx_receipts_outcome
    ON deploy.receipts (outcome)
    WHERE outcome <> 'pass';

CREATE OR REPLACE FUNCTION deploy.prevent_receipt_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    RAISE EXCEPTION
        'deploy.receipts is append-only: % is prohibited',
        TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$function$;

DROP TRIGGER IF EXISTS trg_receipts_append_only ON deploy.receipts;
CREATE TRIGGER trg_receipts_append_only
    BEFORE UPDATE OR DELETE ON deploy.receipts
    FOR EACH ROW
    EXECUTE FUNCTION deploy.prevent_receipt_mutation();

-- ── 6. deploy.v_fleet_release_status ────────────────────────────────────────
CREATE OR REPLACE VIEW deploy.v_fleet_release_status AS
WITH target_release AS (
    SELECT r.release_id,
           r.release_key,
           r.repository,
           r.branch,
           r.merged_sha,
           r.desired_sha,
           r.min_migration_label,
           r.ci_run_id,
           r.state AS release_state,
           r.approved_by,
           r.approved_at,
           r.halted_reason,
           r.created_at,
           r.updated_at
      FROM deploy.releases r
     ORDER BY CASE WHEN r.state IN ('approved', 'running') THEN 0 ELSE 1 END,
              r.created_at DESC,
              r.release_id DESC
     LIMIT 1
),
topology AS (
    SELECT DISTINCT
           tr.release_id,
           tr.release_key,
           tr.merged_sha,
           tr.desired_sha,
           tr.release_state,
           tr.min_migration_label,
           tr.approved_by,
           tr.approved_at,
           ts.hostname AS host,
           ss.service_name AS service,
           ss.wave,
           ss.unit_name,
           ep.port,
           ep.status AS endpoint_status,
           ep.last_heartbeat
      FROM target_release tr
      JOIN deploy.service_specs ss
        ON ss.enabled IS TRUE
      JOIN terrain.service_endpoints ep
        ON ep.instance = ss.service_name
        OR (ss.unit_name IS NOT NULL AND ep.unit = ss.unit_name)
      JOIN terrain.servers ts
        ON ts.active_flag IS TRUE
       AND (
           ts.hostname = ep.host
           OR ts.ip_address = host(ep.ip)
           OR ts.ip_address = ep.ip::text
       )
),
latest_pass AS (
    SELECT DISTINCT ON (host, service)
           host,
           service,
           to_sha AS running_sha,
           verified_at,
           recorded_at,
           receipt_id,
           release_id AS verified_release_id,
           attempt,
           detail_json
      FROM deploy.receipts
     WHERE outcome = 'pass'
     ORDER BY host, service, COALESCE(verified_at, recorded_at) DESC, recorded_at DESC, attempt DESC, receipt_id DESC
),
latest_for_release AS (
    SELECT DISTINCT ON (release_id, host, service)
           release_id,
           host,
           service,
           outcome AS latest_outcome,
           attempt AS latest_attempt,
           recorded_at AS latest_recorded_at,
           receipt_id AS latest_receipt_id,
           detail_json AS latest_detail_json
      FROM deploy.receipts
     ORDER BY release_id, host, service, attempt DESC, recorded_at DESC, receipt_id DESC
)
SELECT
    t.release_id,
    t.release_key,
    t.host,
    t.service,
    t.wave,
    t.unit_name,
    t.port,
    t.endpoint_status,
    t.last_heartbeat,
    t.merged_sha,
    t.desired_sha AS approved_desired_sha,
    lp.running_sha,
    t.release_state,
    t.min_migration_label,
    t.approved_by,
    t.approved_at,
    lp.verified_at,
    CASE
        WHEN lp.running_sha IS NULL
            THEN 'unverified'
        WHEN t.release_state = 'draft' AND lp.running_sha <> t.merged_sha
            THEN 'merged_not_approved'
        WHEN lp.running_sha = t.desired_sha
            THEN 'current'
        WHEN lp.running_sha = t.merged_sha AND t.merged_sha <> t.desired_sha
            THEN 'merged_not_approved'
        ELSE 'drifted'
    END AS status,
    lp.verified_release_id,
    lp.receipt_id,
    lp.detail_json,
    lr.latest_outcome,
    lr.latest_attempt,
    lr.latest_recorded_at,
    lr.latest_receipt_id
FROM topology t
LEFT JOIN latest_pass lp
  ON lp.host = t.host
 AND lp.service = t.service
LEFT JOIN latest_for_release lr
  ON lr.release_id = t.release_id
 AND lr.host = t.host
 AND lr.service = t.service;

COMMENT ON VIEW deploy.v_fleet_release_status IS
    'Canonical per-(host, service) fleet release status joining the active (or latest) deploy.releases row, enabled deploy.service_specs, active terrain.servers, terrain.service_endpoints, and latest deploy.receipts.';

-- ── 7. Self-register in resolution.migration_ledger ─────────────────────────
DO $$
BEGIN
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger
            (schema_name, migration_label, description, applied_by)
        VALUES
            (
                'sql',
                'V246__deploy_release_control_plane',
                'Add deploy release, service specification, append-only receipt, and canonical fleet status control-plane surfaces.',
                current_user
            )
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;

COMMIT;
