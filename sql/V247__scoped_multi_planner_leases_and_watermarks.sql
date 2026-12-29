-- =============================================================================
-- V247: Multi-Planner Scoped Leases, Inbox Pointers & Blackboard Checkpoints.
--
-- Track 2 — Scoped Multi-Planner Concurrency & WorkRequest Channel Support:
--   Enables multiple concurrent interactive sessions of the same role (e.g.
--   `--role planner --scope gestalt` and `--role planner --scope rust`) to hold
--   simultaneous ACTIVE role leases, isolated inbox delivery watermarks, and
--   isolated V192 coordination blackboard checkpoints — while remaining 100%
--   backwards-compatible when `scope` is omitted (`DEFAULT 'default'`).
--   Also extends `tackle.role_leases.channel` with `'workrequest'` so Track 4's
--   Pez Dispenser worker pool is unblocked cleanly.
--
-- Surfaces modified:
--   1. tackle.role_leases
--        - ADD COLUMN scope text NOT NULL DEFAULT 'default'
--          CHECK (length(btrim(scope)) > 0)
--        - ADD COLUMN holder_session_id text (nullable)
--        - Replace ACTIVE unique index(es) with
--          idx_role_leases_active_per_role_channel_scope
--          UNIQUE (role, channel, scope) WHERE status = 'ACTIVE'
--        - Extend role_leases_channel_check with 'workrequest'
--   2. nebula.role_inbox_pointers
--        - ADD COLUMN scope text NOT NULL DEFAULT 'default'
--          CHECK (length(btrim(scope)) > 0)
--        - Replace PRIMARY KEY (role) with PRIMARY KEY (role, scope)
--   3. nebula.coordination_checkpoints
--        - ADD COLUMN scope text NOT NULL DEFAULT 'default'
--          CHECK (length(btrim(scope)) > 0)
--        - Replace PRIMARY KEY (role, item_kind) with
--          PRIMARY KEY (role, scope, item_kind)
--   4. nebula.v_coordination_blackboard
--        - Preserve existing 9-column signature and pin inbox/checkpoint joins
--          to cp.scope = 'default' so adding scoped checkpoints never fans out
--          or duplicates rows for existing unscoped consumers.
--
-- Design invariants:
--   - Additive/safe, single transaction (lock_timeout = '5s',
--     statement_timeout = '60s'), NO CREATE INDEX CONCURRENTLY.
--   - Zero seed rows into tackle.* or nebula.* (existing rows inherit
--     scope = 'default' via column DEFAULT).
--   - Idempotent & transactional-replay safe through
--     bin/check-migration-ledger.py.
--   - Self-registers ('sql', 'V247__scoped_multi_planner_leases_and_watermarks')
--     in resolution.migration_ledger.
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
          ('tackle.role_leases'),
          ('nebula.role_inbox_pointers'),
          ('nebula.coordination_checkpoints'),
          ('nebula.v_coordination_blackboard'),
          ('resolution.migration_ledger')
      ) AS req(tbl)
     WHERE to_regclass(req.tbl) IS NULL;

    IF v_missing_tbl IS NOT NULL THEN
        RAISE EXCEPTION 'V247 preflight failed: missing required base relation(s): %', v_missing_tbl;
    END IF;

    SELECT string_agg(req.sch || '.' || req.tbl || '.' || req.col, ', ')
      INTO v_missing_col
      FROM (VALUES
          ('tackle', 'role_leases', 'id'),
          ('tackle', 'role_leases', 'role'),
          ('tackle', 'role_leases', 'channel'),
          ('tackle', 'role_leases', 'status'),
          ('nebula', 'role_inbox_pointers', 'role'),
          ('nebula', 'role_inbox_pointers', 'pointer'),
          ('nebula', 'role_inbox_pointers', 'updated_at'),
          ('nebula', 'coordination_checkpoints', 'role'),
          ('nebula', 'coordination_checkpoints', 'item_kind'),
          ('nebula', 'coordination_checkpoints', 'last_reviewed_at'),
          ('nebula', 'coordination_checkpoints', 'reviewed_by_model'),
          ('nebula', 'coordination_checkpoints', 'note'),
          ('nebula', 'coordination_checkpoints', 'updated_at'),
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
        RAISE EXCEPTION 'V247 preflight failed: missing required column(s): %', v_missing_col;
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
        RAISE EXCEPTION 'V247 preflight failed: resolution.migration_ledger lacks a UNIQUE index/constraint on (schema_name, migration_label)';
    END IF;
END $$;

-- ── 2. tackle.role_leases: scope, holder_session_id, unique index, channel ──
ALTER TABLE tackle.role_leases
    ADD COLUMN IF NOT EXISTS scope text NOT NULL DEFAULT 'default';

ALTER TABLE tackle.role_leases
    ADD COLUMN IF NOT EXISTS holder_session_id text;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'tackle.role_leases'::regclass
           AND conname = 'role_leases_scope_nonempty_check'
    ) THEN
        ALTER TABLE tackle.role_leases
            ADD CONSTRAINT role_leases_scope_nonempty_check
            CHECK (length(btrim(scope)) > 0);
    END IF;
