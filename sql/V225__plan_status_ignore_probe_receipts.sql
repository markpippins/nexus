-- =============================================================================
--  V225 — Probe receipts do not describe plan lifecycle
--
--  Plan 8261676 follow-up (the 8261650 incident). V223 derives plan status from
--  the newest `resolution.receipt` per plan. That is correct for pipeline
--  receipts, and wrong for probe receipts: a probe exists to check that the
--  receipt path can emit at all. It is a test of the emitter, not a lifecycle
--  fact about the plan.
--
--  The incident, exactly:
--
--    plan 8261650 plan receipts, newest first:
--      2026-11-17 18:52:43  block          probe-receipt-issued-8261650-20261117T1852Z
--      2026-11-17 05:26:55  review_pass    6132a1f2-…  (operator-approved)
--
--  The probe's own summary says "NOT a pipeline state change", and its payload
--  carries `metadata.probe = true`. V223 did not look at that flag, so the
--  probe won the lateral pick and `block` mapped to `blocked`. The plan was
--  operator-approved and completed; the cache said blocked.
--
--  Rule: a receipt that declares `payload.metadata.probe` true is not a
--  lifecycle transition. It is skipped when the live status is resolved. The
--  receipt itself stays in the stream — probes are still evidence that the
--  emitter works, and deleting them would destroy that evidence.
--
--  Detection is structural, not free text: the flag `metadata.probe`, read as
--  text and compared case-insensitively, so JSON `true` and `"true"` both count.
--  `source_receipt_id` is not used: it is a producer-chosen string.
--
--  Both views are recreated in one file so the definitions cannot drift apart.
--  `CREATE OR REPLACE` only; idempotent; no table or column change; no data is
--  written or removed.
--
--  Apply:
--    psql -d nexus -f sql/V225__plan_status_ignore_probe_receipts.sql
-- =============================================================================

BEGIN;

-- ── 0. Sanity gates ─────────────────────────────────────────────────────────
DO $$
BEGIN
    IF to_regclass('nebula.v_plan_status_live') IS NULL THEN
        RAISE EXCEPTION 'V225: nebula.v_plan_status_live missing — apply V223 first'
            USING ERRCODE = 'P0001';
    END IF;
    IF to_regclass('resolution.receipt') IS NULL THEN
        RAISE EXCEPTION 'V225: resolution.receipt missing — the receipt stream is the prerequisite'
            USING ERRCODE = 'P0001';
    END IF;
    IF NOT EXISTS (
        SELECT 1
          FROM information_schema.columns
         WHERE table_schema = 'resolution'
           AND table_name = 'receipt'
           AND column_name = 'payload'
    ) THEN
        RAISE EXCEPTION 'V225: resolution.receipt.payload missing — cannot read the probe flag'
            USING ERRCODE = 'P0001';
    END IF;
END $$;

-- ── 1. Live resolver: newest NON-PROBE receipt wins ─────────────────────────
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
       -- A probe tests the emitter. It says nothing about the plan.
       AND coalesce(lower(r.payload->'metadata'->>'probe'), '') <> 'true'
     ORDER BY r.created_at DESC, r.id DESC
     LIMIT 1
) lr ON TRUE
WHERE now() >= b.recorded_on_dt
  AND now() <  b.recorded_until_dt
  AND now() >= b.valid_from
  AND now() <  b.valid_until;

COMMENT ON VIEW nebula.v_plan_status_live IS
'V223/V224/V225 / plan 8261676: bitemporally-current blueprints joined to their latest resolution.receipt. Probe receipts (payload.metadata.probe = true) are skipped because they test the emitter, not the plan. status_version_from is when the cached status became true; V224 compares it with receipt_at to decide whether a receipt is newer than the status.';

-- ── 2. Drift surface: V224 predicate, now fed by probe-free status ──────────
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
'V224/V225 / plan 8261676: cached status differs from a NON-PROBE receipt that is newer than the status version. A probe receipt can never create drift; a cached status written after the last real receipt is a newer lifecycle fact and is not drift.';

COMMIT;
