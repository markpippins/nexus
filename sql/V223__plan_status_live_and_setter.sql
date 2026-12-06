-- =============================================================================
--  V223 — Plan status live resolver + bitemporal status setter
--
--  Plan 8261676. `nebula.blueprints_history` is the canonical blueprint row
--  store (V171 / ruling 5e6d4b02); `blueprint_status` is a denormalized cache
--  written once at row creation. The lifecycle truth is the receipt stream
--  (`resolution.receipt`), so this migration makes that stream resolvable and
--  gives the cache exactly one supported writer.
--
--  Placement note: plan 8261676 named `sql/migrations/V223__…`. The V-series
--  lives FLAT in `nexus/sql/`; that was established by V205 and recorded in
--  `sql/migrations/README.md` (no runner globs `sql/migrations/`). This file
--  therefore lands at `sql/V223__plan_status_live_and_setter.sql`, the same
--  disclosed deviation as V205.
--
--  What this migration does
--  ------------------------
--  1. Extends the blueprint status vocabulary with `blocked` — the receipt
--     stream has a `block` kind, and the previous six values could not name it
--     without lying (mapping a block to `pending` re-creates the phantom
--     backlog this plan exists to remove).
--  2. `nebula.fn_receipt_kind_to_blueprint_status(kind)` — the single,
--     documented mapping from receipt vocabulary to blueprint vocabulary.
--     Unknown kinds map to NULL: an unrecognised receipt must never invent a
--     status.
--  3. `nebula.fn_blueprint_set_status(plan_number, status, reason)` — the only
--     supported status writer. It closes the open row (valid_until and
--     recorded_until_dt) and inserts a new bitemporal version; it never
--     updates `blueprint_status` in place. Repeated identical calls are no-ops.
--  4. `nebula.v_plan_status_live` — one row per bitemporally-current blueprint,
--     with the latest `resolution.receipt` for that plan matched on BOTH key
--     shapes (`refs->>'plan_id'` = 7-digit plan_number OR blueprint row id).
--     `PLANNING` receipts are ignored (they are not a lifecycle transition).
--  5. `nebula.v_plan_status_drift` — the drift query: cached status differs
--     from the receipt-derived status. Empty after backfill.
--
--  Why `resolution.receipt` and not `nebula.receipts_unified`: the unified
--  view also projects ticket-layer receipts (execution/vision). Ticket events
--  are not plan lifecycle facts — 8261650 has a later ticket-level
--  `review_pass` while its plan stream's latest fact is `block`. Deriving plan
--  status from the ticket layer would mark unfinished plans complete, which is
--  the exact failure mode this plan removes.
--
--  Idempotent: CREATE OR REPLACE for functions/views; the CHECK is dropped and
--  re-added (the table is small and the new value is additive).
--
--  Apply:
--    psql -d nexus -f sql/V223__plan_status_live_and_setter.sql
-- =============================================================================

BEGIN;

-- ── 0. Sanity gates ─────────────────────────────────────────────────────────
DO $$
BEGIN
    IF to_regclass('nebula.blueprints_history') IS NULL THEN
        RAISE EXCEPTION 'V223: nebula.blueprints_history missing — V171 prerequisite not applied'
            USING ERRCODE = 'P0001';
    END IF;
    IF to_regclass('resolution.receipt') IS NULL THEN
        RAISE EXCEPTION 'V223: resolution.receipt missing — the receipt stream is the prerequisite'
            USING ERRCODE = 'P0001';
    END IF;
END $$;

-- ── 1. Status vocabulary: name a block as a block ───────────────────────────
ALTER TABLE nebula.blueprints_history
    DROP CONSTRAINT IF EXISTS blueprints_history_blueprint_status_check;

ALTER TABLE nebula.blueprints_history
    ADD CONSTRAINT blueprints_history_blueprint_status_check
    CHECK (blueprint_status IN
        ('draft', 'pending', 'approved', 'work_requested',
         'completed', 'blocked', 'archived'));

-- ── 2. Receipt kind → blueprint status (one mapping, no per-caller copies) ──
CREATE OR REPLACE FUNCTION nebula.fn_receipt_kind_to_blueprint_status(p_kind text)
RETURNS text
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT CASE lower(coalesce(p_kind, ''))
        -- Plan exists, work has not started.
        WHEN 'plan_create'   THEN 'pending'
        WHEN 'requeued'      THEN 'pending'
        WHEN 'hold'          THEN 'pending'
        -- Implementation has been requested or returned for more work.
        WHEN 'implementation' THEN 'work_requested'
        WHEN 'review_reject'  THEN 'work_requested'
        -- The plan's own lifecycle reached its terminal success state.
        WHEN 'review_pass'   THEN 'completed'
        -- Blocked is a real state; naming it pending is the phantom backlog.
        WHEN 'block'         THEN 'blocked'
        WHEN 'plan_block'    THEN 'blocked'
        -- Explicit cancellation is archival, not a lifecycle completion.
        WHEN 'cancelled'     THEN 'archived'
        WHEN 'abandoned'     THEN 'archived'
        ELSE NULL
    END
