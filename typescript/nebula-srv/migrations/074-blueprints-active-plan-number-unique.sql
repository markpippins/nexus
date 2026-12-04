-- 074-blueprints-active-plan-number-unique.sql
--
-- Same SCD4 revive class that 073 removed for artifact provenance, now closed
-- for blueprints. `blueprints_history` carried a whole-table UNIQUE on
-- (plan_number), and `conduit-mcp hardDeletePlan()` expires a blueprint by
-- setting valid_until = now() on that key. With the whole-table constraint in
-- place, a later `createPlan()` upsert (`ON CONFLICT (plan_number) DO UPDATE`)
-- collides with the CLOSED row and rewrites its title/payload/status in place
-- instead of opening a new interval — the closed interval is lost.
--
-- Scope the uniqueness to the ACTIVE interval instead
-- (`valid_until` at the sentinel the compat views treat as open). A
-- plan_number can then hold one open row plus any number of closed ones, and
-- `createPlan()` opens a new interval after an expiry while the closed row
-- keeps the `[valid_from, valid_until)` it recorded.
--
-- Two OPEN sentinels are in live use, so the predicate covers both: the
-- column default is 'infinity' (31 rows at writing) and the V171 port carried
-- legacy '9999-12-31 00:00:00+00' rows (24). Both mean "open"; closed rows
-- carry the timestamp hardDeletePlan() stamped. The index deliberately does
-- NOT rewrite those values — normalising data is a separate decision — it just
-- treats both as the live interval.
--
-- NULL plan_number: rows created outside the receipt path may carry NULL.
-- PostgreSQL treats NULLs as distinct in a unique index, and
-- `ON CONFLICT (plan_number)` never fires for NULL, so the index is declared
-- `plan_number IS NOT NULL` to state the intent explicitly; NULL-plan rows are
-- insert-only on the write path.
--
-- Rollout (architect decision 9d13a8de): the code that stops naming the
-- dropped constraint (`ON CONFLICT DO NOTHING` + refresh-active) must deploy
-- no later than this migration. Old code on the new index would find no
-- matching non-partial unique inference for `ON CONFLICT (plan_number)`.

BEGIN;

ALTER TABLE nebula.blueprints_history
  DROP CONSTRAINT IF EXISTS blueprints_history_plan_number_key;

CREATE UNIQUE INDEX IF NOT EXISTS uq_blueprints_plan_number_active
  ON nebula.blueprints_history (plan_number)
  WHERE plan_number IS NOT NULL
    AND valid_until IN (
      'infinity'::timestamptz,
      '9999-12-31 00:00:00+00'::timestamptz
    );

COMMIT;
