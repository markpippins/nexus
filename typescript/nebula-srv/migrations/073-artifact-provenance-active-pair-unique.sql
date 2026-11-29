-- 073-artifact-provenance-active-pair-unique.sql
--
-- One row per (subject, source, relationship) is no longer the right rule:
-- DELETE expires a provenance link instead of removing it, so a re-create must
-- open a NEW interval with a fresh valid_from while the closed row keeps the
-- [valid_from, valid_until) it recorded. The plain pair UNIQUE
-- (uq_artifact_provenance_pair) would make that insert collide with the closed
-- row forever, and the POST could only "revive" it by overwriting the expiry —
-- destroying the history the row exists to hold.
--
-- Scope the uniqueness to the ACTIVE row instead: valid_until at the sentinel
-- (what the artifact_provenance VIEW treats as open). A pair can then hold one
-- open interval plus any number of closed ones.
--
-- The POST handlers adapt with `INSERT ... ON CONFLICT DO NOTHING` and refresh
-- the active row when the insert collides; because the conflict target is now
-- partial, they no longer name the constraint.

BEGIN;

ALTER TABLE nebula.artifact_provenance_history
  DROP CONSTRAINT IF EXISTS uq_artifact_provenance_pair;

CREATE UNIQUE INDEX IF NOT EXISTS uq_artifact_provenance_pair_active
  ON nebula.artifact_provenance_history
     (subject_type, subject_id, source_type, source_id, relationship)
  WHERE valid_until = '9999-12-31 00:00:00+00'::timestamptz;

COMMIT;
