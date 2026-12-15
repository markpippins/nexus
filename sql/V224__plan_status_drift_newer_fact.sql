-- =============================================================================
--  V224 — Drift is a receipt NEWER than the recorded status version
--
--  Plan 8261676 follow-up (PR #1150 line). V223 derives plan status from the
--  latest `resolution.receipt` and treats any disagreement with the cached
--  `blueprint_status` as drift. That is right when the cache is stale, and
--  wrong when the cache was changed deliberately AFTER the last receipt.
--
--  The first live reconciliation made the distinction concrete: 11 rows
--  reconciled, and 7 of them were terminal states that had been reached by a
--  recorded decision the receipt stream never learned about —
--
--    * 8261646 / 8261660 / 8261662 / 8261664 — `closure: already-delivered`
--      with merged PRs (#366, #624/#632/#645, #826, #824) and no REVIEW_PASS
--      receipt;
--    * 8261639 / 8261652 — umbrellas archived at decomposition into children
--      (records 3301fe48, 51760ccf);
--    * 8261655 — W-C duplicate retired in favour of delivered 8261665
--      (records 430f8fb1, b0afcb94).
--
--  In every case the terminal status was written LATER than the last receipt.
--  A bitemporal status version is itself a recorded lifecycle fact, so the
--  reconciler must not overwrite a newer fact with an older one. The drift
--  predicate becomes:
--
--      receipt_status IS NOT NULL
--      AND receipt_status <> cached_status
--      AND receipt_at > status_version_from
--
--  `status_version_from` is the open version's `valid_from` — the moment the
--  status it carries became true. `fn_blueprint_set_status` (V223) sets it on
--  every write, so a restored terminal state stops drifting immediately while
--  a genuinely stale cache (receipt newer than the cache) still reconciles.
--  Strict `>` means a receipt and a status version written at the same instant
--  are treated as agreement, not drift.
--
--  CREATE OR REPLACE only: both views, new trailing column on each. The
--  existing columns and their order are unchanged. Idempotent.
--
--  Apply:
--    psql -d nexus -f sql/V224__plan_status_drift_newer_fact.sql
-- =============================================================================

BEGIN;

DO $$
BEGIN
    IF to_regclass('nebula.v_plan_status_live') IS NULL THEN
        RAISE EXCEPTION 'V224: nebula.v_plan_status_live missing — apply V223 first'
            USING ERRCODE = 'P0001';
    END IF;
END $$;

-- ── 1. Expose when the current status version became true ────────────────────
CREATE OR REPLACE VIEW nebula.v_plan_status_live AS
SELECT
    b.plan_number,
    b.id                                   AS blueprint_id,
    b.blueprint_status                     AS cached_status,
    lr.kind                                AS receipt_kind,
    nebula.fn_receipt_kind_to_blueprint_status(lr.kind) AS receipt_status,
    lr.created_at                          AS receipt_at,
    b.valid_from                           AS status_version_from
FROM nebula.blueprints_history b
LEFT JOIN LATERAL (
    SELECT r.kind, r.created_at
      FROM resolution.receipt r
     WHERE r.refs->>'plan_id' IN (b.plan_number, b.id::text)
       AND lower(r.kind) <> 'planning'
     ORDER BY r.created_at DESC, r.id DESC
     LIMIT 1
) lr ON TRUE
WHERE now() >= b.recorded_on_dt
  AND now() <  b.recorded_until_dt
  AND now() >= b.valid_from
  AND now() <  b.valid_until;

COMMENT ON VIEW nebula.v_plan_status_live IS
'V223/V224 / plan 8261676: bitemporally-current blueprints joined to their latest resolution.receipt. status_version_from is when the cached status became true; V224 compares it with receipt_at to decide whether a receipt is actually newer than the status.';

-- ── 2. Drift only when the receipt postdates the recorded status ─────────────
CREATE OR REPLACE VIEW nebula.v_plan_status_drift AS
SELECT plan_number,
       blueprint_id,
       cached_status,
       receipt_kind,
       receipt_status,
       receipt_at,
       status_version_from
  FROM nebula.v_plan_status_live
 WHERE receipt_status IS NOT NULL
   AND receipt_status <> cached_status
   AND receipt_at > status_version_from;

COMMENT ON VIEW nebula.v_plan_status_drift IS
'V224 / plan 8261676: cached status differs from a receipt that is NEWER than the status version. A status version written after the last receipt (e.g. an evidenced terminal restoration through fn_blueprint_set_status) is a newer lifecycle fact and is not drift.';

COMMIT;
