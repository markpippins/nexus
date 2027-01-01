-- PostgreSQL persistence for the JVM Correspondence kernel (requires V250).
-- Run as the owner before selecting NEXUS_CORRESPONDENCE_STORE=postgres.
-- First launch only: set NEXUS_CORRESPONDENCE_IMPORT_PATH to an existing
-- JVM JSON store, or NEXUS_CORRESPONDENCE_INITIALIZE_EMPTY=true for a new
-- installation. Quiesce file writers first and retain a backup. Remove the
-- bootstrap option after cutover. Never switch back to a stale file.
BEGIN;

-- V250 does not carry all JVM state, e.g. pending predecessor identities,
-- package conflicts and finding histories. Preserve each changed record
-- losslessly alongside the immutable V250 intake rows in one transaction.
CREATE TABLE IF NOT EXISTS correspondence.jvm_state (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bucket text NOT NULL CHECK (bucket IN
        ('bootstrap','messages','packages','packageRequests','packageConflicts','collisions','findings')),
    item_key text NOT NULL,
    payload json NOT NULL CHECK (json_typeof(payload) = 'object'),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS idx_correspondence_jvm_latest
    ON correspondence.jvm_state (bucket, item_key, id DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_correspondence_jvm_bootstrap
    ON correspondence.jvm_state (bucket) WHERE bucket='bootstrap';
DROP TRIGGER IF EXISTS trg_jvm_state_append_only ON correspondence.jvm_state;
CREATE TRIGGER trg_jvm_state_append_only BEFORE UPDATE OR DELETE ON correspondence.jvm_state
    FOR EACH ROW EXECUTE FUNCTION correspondence.forbid_mutation();

DO $$
BEGIN
    IF to_regrole('gestalt_app') IS NOT NULL THEN
        GRANT USAGE ON SCHEMA correspondence TO gestalt_app;
        GRANT SELECT, INSERT ON correspondence.jvm_state, correspondence.messages,
            correspondence.delivery_attempts, correspondence.receipts,
            correspondence.collision_quarantine TO gestalt_app;
    END IF;
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger (schema_name, migration_label, description, applied_by)
        VALUES ('sql','V251__correspondence_jvm_store','JVM correspondence recovery journal and narrow runtime access',current_user)
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;
COMMIT;