$$;

COMMENT ON FUNCTION nebula.fn_receipt_kind_to_blueprint_status(text) IS
'V223: the single mapping from resolution.receipt.kind to nebula.blueprints_history.blueprint_status. Unknown kinds return NULL so an unrecognised receipt can never invent a status.';

-- ── 3. The only supported status writer: close + insert, never in place ─────
CREATE OR REPLACE FUNCTION nebula.fn_blueprint_set_status(
    p_plan_number text,
    p_status      text,
    p_reason      text DEFAULT NULL
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_row    nebula.blueprints_history%ROWTYPE;
    v_new_id uuid;
    v_allowed text[] := ARRAY[
        'draft', 'pending', 'approved', 'work_requested',
        'completed', 'blocked', 'archived'
    ];
BEGIN
    IF p_plan_number IS NULL OR btrim(p_plan_number) = '' THEN
        RAISE EXCEPTION 'fn_blueprint_set_status: plan_number is required'
            USING ERRCODE = '22023';
    END IF;
    IF p_status IS NULL OR NOT (p_status = ANY (v_allowed)) THEN
        RAISE EXCEPTION 'fn_blueprint_set_status: invalid status %, allowed: %',
            p_status, array_to_string(v_allowed, ', ')
            USING ERRCODE = '22023';
    END IF;

    -- Serialize concurrent setters for the same plan. Without this, two
    -- callers can both observe the pre-change status and both close the row.
    PERFORM pg_advisory_xact_lock(hashtext('blueprint_status:' || p_plan_number));

    SELECT * INTO v_row
      FROM nebula.blueprints_history
     WHERE plan_number = p_plan_number
       AND now() >= recorded_on_dt AND now() < recorded_until_dt
       AND now() >= valid_from AND now() < valid_until
     ORDER BY recorded_on_dt DESC
     LIMIT 1
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'fn_blueprint_set_status: no open blueprint for plan %', p_plan_number
            USING ERRCODE = 'P0002';
    END IF;

    -- Idempotent: same status means the current version already says it.
    IF v_row.blueprint_status = p_status THEN
        RETURN v_row.id;
    END IF;

    -- Close the current version. blueprint_status itself is never updated.
    UPDATE nebula.blueprints_history
       SET valid_until       = now(),
           recorded_until_dt = now()
     WHERE id = v_row.id;

    v_new_id := gen_random_uuid();

    INSERT INTO nebula.blueprints_history
        (id, plan_number, title, payload, blueprint_status,
         created_at, updated_at, valid_from, valid_until,
         recorded_on_dt, recorded_until_dt, asset_id)
    VALUES
        (v_new_id,
         v_row.plan_number,
         v_row.title,
         v_row.payload || CASE
             WHEN p_reason IS NULL THEN '{}'::jsonb
             ELSE jsonb_build_object('status_reason', p_reason)
         END,
         p_status,
         v_row.created_at,
         now(),
         now(),
         'infinity'::timestamptz,
         now(),
         'infinity'::timestamptz,
         v_row.asset_id);

    RETURN v_new_id;
END
$$;

COMMENT ON FUNCTION nebula.fn_blueprint_set_status(text, text, text) IS
'V223 / plan 8261676: the only supported writer of blueprint_status. Closes the open bitemporal row and inserts a new version (new id), preserving the superseded row. Idempotent on repeat calls. Never updates blueprint_status in place.';

-- ── 4. The live resolver: both receipt key shapes, newest fact wins ─────────
CREATE OR REPLACE VIEW nebula.v_plan_status_live AS
SELECT
    b.plan_number,
    b.id                                   AS blueprint_id,
    b.blueprint_status                     AS cached_status,
    lr.kind                                AS receipt_kind,
    nebula.fn_receipt_kind_to_blueprint_status(lr.kind) AS receipt_status,
    lr.created_at                          AS receipt_at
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
'V223 / plan 8261676: bitemporally-current blueprints joined to their latest resolution.receipt. Matches both receipt key shapes (plan_number and blueprint row id). receipt_status is the mapped blueprint vocabulary; NULL means the newest receipt kind has no defined mapping.';

-- ── 5. The drift query, as a surface rather than a suspicion ────────────────
CREATE OR REPLACE VIEW nebula.v_plan_status_drift AS
SELECT plan_number,
       blueprint_id,
       cached_status,
       receipt_kind,
       receipt_status,
       receipt_at
  FROM nebula.v_plan_status_live
 WHERE receipt_status IS NOT NULL
   AND receipt_status <> cached_status;

COMMENT ON VIEW nebula.v_plan_status_drift IS
'V223 / plan 8261676: cached blueprint_status differs from the receipt-derived status. Empty after bin/reconcile-blueprint-status.py --apply.';

COMMIT;