END $$;

-- Drop legacy per-role and per-(role, channel) ACTIVE uniqueness indexes
-- before creating the scoped per-(role, channel, scope) ACTIVE unique index.
DROP INDEX IF EXISTS tackle.idx_role_leases_active_per_role;
DROP INDEX IF EXISTS tackle.idx_role_leases_active_per_role_channel;

CREATE UNIQUE INDEX IF NOT EXISTS idx_role_leases_active_per_role_channel_scope
    ON tackle.role_leases (role, channel, scope)
    WHERE (status = 'ACTIVE');

-- Extend channel vocabulary with 'workrequest' (idempotent, mirroring V168).
DO $$
DECLARE
    v_def text;
BEGIN
    SELECT pg_get_constraintdef(oid)
      INTO v_def
      FROM pg_constraint
     WHERE conrelid = 'tackle.role_leases'::regclass
       AND conname = 'role_leases_channel_check';

    IF v_def IS NULL OR v_def NOT LIKE '%workrequest%' THEN
        ALTER TABLE tackle.role_leases DROP CONSTRAINT IF EXISTS role_leases_channel_check;
        ALTER TABLE tackle.role_leases ADD CONSTRAINT role_leases_channel_check
            CHECK (channel = ANY (ARRAY[
                'interactive'::text,
                'opencode'::text,
                'ollama'::text,
                'ui-fleet'::text,
                'workrequest'::text,
                'unknown'::text
            ]));
    END IF;
END $$;

COMMENT ON COLUMN tackle.role_leases.scope IS
    'Isolation scope for concurrent sessions of the same (role, channel) (V247). Defaults to ''default'' for backwards compatibility.';
COMMENT ON COLUMN tackle.role_leases.holder_session_id IS
    'Optional session identifier of the lease holder (e.g. FreeBuff session ID) for shift correlation (V247).';

-- ── 3. nebula.role_inbox_pointers: scope + composite PK (role, scope) ───────
ALTER TABLE nebula.role_inbox_pointers
    ADD COLUMN IF NOT EXISTS scope text NOT NULL DEFAULT 'default';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'nebula.role_inbox_pointers'::regclass
           AND conname = 'role_inbox_pointers_scope_nonempty_check'
    ) THEN
        ALTER TABLE nebula.role_inbox_pointers
            ADD CONSTRAINT role_inbox_pointers_scope_nonempty_check
            CHECK (length(btrim(scope)) > 0);
    END IF;
END $$;

DO $$
DECLARE
    v_pk_name text;
    v_pk_cols text[];
BEGIN
    SELECT c.conname,
           array_agg(a.attname::text ORDER BY k.ord)
      INTO v_pk_name, v_pk_cols
      FROM pg_constraint c
      CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
      JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
     WHERE c.conrelid = 'nebula.role_inbox_pointers'::regclass
       AND c.contype = 'p'
     GROUP BY c.conname;

    IF v_pk_cols IS DISTINCT FROM ARRAY['role', 'scope'] THEN
        IF v_pk_name IS NOT NULL THEN
            EXECUTE format('ALTER TABLE nebula.role_inbox_pointers DROP CONSTRAINT %I', v_pk_name);
        END IF;
        ALTER TABLE nebula.role_inbox_pointers
            ADD CONSTRAINT role_inbox_pointers_pkey PRIMARY KEY (role, scope);
    END IF;
END $$;

COMMENT ON COLUMN nebula.role_inbox_pointers.scope IS
    'Isolation scope for per-session inbox delivery watermarks (V247). Defaults to ''default'' matching inbox:pointer:<role>.';

