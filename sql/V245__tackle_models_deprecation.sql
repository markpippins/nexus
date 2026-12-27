-- =============================================================================
-- V245: Soft-deprecation lifecycle, catalog metadata, and delete protection
--       for tackle.models.
--
-- Introduces first-class model deprecation lifecycle state on tackle.models:
--   - lifecycle_status ('active' | 'deprecated'), deprecation provenance
--     (deprecated_at, deprecated_reason, deprecated_source), optional
--     replacement_model_id self-FK, model_type, catalog_source, metadata_json.
--   - Upgrades tackle.config_bundle_verified_gate() so non-INTERACTIVE bundles
--     cannot be active unless their model is verified AND lifecycle_status =
--     'active' AND deprecated_at IS NULL (preserving the INTERACTIVE exemption).
--   - Adds trg_models_deprecation_cascade (AFTER UPDATE) to atomically retire
--     active non-INTERACTIVE bundles when a model transitions active ->
--     deprecated, stamping retired metadata and recording a REGISTRY_AUDIT
--     entry via tackle.fn_registry_audit_log(). Never auto-rearms on
--     deprecated -> active.
--   - Adds trg_models_prevent_referenced_delete (BEFORE DELETE) raising
--     foreign_key_violation if the model is referenced by tackle.config_bundle
--     (active or inactive) or tackle.agent_scheduler, while still allowing
--     unreferenced rows (e.g. test fixtures) to be deleted.
--   - Marks already-V212-retired mod-1783906424536 as deprecated.
--
-- Idempotent & transactional-replay safe (no CREATE INDEX CONCURRENTLY).
-- =============================================================================

BEGIN;

SET LOCAL lock_timeout = '5s';

-- 1. Columns on tackle.models
ALTER TABLE tackle.models
    ADD COLUMN IF NOT EXISTS lifecycle_status     TEXT        NOT NULL DEFAULT 'active',
    ADD COLUMN IF NOT EXISTS deprecated_at        TIMESTAMPTZ NULL,
    ADD COLUMN IF NOT EXISTS deprecated_reason    TEXT        NULL,
    ADD COLUMN IF NOT EXISTS deprecated_source    TEXT        NULL,
    ADD COLUMN IF NOT EXISTS replacement_model_id TEXT        NULL,
    ADD COLUMN IF NOT EXISTS model_type           TEXT        NOT NULL DEFAULT 'chat',
    ADD COLUMN IF NOT EXISTS catalog_source       TEXT        NOT NULL DEFAULT 'manual',
    ADD COLUMN IF NOT EXISTS metadata_json        JSONB       NOT NULL DEFAULT '{}'::jsonb;

-- 2. Constraints on tackle.models (idempotent via pg_constraint checks)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'models_lifecycle_status_check'
           AND conrelid = 'tackle.models'::regclass
    ) THEN
        ALTER TABLE tackle.models
            ADD CONSTRAINT models_lifecycle_status_check
            CHECK (lifecycle_status IN ('active', 'deprecated'));
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'models_deprecation_consistency_check'
           AND conrelid = 'tackle.models'::regclass
    ) THEN
        ALTER TABLE tackle.models
            ADD CONSTRAINT models_deprecation_consistency_check
            CHECK (
                (lifecycle_status = 'active' AND deprecated_at IS NULL AND deprecated_source IS NULL)
                OR
                (lifecycle_status = 'deprecated' AND deprecated_at IS NOT NULL)
            );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'models_deprecated_source_check'
           AND conrelid = 'tackle.models'::regclass
    ) THEN
        ALTER TABLE tackle.models
            ADD CONSTRAINT models_deprecated_source_check
            CHECK (
                deprecated_source IS NULL
                OR deprecated_source IN ('catalog_sync', 'probe_404', 'manual', 'migration')
            );
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'models_replacement_not_self_check'
           AND conrelid = 'tackle.models'::regclass
    ) THEN
        ALTER TABLE tackle.models
            ADD CONSTRAINT models_replacement_not_self_check
            CHECK (replacement_model_id IS NULL OR replacement_model_id <> id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'fk_models_replacement_model'
           AND conrelid = 'tackle.models'::regclass
    ) THEN
        ALTER TABLE tackle.models
            ADD CONSTRAINT fk_models_replacement_model
            FOREIGN KEY (replacement_model_id)
            REFERENCES tackle.models(id)
            ON DELETE SET NULL;
    END IF;
END $$;

-- 3. Partial indexes (transactional-replay safe — no CONCURRENTLY)
CREATE INDEX IF NOT EXISTS idx_models_active_provider_identifier
    ON tackle.models (provider_id, model_identifier)
    WHERE lifecycle_status = 'active';

CREATE INDEX IF NOT EXISTS idx_models_deprecated_at
    ON tackle.models (deprecated_at DESC)
    WHERE deprecated_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_models_model_type
    ON tackle.models (model_type)
    WHERE lifecycle_status = 'active';

