-- close_out_8261650.sql
-- Purpose: unblock plan 8261650 by appending a corrected blueprint status
--          ('completed') that ignores the probe BLOCK receipt issued at
--          2026-11-17 18:52:43, then cancel the stale DRAFT work request
--          6217db7f-577d-4a6d-9708-61167279aa2e (draft row 27).
--
-- Scope: DML only. No migration is run. No receipt is written or deleted.
--        The existing real BLOCK receipt is preserved as history.
--
-- Run: PGPASSWORD=pgpass psql -h localhost -U pguser -d nexus \
--        -v ON_ERROR_STOP=1 -f docs/lilac/plan-8261650-closeout/close_out_8261650.sql
-- Expect: "UPDATE 1" (close blocked row), "INSERT 0 1" (completed row),
--         "UPDATE 1" (cancel draft 27), then COMMIT.

\set ON_ERROR_STOP on

BEGIN;

-- Single cut-over instant for every temporal column.
CREATE TEMP TABLE _cut (v timestamptz NOT NULL) ON COMMIT DROP;
INSERT INTO _cut VALUES (now());

-- 0) Pre-state guards. Refuse to run on any other state.
DO $guard$
DECLARE
  r          record;
  v_active   int;
BEGIN
  SELECT * INTO r
    FROM nebula.blueprints_history
   WHERE plan_number = '8261650' AND valid_until = 'infinity'
     FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION '8261650 has no active blueprint row';
  END IF;
  IF r.id <> 'f06450d8-e5d0-41e2-94ee-9962a855b5c1'
     OR r.blueprint_status <> 'blocked' THEN
    RAISE EXCEPTION 'unexpected active row: id=% status=%', r.id, r.blueprint_status;
  END IF;
  IF r.payload ? 'reconciliation' THEN
    RAISE EXCEPTION 'active 8261650 row already carries payload.reconciliation';
  END IF;

  SELECT count(*) INTO v_active
    FROM nebula.blueprints_history
   WHERE plan_number = '8261650' AND valid_until = 'infinity';
  IF v_active <> 1 THEN
    RAISE EXCEPTION 'expected exactly 1 active 8261650 row, found %', v_active;
  END IF;

  -- The state that must preserve the real history: REVIEW_PASS exists.
  IF NOT EXISTS (
       SELECT 1 FROM nebula.receipts_unified
        WHERE id = '6132a1f2-b638-4cfc-a1a4-b3b9d4118629'
          AND plan_id = '8261650' AND type = 'REVIEW_PASS') THEN
    RAISE EXCEPTION 'operator-approved REVIEW_PASS receipt 6132a1f2 is missing';
  END IF;

  -- The receipt that must be ignored: probe BLOCK, self-declared non-state-change.
  IF NOT EXISTS (
       SELECT 1 FROM nebula.receipts_unified
        WHERE id = 'probe-receipt-issued-8261650-20261117T1852Z'
          AND plan_id = '8261650' AND type = 'BLOCK'
          AND created_at = '2026-11-17 18:52:43.041094+00'
          AND summary LIKE '%NOT a pipeline state change%') THEN
    RAISE EXCEPTION 'probe BLOCK receipt 2026-11-17 18:52:43 not found as expected';
  END IF;
END
$guard$;

-- 1) Close the blocked row in time.
UPDATE nebula.blueprints_history
   SET valid_until      = (SELECT v FROM _cut),
       recorded_until_dt = (SELECT v FROM _cut),
       updated_at       = (SELECT v FROM _cut)
 WHERE id = 'f06450d8-e5d0-41e2-94ee-9962a855b5c1';

-- 2) Append the corrected status with its audit record in payload.reconciliation.
INSERT INTO nebula.blueprints_history
  (plan_number, title, payload, blueprint_status,
   created_at, updated_at, valid_from, recorded_on_dt, recorded_until_dt, asset_id)
SELECT b.plan_number,
       b.title,
       b.payload || jsonb_build_object(
         'reconciliation', jsonb_build_object(
           'by', 'planner/freebuff',
           'date', '2026-12-10',
           'previous_status', 'blocked',
           'new_status', 'completed',
           'reason', 'The active blocked status came only from a probe receipt, not from pipeline work. The probe declared itself a non-state-change.',
           'ignored_receipt', jsonb_build_object(
             'id', 'probe-receipt-issued-8261650-20261117T1852Z',
             'type', 'BLOCK',
             'created_at', '2026-11-17T18:52:43.041094Z',
             'why_ignored', 'Self-declared probe: "NOT a pipeline state change". It verifies receipt.issued emission. It does not report builder or review outcome.'
           ),
           'evidence', jsonb_build_object(
             'review_pass_receipt', '6132a1f2-b638-4cfc-a1a4-b3b9d4118629',
             'review_pass_at', '2026-11-17T05:26:55.956017Z',
             'implementation_receipt', '7c6a339d-79b6-45f9-8347-2198637de4f9',
             'ac13_marker', 'AC13 accepted as satisfied: 133/133 open To Do threads carry one disposition marker; manifest SHA-256 7faef18118327d651af1c94283165a60b4f4397a7a99301a0500b01d73ecbe42',
             'real_block_receipt_preserved', 'rec-execution-worker-3e22d3b6-95c2-4dfc-aaee-f124adfa8a36-evidence-failure',
             'note', 'The real builder evidence BLOCK of 2026-11-10 16:51 is kept in receipt history. It is not erased or re-labelled.'
           ),
           'migration_rerun', false
         )
       ),
       'completed',
       b.created_at,
       (SELECT v FROM _cut),
       (SELECT v FROM _cut),
       (SELECT v FROM _cut),
       'infinity',
       b.asset_id
  FROM nebula.blueprints_history b
 WHERE b.id = 'f06450d8-e5d0-41e2-94ee-9962a855b5c1';

-- 3) Cancel draft row 27. It requested the same work through a worker UUID and
--    never reached APPROVED. The plan close-out above supersedes it.
UPDATE resolution.work_request
   SET business_status = 'CANCELLED',
       updated_at      = (SELECT v FROM _cut),
       context = context || jsonb_build_object(
         'cancellation', jsonb_build_object(
           'by', 'planner/freebuff',
           'at', (SELECT v FROM _cut),
           'reason', 'Superseded by completed plan 8261650. This DRAFT never reached APPROVED and has no unique scope.',
           'plan_id', '8261650'
         )
       )
 WHERE id = '6217db7f-577d-4a6d-9708-61167279aa2e'
   AND business_status = 'DRAFT';

-- 4) Post-state proof in the same transaction.
DO $post$
DECLARE
  v_status text;
  v_active int;
  v_ws     text;
BEGIN
  SELECT count(*) INTO v_active
    FROM nebula.blueprints_history
   WHERE plan_number = '8261650' AND valid_until = 'infinity';
  SELECT blueprint_status INTO v_status
    FROM nebula.blueprints_history
   WHERE plan_number = '8261650' AND valid_until = 'infinity';
  IF v_active <> 1 OR v_status <> 'completed' THEN
    RAISE EXCEPTION 'post-state mismatch: % active rows, status %', v_active, v_status;
  END IF;

  SELECT business_status INTO v_ws
    FROM resolution.work_request
   WHERE id = '6217db7f-577d-4a6d-9708-61167279aa2e';
  IF v_ws <> 'CANCELLED' THEN
    RAISE EXCEPTION 'draft 27 status is %, want CANCELLED', v_ws;
  END IF;
END
$post$;

COMMIT;
