-- ═══════════════════════════════════════════════════════════════════════
--  Migration 035 — W1: wind bridge enqueues to cascade.events
--
--  Plan 8261677 / docs/db/pre-audit-db-cleanup.md W1.0–W1.5 (2026-12-15).
--
--  `wind.trg_bridge_conduit_events` keeps its exact WR_* → wr.<verb>
--  mapping and still writes the wind.events row. The final
--  pg_notify('wind_event_bridge', …) is replaced with one canonical INSERT
--  into cascade.events carrying the same {event_id, event_type, subject,
--  source, payload} object. wind-srv / moleculer-wind poll cascade.events
--  and publish the unchanged NATS subject (D1: NATS remains downstream
--  fan-out).
--
--  Depends on: 034-wr-event-vocabulary.sql (function body being replaced).
--  Apply by the DBA lane with explicit owner confirmation (R9).
-- ═══════════════════════════════════════════════════════════════════════

BEGIN;

CREATE OR REPLACE FUNCTION wind.trg_bridge_conduit_events() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
  v_wr_id TEXT;
  v_wr_title TEXT;
  v_wind_event_type TEXT;
  v_event_id TEXT;
  v_subject TEXT;
  v_payload JSONB;
  v_bridge_payload JSONB;
  v_runtime_event_type TEXT;
BEGIN
  v_runtime_event_type := NEW.payload->>'runtime_event_type';

  IF v_runtime_event_type IS NOT NULL THEN
    -- Transcoded row: preserve the proven WR_* → wr.<verb> mapping.
    IF v_runtime_event_type NOT IN (
      'WR_SUBMITTED','WR_VALIDATED','WR_QUEUED','WR_CLAIMED','WR_ACKED',
      'WR_SETTLED','WR_REJECTED','WR_FAILED','WR_NOOP','WR_DEFERRED'
    ) THEN
      RETURN NEW;
    END IF;
    v_wind_event_type := 'wr.' || lower(replace(v_runtime_event_type, 'WR_', ''));
  ELSIF NEW.event_type IN (
    'WR_SUBMITTED','WR_VALIDATED','WR_QUEUED','WR_CLAIMED','WR_ACKED',
    'WR_SETTLED','WR_REJECTED','WR_FAILED','WR_NOOP','WR_DEFERRED'
  ) THEN
    -- Pre-cutover rows still present in the ledger.
    v_wind_event_type := 'wr.' || lower(replace(NEW.event_type, 'WR_', ''));
  ELSE
    v_wind_event_type := CASE NEW.event_type
      WHEN 'WORKREQUEST.CREATED' THEN 'wr.submitted'
      WHEN 'STATE.TRANSITION_PROPOSED' THEN 'wr.deferred'
      WHEN 'STATE.TRANSITION_APPROVED' THEN 'wr.validated'
      WHEN 'STATE.TRANSITION_COMMITTED' THEN
        CASE NEW.payload->>'new_state'
          WHEN 'PLANNING' THEN 'wr.validated'
          WHEN 'PENDING' THEN 'wr.queued'
          WHEN 'IMPLEMENTING' THEN 'wr.claimed'
          WHEN 'REVIEW' THEN 'wr.acked'
          WHEN 'COMPLETED' THEN 'wr.settled'
          WHEN 'FAILED' THEN 'wr.failed'
          WHEN 'CANCELLED' THEN 'wr.rejected'
          ELSE 'wr.acked'
        END
      WHEN 'EXECUTION.STARTED' THEN 'wr.claimed'
      WHEN 'EXECUTION.COMPLETED' THEN 'wr.settled'
      WHEN 'EXECUTION.FAILED' THEN 'wr.failed'
      ELSE NULL
    END;
    IF v_wind_event_type IS NULL THEN
      RETURN NEW;
    END IF;
  END IF;

  SELECT wr.wr_id, wr.title INTO v_wr_id, v_wr_title
  FROM vision.work_requests wr
  WHERE wr.work_request_uuid = NEW.work_request_id::text;

  v_subject := 'nexus.wind.v1.events.' || v_wind_event_type;

  v_payload := jsonb_build_object(
    'wr_id', COALESCE(v_wr_id, NEW.work_request_id::text),
    'title', v_wr_title,
    'event_type', NEW.event_type,
    'event_id', NEW.event_id,
    'actor_type', NEW.actor_type,
    'actor_id', NEW.actor_id
  ) || COALESCE(NEW.payload, '{}'::jsonb);

  INSERT INTO wind.events (event_type, subject, payload, source, metadata)
  VALUES (
    v_wind_event_type,
    v_subject,
    v_payload,
    'conduit-runtime',
    jsonb_build_object(
      'conduit_event_type', NEW.event_type,
      'conduit_event_id', NEW.event_id,
      'conduit_work_request_id', NEW.work_request_id
    )
  )
  RETURNING id::text INTO v_event_id;

  v_bridge_payload := jsonb_build_object(
    'event_id', v_event_id,
    'event_type', v_wind_event_type,
    'subject', v_subject,
    'source', 'conduit-runtime',
    'payload', v_payload
  );

  INSERT INTO cascade.events (
    event_id, event_type, source, event_timestamp, payload,
    aggregate_type, aggregate_id, actor_type, actor_id,
    causation_id, caused_by_event_type
  ) VALUES (
    gen_random_uuid(),
    v_wind_event_type,
    'wind',
    NEW.occurred_at,
    v_bridge_payload,
    'work_request',
    NEW.work_request_id::text,
    NEW.actor_type,
    NEW.actor_id,
    NEW.causation_id,
    NEW.event_type
  );

  RETURN NEW;
END;
$$;

COMMENT ON FUNCTION wind.trg_bridge_conduit_events() IS
    'Bridges conduit.work_request_events to wind.events and cascade.events
     (WR_* → wr.<verb> preserved). W1, plan 8261677.';

DO $$
DECLARE
  v_src text;
BEGIN
  SELECT prosrc INTO v_src
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname = 'wind' AND p.proname = 'trg_bridge_conduit_events'
  LIMIT 1;

  IF v_src IS NULL THEN
    RAISE EXCEPTION 'Migration 035: wind.trg_bridge_conduit_events is missing';
  END IF;
  IF v_src ILIKE '%pg_notify%' THEN
    RAISE EXCEPTION 'Migration 035: wind bridge still contains pg_notify';
  END IF;

  RAISE NOTICE 'Migration 035 complete — wind bridge enqueues to cascade.events';
END $$;

INSERT INTO conduit.schema_version (version, description, applied_at)
VALUES (35, 'W1: wind bridge enqueues to cascade.events (plan 8261677)', now())
ON CONFLICT (version) DO NOTHING;

COMMIT;
