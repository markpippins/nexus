-- =============================================================================
-- V248: Seed deploy.service_specs & fix deploy.v_fleet_release_status join.
--
-- Plan #8261681 (Slice 2A — Fleet Release Automation):
--   1. Updates deploy.v_fleet_release_status so terrain.service_endpoints joins
--      exclude RETIRED rows and match bare systemd unit names (e.g.
--      'nebula-srv') alongside full '.service' unit names and instance names.
--      Preserves the exact V246 column list and types.
--   2. Idempotently seeds deploy.service_specs across all 4 release waves
--      (Wave 0 migration gate, Wave 1 core APIs/MCPs/Moleculer twins,
--      Wave 2 Operator UIs, Wave 3 drain-gated workers) with valid DAG
--      dependencies and shell=False-compliant build commands.
--   3. Self-registers ('sql', 'V248__deploy_service_specs_seed_and_view_fix')
--      in resolution.migration_ledger.
--
-- Design invariants:
--   - Single balanced transaction (BEGIN; ... COMMIT;) with lock/statement
--     timeouts and no CREATE INDEX CONCURRENTLY, so bin/check-migration-ledger.py
--     replays cleanly with 0 object changes.
--   - Additive / idempotent: safe to replay against any DB where V246 is live.
-- =============================================================================

BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- ── 1. Preflight checks (fail-closed before any DDL/DML) ────────────────────
DO $$
DECLARE
    v_missing_tbl text;
    v_missing_col text;
    v_has_ledger_uq boolean := false;
