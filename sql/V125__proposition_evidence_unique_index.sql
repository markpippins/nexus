-- V125: Unique index on resolution_proposition evidence links
-- ============================================================
-- T24 Phase 3 (plan 0006) — close the V120 gap with a database-level
-- uniqueness guard on the forward write path.
--
-- statement_evidence rows of type 'resolution_proposition' link an
-- evidence_item to a resolution.proposition. The forward write
-- (python/epistemologist/db.py::link_evidence_to_proposition) and the
-- backfill (bin/backfill_propositions.py) both rely on this uniqueness:
-- the same evidence_item may never link to the same proposition twice
-- while the row is live. This makes idempotent re-runs enforced by the
-- schema rather than only by the application's ON CONFLICT clause.
--
-- The forward INSERT infers its conflict target from
-- idx_statement_evidence_active (evidence_item_id, statement_type,
-- statement_id, role). This partial index is the stricter T24 guarantee:
-- at most ONE role may link a given evidence_item to a given proposition,
-- scoped to the resolution_proposition type and live (non-expired) rows.
--
-- Idempotent: CREATE ... IF NOT EXISTS, so it is safe to re-run (no-op
-- when the index already exists from the sibling V125 migration). The
-- preflight names the offending count instead of surfacing only the
-- index-build error when historical duplicates already exist.

BEGIN;

DO $$
DECLARE
  duplicate_groups bigint;
BEGIN
  SELECT count(*) INTO duplicate_groups
  FROM (
    SELECT 1
    FROM semantics.statement_evidence
    WHERE statement_type = 'resolution_proposition'
      AND expired_at IS NULL
    GROUP BY evidence_item_id, statement_id
    HAVING count(*) > 1
  ) duplicates;

  IF duplicate_groups > 0 THEN
    RAISE EXCEPTION
      'cannot create idx_statement_evidence_proposition_unique: % duplicate '
      'evidence_item_id/statement_id group(s) exist among live resolution_proposition rows',
      duplicate_groups;
  END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS idx_statement_evidence_proposition_unique
  ON semantics.statement_evidence (evidence_item_id, statement_id)
  WHERE statement_type = 'resolution_proposition' AND expired_at IS NULL;

COMMIT;