-- 4. Upgrade tackle.config_bundle_verified_gate()
CREATE OR REPLACE FUNCTION tackle.config_bundle_verified_gate()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    -- INTERACTIVE bundles never spawn a harness with the model id —
    -- the model is the human/CLI model driving Freebuff. The verified/active
    -- gate (which exists to stop opencode spawning dead or deprecated model
    -- ids) does not apply to this channel.
    IF NEW.invocation_mode = 'INTERACTIVE' THEN
        RETURN NEW;
    END IF;

    IF NOT EXISTS (
        SELECT 1
          FROM tackle.models m
         WHERE m.id = NEW.model_id
           AND m.verified IS TRUE
           AND m.lifecycle_status = 'active'
           AND m.deprecated_at IS NULL
    ) THEN
        NEW.is_active := 0;
    END IF;

    RETURN NEW;
END;
$function$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
         WHERE tgname = 'trg_config_bundle_verified_gate'
           AND tgrelid = 'tackle.config_bundle'::regclass
    ) THEN
        CREATE TRIGGER trg_config_bundle_verified_gate
            BEFORE INSERT OR UPDATE ON tackle.config_bundle
            FOR EACH ROW
            EXECUTE FUNCTION tackle.config_bundle_verified_gate();
    END IF;
END $$;

-- 5. Cascade bundle deactivation when a model transitions active -> deprecated
CREATE OR REPLACE FUNCTION tackle.models_deprecation_cascade_bundles()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
DECLARE
    v_count integer := 0;
BEGIN
    -- Only fire on active -> deprecated. Never auto-rearm on deprecated -> active.
    IF OLD.lifecycle_status = 'active' AND NEW.lifecycle_status = 'deprecated' THEN
        UPDATE tackle.config_bundle
           SET is_active  = 0,
               updated_at = NOW(),
               metadata   = (
                   COALESCE(NULLIF(metadata, '')::jsonb, '{}'::jsonb)
                   || jsonb_build_object(
                       'retired', true,
                       'retired_at', to_char(
                           COALESCE(NEW.deprecated_at, NOW()) AT TIME ZONE 'utc',
                           'YYYY-MM-DD"T"HH24:MI:SS"Z"'
                       ),
                       'retired_reason', COALESCE(NEW.deprecated_reason, 'model deprecated'),
                       'retired_source', COALESCE(NEW.deprecated_source, 'manual')
                   )
               )::text
         WHERE model_id = NEW.id
           AND is_active = 1
           AND invocation_mode <> 'INTERACTIVE';

        GET DIAGNOSTICS v_count = ROW_COUNT;

        IF v_count > 0 THEN
            PERFORM tackle.fn_registry_audit_log(
                'tackle.config_bundle',
                'DEPRECATE_CASCADE',
                v_count,
                'model_id=' || NEW.id
            );
        END IF;
    END IF;

    RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS trg_models_deprecation_cascade ON tackle.models;
CREATE TRIGGER trg_models_deprecation_cascade
    AFTER UPDATE OF lifecycle_status, deprecated_at ON tackle.models
    FOR EACH ROW
    EXECUTE FUNCTION tackle.models_deprecation_cascade_bundles();

-- 6. Prevent deleting tackle.models rows referenced by config_bundle or agent_scheduler
CREATE OR REPLACE FUNCTION tackle.models_prevent_referenced_delete()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
DECLARE
    v_bundle_refs integer := 0;
    v_sched_refs  integer := 0;
BEGIN
    SELECT COUNT(*) INTO v_bundle_refs
      FROM tackle.config_bundle
     WHERE model_id = OLD.id;

    SELECT COUNT(*) INTO v_sched_refs
      FROM tackle.agent_scheduler
     WHERE model_id = OLD.id;

    IF v_bundle_refs > 0 OR v_sched_refs > 0 THEN
        RAISE EXCEPTION
            USING ERRCODE = 'foreign_key_violation',
                  MESSAGE = format(
                      'Cannot delete tackle.models row %L: referenced by %s config_bundle row(s) and %s agent_scheduler row(s)',
                      OLD.id, v_bundle_refs, v_sched_refs
                  ),
                  DETAIL = format(
                      'model_id=%s config_bundle=%s agent_scheduler=%s',
                      OLD.id, v_bundle_refs, v_sched_refs
                  ),
                  HINT = 'Set lifecycle_status = ''deprecated'' instead of deleting referenced models.';
    END IF;

    RETURN OLD;
END;
$function$;

DROP TRIGGER IF EXISTS trg_models_prevent_referenced_delete ON tackle.models;
CREATE TRIGGER trg_models_prevent_referenced_delete
    BEFORE DELETE ON tackle.models
    FOR EACH ROW
    EXECUTE FUNCTION tackle.models_prevent_referenced_delete();

-- 7. Mark already-V212-retired mod-1783906424536 as deprecated (idempotent)
UPDATE tackle.models
   SET lifecycle_status  = 'deprecated',
       deprecated_at     = COALESCE(deprecated_at, NOW()),
       deprecated_reason = 'V212 upstream 404 retirement',
       deprecated_source = 'migration',
       updated_at        = NOW()
 WHERE id = 'mod-1783906424536'
   AND lifecycle_status = 'active';

-- 8. Self-register in resolution.migration_ledger
DO $$
BEGIN
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger
            (schema_name, migration_label, description, applied_by)
        VALUES
            ('sql', 'V245__tackle_models_deprecation',
             'Add soft-deprecation lifecycle, catalog metadata, bundle cascade, and referenced-delete guard to tackle.models.',
             current_user)
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;

COMMIT;