BEGIN
    SELECT string_agg(req.tbl, ', ')
      INTO v_missing_tbl
      FROM (VALUES
          ('deploy.service_specs'),
          ('deploy.releases'),
          ('deploy.receipts'),
          ('terrain.service_endpoints'),
          ('terrain.servers'),
          ('resolution.migration_ledger')
      ) AS req(tbl)
     WHERE to_regclass(req.tbl) IS NULL;

    IF v_missing_tbl IS NOT NULL THEN
        RAISE EXCEPTION 'V248 preflight failed: missing required base relation(s): %', v_missing_tbl;
    END IF;

    SELECT string_agg(req.sch || '.' || req.tbl || '.' || req.col, ', ')
      INTO v_missing_col
      FROM (VALUES
          ('deploy', 'service_specs', 'service_name'),
          ('deploy', 'service_specs', 'enabled'),
          ('deploy', 'service_specs', 'build_command'),
          ('deploy', 'service_specs', 'unit_name'),
          ('deploy', 'service_specs', 'wave'),
          ('deploy', 'service_specs', 'dependencies'),
          ('deploy', 'service_specs', 'restart_policy'),
          ('deploy', 'service_specs', 'health_url'),
          ('deploy', 'service_specs', 'health_timeout_ms'),
          ('deploy', 'service_specs', 'health_retries'),
          ('deploy', 'service_specs', 'contract_probe'),
          ('deploy', 'service_specs', 'drain_metadata'),
          ('deploy', 'service_specs', 'metadata_json'),
          ('deploy', 'releases', 'release_id'),
          ('deploy', 'releases', 'state'),
          ('deploy', 'receipts', 'receipt_id'),
          ('deploy', 'receipts', 'outcome'),
          ('terrain', 'servers', 'hostname'),
          ('terrain', 'servers', 'ip_address'),
          ('terrain', 'servers', 'active_flag'),
          ('terrain', 'service_endpoints', 'host'),
          ('terrain', 'service_endpoints', 'instance'),
          ('terrain', 'service_endpoints', 'unit'),
          ('terrain', 'service_endpoints', 'ip'),
          ('terrain', 'service_endpoints', 'port'),
          ('terrain', 'service_endpoints', 'status'),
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
        RAISE EXCEPTION 'V248 preflight failed: missing required column(s): %', v_missing_col;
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
        RAISE EXCEPTION 'V248 preflight failed: resolution.migration_ledger lacks a UNIQUE index/constraint on (schema_name, migration_label)';
    END IF;
END $$;

-- ── 2. Fix deploy.v_fleet_release_status endpoint join ──────────────────────
-- Live DB stores bare service names in terrain.service_endpoints.unit (without
-- '.service', e.g. 'nebula-srv') while instance stores 'primary' or hostname.
-- Filter out RETIRED rows and match bare unit names in addition to instance and
-- full unit_name. Preserves the exact V246 column list and types.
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
        ON ep.status <> 'RETIRED'
       AND (
           ep.instance = ss.service_name
           OR ep.unit = ss.service_name
           OR (ss.unit_name IS NOT NULL AND (
               ep.unit = ss.unit_name
               OR ep.unit = regexp_replace(ss.unit_name, '\.service$', '')
           ))
       )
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
    'Canonical per-(host, service) fleet release status joining the active (or latest) deploy.releases row, enabled deploy.service_specs, active terrain.servers, non-RETIRED terrain.service_endpoints (bare or .service unit match), and latest deploy.receipts.';

-- ── 3. Idempotent seed of deploy.service_specs (Waves 0..3) ─────────────────
INSERT INTO deploy.service_specs (
    service_name,
    enabled,
    build_command,
    unit_name,
    wave,
    dependencies,
    restart_policy,
    health_url,
    health_timeout_ms,
    health_retries,
    contract_probe,
    drain_metadata,
    metadata_json
)
VALUES
    -- ── Wave 0: Migration gate ──────────────────────────────────────────────
    (
        'db-migrations',
        true,
        'python3 bin/check-migration-ledger.py --min-version 235',
        NULL,
        0,
        '{}'::text[],
        'halt_on_failure',
        NULL,
        30000,
        1,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"migration","purpose":"wave0-ledger-gate"}'::jsonb
    ),

    -- ── Wave 1: Core TypeScript, Python, JVM & Moleculer APIs / MCPs ────────
    (
        'nebula-srv',
        true,
        'cd typescript/nebula-srv && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'nebula-srv.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:3101/health',
        15000,
        3,
        '{"method":"GET","path":"/api/fleet/release-status","expectStatus":200}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'nebula-mcp',
        true,
        'cd typescript/nebula-mcp && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'nebula-mcp-sse.service',
        1,
        ARRAY['db-migrations', 'nebula-srv'],
        'halt_on_failure',
        'http://localhost:3102/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"mcp","runtime":"typescript"}'::jsonb
    ),
    (
        'assembly-srv',
        true,
        'cd typescript/assembly-srv && npm ci --prefer-offline --no-audit --no-fund && npm run typecheck',
        'assembly-srv.service',
        1,
        ARRAY['db-migrations', 'nebula-srv'],
        'halt_on_failure',
        'http://localhost:3107/health',
        15000,
        3,
        '{"method":"GET","path":"/api/forums","expectStatus":200}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'tackle-srv',
        true,
        'cd typescript/tackle-srv && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'tackle-srv.service',
        1,
        ARRAY['db-migrations', 'nebula-srv'],
        'halt_on_failure',
        'http://localhost:3410/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'tackle-mcp',
        true,
        'cd typescript/tackle-mcp && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'tackle-mcp.service',
        1,
        ARRAY['tackle-srv'],
        'halt_on_failure',
        'http://localhost:3400/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"mcp","runtime":"typescript"}'::jsonb
    ),
    (
        'role-memory-srv',
        true,
        'cd typescript/role-memory-srv && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'role-memory-srv.service',
        1,
        ARRAY['db-migrations', 'tackle-srv'],
        'halt_on_failure',
        'http://localhost:3500/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'wind-srv',
        true,
        'cd typescript/wind-srv && npm ci --prefer-offline --no-audit --no-fund && npm run typecheck',
        'wind-srv.service',
        1,
        ARRAY['db-migrations', 'nebula-srv'],
        'halt_on_failure',
        'http://localhost:3300/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'conduit-kernel',
        true,
        'cd python/conduit && python3 -m py_compile main.py',
        'conduit-kernel.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:3103/healthz',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"python"}'::jsonb
    ),
    (
        'conduit-srv',
        true,
        'cd typescript/conduit-srv && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'conduit-srv.service',
        1,
        ARRAY['db-migrations', 'conduit-kernel'],
        'halt_on_failure',
        'http://localhost:3104/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'conduit-mcp',
        true,
        'cd typescript/conduit-mcp && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'conduit-mcp.service',
        1,
        ARRAY['db-migrations', 'conduit-srv'],
        'halt_on_failure',
        'http://localhost:3100/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"mcp","runtime":"typescript"}'::jsonb
    ),
    (
        'cascade-srv',
        true,
        'cd typescript/cascade-srv && npm run build',
        'cascade-srv.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:3106/',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'execution-srv',
        true,
        'cd typescript/execution-srv && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'execution-srv.service',
        1,
        ARRAY['db-migrations', 'conduit-kernel'],
        'halt_on_failure',
        'http://localhost:3110/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'knowledge-srv',
        true,
        'cd typescript/knowledge-srv && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'knowledge-srv.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:3109/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'semantics-srv',
        true,
        'cd typescript/semantics-srv && npm run build',
        'semantics-srv.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:3160/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'resolution-srv',
        true,
        'cd typescript/resolution-srv && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'resolution-srv.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:3171/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"typescript"}'::jsonb
    ),
    (
        'substance',
        true,
        'cd python/substance && python3 -m py_compile main.py',
        'substance.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:3115/healthz',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"python"}'::jsonb
    ),
    (
        'peb-kernel',
        true,
        'cd python/peb-kernel && python3 -m compileall -q src',
        'peb-kernel.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:8098/actuator/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"python"}'::jsonb
    ),
    (
        'nexus-core',
        true,
        'cd jvm/spring/nexus-core && mvn -q -DskipTests package',
        'nexus-core.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:8092/actuator/health',
        30000,
        6,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"api","runtime":"jvm"}'::jsonb
    ),
    (
        'moleculer-nebula',
        true,
        'cd moleculer/nebula && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'moleculer-nebula.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:4101/health',
        15000,
        3,
        '{"method":"GET","path":"/api/fleet/release-status","expectStatus":200}'::jsonb,
        '{}'::jsonb,
        '{"tier":"moleculer","runtime":"typescript"}'::jsonb
    ),
    (
        'moleculer-harness',
        true,
        'cd moleculer/harness && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'moleculer-harness.service',
        1,
        ARRAY['db-migrations', 'moleculer-nebula'],
        'halt_on_failure',
        'http://localhost:4420/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"moleculer","runtime":"typescript"}'::jsonb
    ),
    (
        'moleculer-knowledge',
        true,
        'cd moleculer/knowledge && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'moleculer-knowledge.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:4109/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"moleculer","runtime":"typescript"}'::jsonb
    ),
    (
        'file-system-server',
        true,
        NULL,
        'file-system-server.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:4042/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"systemdScope":"system"}'::jsonb
    ),
    (
        'secure-file-system-server',
        true,
        NULL,
        'secure-file-system-server.service',
        1,
        ARRAY['db-migrations'],
        'halt_on_failure',
        'http://localhost:4040/health',
        15000,
        3,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"systemdScope":"system"}'::jsonb
    ),

    -- ── Wave 2: Operator UIs ────────────────────────────────────────────────
    (
        'throttler-ui',
        true,
        'cd angular/throttler-ui && npm run build',
        'throttler-ui.service',
        2,
        ARRAY['nebula-srv'],
        'halt_on_failure',
        'http://localhost:4211/api/health',
        20000,
        4,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"ui","runtime":"vite"}'::jsonb
    ),
    (
        'nexus-console',
        true,
        'cd angular/nexus-console && npm run build',
        'nexus-console.service',
        2,
        ARRAY['nebula-srv'],
        'halt_on_failure',
        'http://localhost:4200/health',
        20000,
        4,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"ui","runtime":"angular"}'::jsonb
    ),
    (
        'nebula-ui',
        true,
        'cd angular/nebula-ui && npm run build',
        'nebula-ui.service',
        2,
        ARRAY['nebula-srv'],
        'halt_on_failure',
        'http://localhost:4210/health',
        20000,
        4,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"ui","runtime":"vite"}'::jsonb
    ),
    (
        'conduit-ui',
        true,
        'cd angular/conduit-ui && npm run build',
        'conduit-ui.service',
        2,
        ARRAY['nebula-srv', 'conduit-srv'],
        'halt_on_failure',
        'http://localhost:4201/health',
        20000,
        4,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"ui","runtime":"vite"}'::jsonb
    ),
    (
        'tackle-ui',
        true,
        'cd angular/tackle-ui && npm run build',
        'tackle-ui.service',
        2,
        ARRAY['nebula-srv', 'tackle-srv'],
        'halt_on_failure',
        'http://localhost:4202/health',
        20000,
        4,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"ui","runtime":"vite"}'::jsonb
    ),
    (
        'cascade-ui',
        true,
        'cd angular/cascade-ui && npm run build',
        'cascade-ui.service',
        2,
        ARRAY['nebula-srv', 'cascade-srv'],
        'halt_on_failure',
        'http://localhost:4203/health',
        20000,
        4,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"ui","runtime":"angular"}'::jsonb
    ),
    (
        'assembly-ui',
        true,
        'cd angular/assembly-ui && npm run build',
        'assembly-ui.service',
        2,
        ARRAY['nebula-srv', 'assembly-srv'],
        'halt_on_failure',
        'http://localhost:4214/api/health',
        20000,
        4,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"ui","runtime":"vite"}'::jsonb
    ),
    (
        'nebula-control-plane',
        true,
        'cd angular/nebula-control-plane && npm run build',
        'nebula-control-plane.service',
        2,
        ARRAY['nebula-srv'],
        'halt_on_failure',
        'http://localhost:4014/health',
        20000,
        4,
        '{}'::jsonb,
        '{}'::jsonb,
        '{"tier":"ui","runtime":"vite"}'::jsonb
    ),

    -- ── Wave 3: Workers (drain-gated) ───────────────────────────────────────
    (
        'harness-srv',
        true,
        'cd typescript/harness-srv && npm ci --prefer-offline --no-audit --no-fund && npm run build',
        'harness-srv.service',
        3,
        ARRAY['nebula-srv', 'tackle-srv', 'role-memory-srv'],
        'halt_on_failure',
        'http://localhost:3420/health',
        15000,
        3,
        '{}'::jsonb,
        '{"requiresDrain":true,"timeoutSeconds":1800}'::jsonb,
        '{"tier":"worker","runtime":"typescript"}'::jsonb
    ),
    (
        'nexus-execution-worker',
        true,
        'cd python/conduit && python3 -m py_compile execution_worker.py',
        'nexus-execution-worker.service',
        3,
        ARRAY['conduit-kernel', 'execution-srv'],
        'halt_on_failure',
        NULL,
        15000,
        3,
        '{}'::jsonb,
        '{"requiresDrain":true,"timeoutSeconds":1800}'::jsonb,
        '{"tier":"worker","runtime":"python"}'::jsonb
    ),
    (
        'wrp-bridge-daemon',
        true,
        'cd python/conduit && python3 -m py_compile bridge/daemon.py',
        'wrp-bridge-daemon.service',
        3,
        ARRAY['conduit-kernel', 'execution-srv'],
        'halt_on_failure',
        NULL,
        15000,
        3,
        '{}'::jsonb,
        '{"requiresDrain":true,"timeoutSeconds":1800}'::jsonb,
        '{"tier":"worker","runtime":"python"}'::jsonb
    ),
    (
        'cascade-admission-subscriber',
        true,
        'cd python/cascade && python3 -m py_compile admission_subscriber.py',
        'cascade-admission-subscriber.service',
        3,
        ARRAY['cascade-srv', 'conduit-kernel'],
        'halt_on_failure',
        NULL,
        15000,
        3,
        '{}'::jsonb,
        '{"requiresDrain":true,"timeoutSeconds":1800}'::jsonb,
        '{"tier":"worker","runtime":"python"}'::jsonb
    )
ON CONFLICT (service_name) DO UPDATE
    SET enabled           = EXCLUDED.enabled,
        build_command     = EXCLUDED.build_command,
        unit_name         = EXCLUDED.unit_name,
        wave              = EXCLUDED.wave,
        dependencies      = EXCLUDED.dependencies,
        restart_policy    = EXCLUDED.restart_policy,
        health_url        = EXCLUDED.health_url,
        health_timeout_ms = EXCLUDED.health_timeout_ms,
        health_retries    = EXCLUDED.health_retries,
        contract_probe    = EXCLUDED.contract_probe,
        drain_metadata    = EXCLUDED.drain_metadata,
        metadata_json     = EXCLUDED.metadata_json,
        updated_at        = now();

-- ── 4. Self-register in resolution.migration_ledger ─────────────────────────
DO $$
BEGIN
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger
            (schema_name, migration_label, description, applied_by)
        VALUES
            (
                'sql',
                'V248__deploy_service_specs_seed_and_view_fix',
                'Seed deploy.service_specs across waves 0..3 and fix deploy.v_fleet_release_status endpoint join for bare unit names and RETIRED exclusion.',
                current_user
            )
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;

COMMIT;
