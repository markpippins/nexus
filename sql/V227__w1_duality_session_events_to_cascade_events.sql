-- ═══════════════════════════════════════════════════════════════════════
--  V227 — W1: duality_session_events producer → cascade.events
--
--  Plan 8261677 (supersedes stalled 1288) / docs/db/pre-audit-db-cleanup.md
--  W1.0a. Architect ruling recorded in agent record
--  41aa1cc8-3b86-4abc-80f5-f958e6ba7ee4 (harness job
--  b124c7aa-aade-4ba9-b9e6-bf26415aeaa3): CONVERT the producer.
--
--  Mapping: one cascade.events event_type per source
--  duality.session_events.event_type, `'duality.session.' || NEW.event_type`:
--    turn.accepted  -> duality.session.turn.accepted
--    turn.started   -> duality.session.turn.started
--    thinking       -> duality.session.thinking
--    comment.created -> duality.session.comment.created
--    turn.completed -> duality.session.turn.completed
--    turn.failed    -> duality.session.turn.failed
--    turn.timed_out -> duality.session.turn.timed_out
--    turn.cancelled -> duality.session.turn.cancelled
--    watch.status   -> duality.session.watch.status
--
--  duality.session_events remains the durable append-only source log. The
--  trigger now enqueues the live-push wakeup onto cascade.events instead of
--  pg_notify; payload extends NEW.payload with thread_id/seq/event_key so
--  consumers can fetch the source row by (thread_id, seq) and dedup on
--  event_key. causation_id is NULL because cascade.events.causation_id is a
--  uuid while event_key is text; the dedup key travels in payload.event_key.
--  actor_type/actor_id use the table defaults ('system'/'') because no actor
--  column exists on the source row.
--
--  Idempotent: CREATE OR REPLACE only. No row is mutated or deleted.
-- ═══════════════════════════════════════════════════════════════════════

BEGIN;

CREATE OR REPLACE FUNCTION duality.session_events_notify()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  INSERT INTO cascade.events (
    event_id, event_type, source, event_timestamp, payload,
    aggregate_type, aggregate_id, actor_type, actor_id,
    causation_id, caused_by_event_type
  ) VALUES (
    gen_random_uuid(),
    'duality.session.' || NEW.event_type,
    'duality.session_events_notify',
    NEW.created_at,
    COALESCE(NEW.payload, '{}'::jsonb) || jsonb_build_object(
      'thread_id', NEW.thread_id::text,
      'seq',       NEW.seq,
      'event_key', NEW.event_key
    ),
    'duality.session.thread',
    NEW.thread_id::text,
    'system',
    '',
    NULL,
    NULL
  );
  RETURN NEW;
END;
$$;

COMMENT ON FUNCTION duality.session_events_notify() IS
    'AFTER INSERT: enqueues a duality.session.<event_type> wakeup onto
     cascade.events for live SSE/turn dispatch. W1, plan 8261677 (V227).';

-- Postcondition: producer enqueues cascade.events and no non-catalog function
-- still calls pg_notify (W1.5 zero-pg_notify gate).
DO $$
DECLARE
  v_body TEXT;
  v_remaining INTEGER;
BEGIN
  SELECT p.prosrc INTO v_body
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
   WHERE n.nspname = 'duality'
     AND p.proname = 'session_events_notify';

  IF v_body IS NULL THEN
    RAISE EXCEPTION 'V227: duality.session_events_notify is missing';
  END IF;
  IF v_body ILIKE '%pg_notify%' THEN
    RAISE EXCEPTION 'V227: duality.session_events_notify still calls pg_notify';
  END IF;
  IF v_body NOT ILIKE '%cascade.events%' THEN
    RAISE EXCEPTION 'V227: duality.session_events_notify does not enqueue cascade.events';
  END IF;

  SELECT count(*) INTO v_remaining
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
   WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
     AND p.prosrc ILIKE '%pg_notify%';

  IF v_remaining <> 0 THEN
    RAISE EXCEPTION 'V227: % non-catalog function(s) still call pg_notify', v_remaining;
  END IF;

  RAISE NOTICE 'V227 complete — duality_session_events producer enqueues cascade.events; zero pg_notify producers remain';
END $$;

-- Ledger the apply (idempotent).
DO $$
BEGIN
  IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
    INSERT INTO resolution.migration_ledger
      (schema_name, migration_label, description, applied_by)
    VALUES
      ('sql', 'V227__w1_duality_session_events_to_cascade_events',
       'W1 (plan 8261677): convert duality.session_events_notify per architect ruling 41aa1cc8 to cascade.events event_type duality.session.<event_type>',
       current_user)
    ON CONFLICT (schema_name, migration_label) DO NOTHING;
  END IF;
END $$;

COMMIT;

-- Rollback sketch (not applied): restore the V113 pg_notify function body:
--   PERFORM pg_notify('duality_session_events',
--     json_build_object('thread_id', NEW.thread_id::text, 'seq', NEW.seq)::text);