-- ── 4. nebula.coordination_checkpoints: scope + PK (role, scope, item_kind) ─
ALTER TABLE nebula.coordination_checkpoints
    ADD COLUMN IF NOT EXISTS scope text NOT NULL DEFAULT 'default';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'nebula.coordination_checkpoints'::regclass
           AND conname = 'coordination_checkpoints_scope_nonempty_check'
    ) THEN
        ALTER TABLE nebula.coordination_checkpoints
            ADD CONSTRAINT coordination_checkpoints_scope_nonempty_check
            CHECK (length(btrim(scope)) > 0);
    END IF;
END $$;

DO $$
DECLARE
    v_pk_name text;
    v_pk_cols text[];
BEGIN
    SELECT c.conname,
           array_agg(a.attname::text ORDER BY k.ord)
      INTO v_pk_name, v_pk_cols
      FROM pg_constraint c
      CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
      JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
     WHERE c.conrelid = 'nebula.coordination_checkpoints'::regclass
       AND c.contype = 'p'
     GROUP BY c.conname;

    IF v_pk_cols IS DISTINCT FROM ARRAY['role', 'scope', 'item_kind'] THEN
        IF v_pk_name IS NOT NULL THEN
            EXECUTE format('ALTER TABLE nebula.coordination_checkpoints DROP CONSTRAINT %I', v_pk_name);
        END IF;
        ALTER TABLE nebula.coordination_checkpoints
            ADD CONSTRAINT coordination_checkpoints_pk PRIMARY KEY (role, scope, item_kind);
    END IF;
END $$;

COMMENT ON COLUMN nebula.coordination_checkpoints.scope IS
    'Isolation scope for concurrent per-role blackboard checkpoints (V247). Defaults to ''default''.';

-- ── 5. nebula.v_coordination_blackboard: pin default scope (no fan-out) ─────
-- Preserves the exact 9-column signature for existing unscoped consumers so
-- adding non-default scoped checkpoints never duplicates inbox/checkpoint rows.
CREATE OR REPLACE VIEW nebula.v_coordination_blackboard AS
WITH todo_base AS (
    SELECT p.id AS thread_id,
           p.title,
           p.created,
           p.rating,
           (regexp_match((p.title)::text, '^\[([a-z0-9-]+)'::text))[1] AS raw_token,
           (EXISTS (
               SELECT 1
                 FROM assembly.comments c
                WHERE c.post_id = p.id
                  AND c.role = (
                      SELECT r.name
                        FROM nebula.roles r
                       WHERE r.name = (regexp_match((p.title)::text, '^\[([a-z0-9-]+)'::text))[1]
                  )
           )) AS addressee_commented
      FROM assembly.posts p
      JOIN assembly.forums f ON f.id = p.forum_uuid
     WHERE (f.slug)::text = 'to-do'::text
),
todo_routed AS (
    SELECT t.thread_id,
           t.title,
           t.created,
           t.rating,
           t.raw_token,
           t.addressee_commented,
           r.name AS routed_role,
           (t.rating = ANY (ARRAY[(2)::bigint, (3)::bigint, (8)::bigint])) AS in_flight,
           (t.rating = ANY (ARRAY[(4)::bigint, (5)::bigint, (7)::bigint])) AS done
      FROM todo_base t
      LEFT JOIN nebula.roles r ON r.name = t.raw_token
)
SELECT 'todo'::text AS item_kind,
       tr.thread_id AS item_id,
       tr.title,
       tr.routed_role,
       CASE
           WHEN tr.routed_role IS NULL THEN 'unrouted'::text
           WHEN tr.done THEN 'done'::text
           WHEN tr.in_flight THEN 'in-flight'::text
           WHEN tr.rating = 6 THEN 'action-needed'::text
           WHEN tr.addressee_commented THEN 'in-flight'::text
           WHEN (((now() AT TIME ZONE 'UTC'::text))::timestamp with time zone - (tr.created AT TIME ZONE 'UTC'::text)) > '14 days'::interval THEN 'stale'::text
           WHEN (((now() AT TIME ZONE 'UTC'::text))::timestamp with time zone - (tr.created AT TIME ZONE 'UTC'::text)) > '72:00:00'::interval THEN 'awaiting-pickup'::text
           ELSE 'action-needed'::text
       END AS bucket,
       tr.rating AS status_rating,
       tr.created,
       CASE
           WHEN tr.routed_role IS NULL THEN 'no leading role token or token not in nebula.roles'::text
           WHEN tr.done THEN 'terminal state (accepted/rejected/closed)'::text
           WHEN tr.in_flight THEN 'picked up / in progress / operator-approved'::text
           WHEN tr.rating = 6 THEN 'reopened — needs another pass'::text
           WHEN tr.addressee_commented THEN 'acknowledged by addressee but status never advanced — policy §6 violation'::text
           WHEN (((now() AT TIME ZONE 'UTC'::text))::timestamp with time zone - (tr.created AT TIME ZONE 'UTC'::text)) > '14 days'::interval THEN 'STALE-UNACKED: >14d, no addressee-role comment'::text
           WHEN (((now() AT TIME ZONE 'UTC'::text))::timestamp with time zone - (tr.created AT TIME ZONE 'UTC'::text)) > '72:00:00'::interval THEN 'past 72h ack SLA — awaiting visible pickup'::text
           ELSE 'inside 72h ack SLA'::text
       END AS reason,
       (SELECT max(c.created) AS max
          FROM assembly.comments c
         WHERE c.post_id = tr.thread_id) AS last_activity_at
  FROM todo_routed tr
