-- =============================================================================
-- V249: Durable PostgreSQL Idempotency Store for WorkRequest Dispense (NX-01).
--
-- Replaces non-durable in-process dispense idempotency caching with an atomic
-- PostgreSQL-backed idempotency table reserved and finalized inside the same
-- BEGIN..COMMIT transaction as `work_request_claim_next` and
-- `tackle.role_leases` budget consumption.
--
-- Guarantees:
--   1. Concurrent callers supplying the same `idempotency_key` serialize on the
--      PRIMARY KEY unique index inside PostgreSQL before claiming or debiting.
--   2. Process restarts, cold caches, and commit-before-response retries replay
--      the exact persisted dispense response with zero second claim or debit.
--   3. Reusing an `idempotency_key` with a different target or authority
--      fingerprint fails closed with HTTP 409 (`SCOPE_MISMATCH` /
--      `LEASE_MISMATCH`).
--   4. Failed or `queue_empty` transactions roll back their uncommitted
--      reservation cleanly without poisoning the key.
--
-- Design invariants:
--   - Additive/safe, single transaction (`lock_timeout = '5s'`,
--     `statement_timeout = '60s'`), NO `CREATE INDEX CONCURRENTLY`.
--   - Zero seed rows; idempotent & transactional-replay safe.
--   - Self-registers ('sql', 'V249__work_request_dispense_idempotency') in
--     `resolution.migration_ledger`.
-- =============================================================================

BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- ── 1. Preflight checks (fail-closed before any DDL) ────────────────────────
DO $$
DECLARE
    v_missing_tbl text;
BEGIN
    SELECT string_agg(req.tbl, ', ')
      INTO v_missing_tbl
      FROM (VALUES
          ('resolution.work_request'),
          ('resolution.work_request_claim'),
          ('tackle.role_leases'),
          ('resolution.migration_ledger')
      ) AS req(tbl)
     WHERE to_regclass(req.tbl) IS NULL;

    IF v_missing_tbl IS NOT NULL THEN
        RAISE EXCEPTION 'V249 preflight failed: missing required base relation(s): %', v_missing_tbl;
    END IF;
END $$;

-- ── 2. Create durable dispense idempotency table ────────────────────────────
CREATE TABLE IF NOT EXISTS resolution.work_request_dispense_idempotency (
    idempotency_key       text        PRIMARY KEY
                                      CHECK (length(btrim(idempotency_key)) > 0 AND length(idempotency_key) <= 128),
    authority_fingerprint text        NOT NULL CHECK (length(btrim(authority_fingerprint)) > 0),
    role                  text        NOT NULL CHECK (length(btrim(role)) > 0),
    scope                 text        NOT NULL DEFAULT 'default' CHECK (length(btrim(scope)) > 0),
    channel               text,
    holder_session_id     text,
    campaign              text,
    lease_id              uuid,
    claim_id              uuid        REFERENCES resolution.work_request_claim(id) ON DELETE SET NULL,
    request_id            uuid        REFERENCES resolution.work_request(id) ON DELETE SET NULL,
    response_status       integer     NOT NULL DEFAULT 0,
    response_body         jsonb       NOT NULL DEFAULT '{}'::jsonb,
    created_at            timestamptz NOT NULL DEFAULT NOW(),
    updated_at            timestamptz NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_wr_dispense_idempotency_created_at
    ON resolution.work_request_dispense_idempotency (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_wr_dispense_idempotency_claim_id
    ON resolution.work_request_dispense_idempotency (claim_id)
    WHERE claim_id IS NOT NULL;

COMMENT ON TABLE resolution.work_request_dispense_idempotency IS
    'NX-01 durable transactional idempotency records for POST /api/work-requests/dispense; prevents duplicate claims and lease debits across retries, restarts, and concurrent callers.';

-- ── 3. Self-register in resolution.migration_ledger ─────────────────────────
DO $$
BEGIN
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger
            (schema_name, migration_label, description, applied_by)
        VALUES
            (
                'sql',
                'V249__work_request_dispense_idempotency',
                'Create durable resolution.work_request_dispense_idempotency table for transactional NX-01 dispense idempotency.',
                current_user
            )
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;

COMMIT;
