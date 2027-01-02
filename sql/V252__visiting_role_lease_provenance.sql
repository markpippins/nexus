-- =============================================================================
-- V252: Visiting Role-Lease Provenance & Append-Only Admission Audit Ledger
--
-- Plan #8261700 — Cross-Instance Agent Mobility Phase 1 (NC-04):
--   1. Extends `tackle.role_leases` with nullable cross-instance provenance
--      columns (`origin_instance_id`, `home_lease_ref`, `doctrine_digest`) so
--      visiting agents carry verifiable provenance without breaking local leases.
--   2. Adds `chk_visiting_lease_not_default_scope` forbidding any visiting lease
--      (`origin_instance_id IS NOT NULL`) from targeting `scope = 'default'`.
--   3. Creates append-only `correspondence.visiting_lease_admissions` protected
--      by `correspondence.forbid_mutation()` to record deterministic,
--      non-commissioning admission evaluations (`ambient_access_granted = false`,
--      `automatic_work_commissioned = 0`).
--   4. Self-registers `V252__visiting_role_lease_provenance` in
--      `resolution.migration_ledger` when the ledger table exists.
--
-- Design invariants:
--   - Additive/safe, single transaction (`lock_timeout = '5s'`,
--     `statement_timeout = '60s'`), fully idempotent.
--   - Zero seed rows; does not enroll peers or grant authority.
--   - Apply only after explicit operator approval.
-- =============================================================================

BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- ── 1. Ensure correspondence schema + append-only trigger function exist ────
CREATE SCHEMA IF NOT EXISTS correspondence;

CREATE OR REPLACE FUNCTION correspondence.forbid_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'correspondence.% is append-only: % blocked for row %',
        TG_TABLE_NAME, TG_OP, OLD.id USING ERRCODE = 'restrict_violation';
END;
$$;

-- ── 2. tackle.role_leases: visiting provenance columns & scope guard ────────
DO $$
BEGIN
    IF to_regclass('tackle.role_leases') IS NOT NULL THEN
        ALTER TABLE tackle.role_leases
            ADD COLUMN IF NOT EXISTS origin_instance_id text;

        ALTER TABLE tackle.role_leases
            ADD COLUMN IF NOT EXISTS home_lease_ref text;

        ALTER TABLE tackle.role_leases
            ADD COLUMN IF NOT EXISTS doctrine_digest text;

        IF NOT EXISTS (
            SELECT 1
              FROM pg_constraint
             WHERE conrelid = 'tackle.role_leases'::regclass
               AND conname = 'chk_visiting_lease_not_default_scope'
        ) THEN
            ALTER TABLE tackle.role_leases
                ADD CONSTRAINT chk_visiting_lease_not_default_scope
                CHECK (NOT (origin_instance_id IS NOT NULL AND scope = 'default'));
        END IF;

        COMMENT ON COLUMN tackle.role_leases.origin_instance_id IS
            'Home Nexus instance ID for a visiting role lease (NULL for local leases; V252).';
        COMMENT ON COLUMN tackle.role_leases.home_lease_ref IS
            'Reference to the visitor''s active home-instance lease (NULL for local leases; V252).';
        COMMENT ON COLUMN tackle.role_leases.doctrine_digest IS
            'SHA-256 digest of the host doctrine acknowledged by the visitor at admission (V252).';
    END IF;
END $$;

-- ── 3. correspondence.visiting_lease_admissions (append-only audit ledger) ──
CREATE TABLE IF NOT EXISTS correspondence.visiting_lease_admissions (
    id                          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    admission_id                text NOT NULL UNIQUE,
    origin_instance_id          text NOT NULL,
    home_lease_ref              text NOT NULL,
    role                        text NOT NULL,
    requested_scope             text NOT NULL,
    channel                     text NOT NULL,
    ttl_seconds                 integer NOT NULL CHECK (ttl_seconds > 0),
    budget_units                integer NOT NULL CHECK (budget_units > 0),
    presented_doctrine_digest   text NOT NULL,
    opportunity_id              text,
    verdict                     text NOT NULL CHECK (verdict IN ('admitted', 'denied')),
    reason                      text NOT NULL,
    ambient_access_granted      boolean NOT NULL DEFAULT false CHECK (NOT ambient_access_granted),
    automatic_work_commissioned integer NOT NULL DEFAULT 0 CHECK (automatic_work_commissioned = 0),
    recorded_at                 timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_visiting_lease_admissions_origin_recorded
    ON correspondence.visiting_lease_admissions (origin_instance_id, recorded_at DESC);

CREATE INDEX IF NOT EXISTS idx_visiting_lease_admissions_role_scope_verdict
    ON correspondence.visiting_lease_admissions (role, requested_scope, verdict);

DROP TRIGGER IF EXISTS trg_visiting_lease_admissions_append_only
    ON correspondence.visiting_lease_admissions;

CREATE TRIGGER trg_visiting_lease_admissions_append_only
    BEFORE UPDATE OR DELETE ON correspondence.visiting_lease_admissions
    FOR EACH ROW EXECUTE FUNCTION correspondence.forbid_mutation();

COMMENT ON TABLE correspondence.visiting_lease_admissions IS
    'Append-only NC-04 visiting-role admission evaluation ledger (V252); non-commissioning and mutation-protected.';

-- ── 4. Self-register in resolution.migration_ledger (if present) ────────────
DO $$
BEGIN
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger
            (schema_name, migration_label, description, applied_by)
        VALUES
            (
                'sql',
                'V252__visiting_role_lease_provenance',
                'Add visiting provenance columns and non-default scope check to tackle.role_leases; create append-only correspondence.visiting_lease_admissions table.',
                current_user
            )
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;

COMMIT;