UNION ALL
SELECT 'inbox'::text AS item_kind,
       ar.id AS item_id,
       left(ar.title, 200) AS title,
       SUBSTRING(t.role FROM 4) AS routed_role,
       CASE
           WHEN ar.created_at >= COALESCE(cp.last_reviewed_at, to_timestamp((0)::double precision)) THEN 'action-needed'::text
           ELSE 'seen'::text
       END AS bucket,
       NULL::bigint AS status_rating,
       ar.created_at AS created,
       CASE
           WHEN ar.created_at >= COALESCE(cp.last_reviewed_at, to_timestamp((0)::double precision)) THEN ('tagged '::text || t.role) || ' — newer than inbox checkpoint'::text
           ELSE 'predates inbox checkpoint'::text
       END AS reason,
       ar.created_at AS last_activity_at
  FROM nebula.agent_records_history ar
  CROSS JOIN LATERAL unnest(ar.tags) t(role)
  LEFT JOIN nebula.coordination_checkpoints cp
    ON cp.role = SUBSTRING(t.role FROM 4)
   AND cp.scope = 'default'
   AND cp.item_kind = 'inbox'::text
 WHERE t.role ~~ 'to:%'::text
   AND length(t.role) > 3
   AND EXISTS (
       SELECT 1
         FROM nebula.roles r
        WHERE r.name = SUBSTRING(t.role FROM 4)
   )
UNION ALL
SELECT cp.item_kind,
       NULL::uuid AS item_id,
       ((cp.role || ' / '::text) || cp.item_kind) || ' checkpoint'::text AS title,
       cp.role AS routed_role,
       'checkpoint'::text AS bucket,
       NULL::bigint AS status_rating,
       cp.last_reviewed_at AS created,
       CASE
           WHEN cp.last_reviewed_at = to_timestamp((0)::double precision) THEN 'never reviewed'::text
           ELSE ('reviewed '::text || to_char(cp.last_reviewed_at, 'YYYY-MM-DD HH24:MI'::text)) || 'Z'::text
       END AS reason,
       cp.updated_at AS last_activity_at
  FROM nebula.coordination_checkpoints cp
 WHERE cp.scope = 'default';

COMMENT ON VIEW nebula.v_coordination_blackboard IS
    'The coordination blackboard (V192, updated V247): derived per-role default-scope attention fold over to-do threads + tagged agent records + checkpoint freshness. Pinned to scope=''default'' for backwards compatibility; non-default scopes fold against nebula.coordination_checkpoints(role, scope, item_kind).';

-- ── 6. Self-register in resolution.migration_ledger ─────────────────────────
DO $$
BEGIN
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger
            (schema_name, migration_label, description, applied_by)
        VALUES
            (
                'sql',
                'V247__scoped_multi_planner_leases_and_watermarks',
                'Add scope and holder_session_id to tackle.role_leases, workrequest channel support, and composite scope PKs on nebula.role_inbox_pointers and nebula.coordination_checkpoints.',
                current_user
            )
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;

COMMIT;
