-- ═══════════════════════════════════════════════════════════════════════
--  V226 — W1: pg_notify producers → cascade.events (sql family)
--
--  Renumbered from V223 to avoid the collision with main's
--  sql/V223__plan_status_live_and_setter.sql (main also has V224/V225).
--
--  Plan 8261677 / docs/db/pre-audit-db-cleanup.md W1.0–W1.5.
--
--  Replaces every pg_notify(...) producer owned by the sql migration family
--  with one canonical INSERT into cascade.events:
--
--    (event_id, event_type, source, event_timestamp, payload,
--     aggregate_type, aggregate_id, actor_type, actor_id,
--     causation_id, caused_by_event_type)
--
--  Channels converted here:
--    kernel_transition_committed  → kernel.transition.committed
--    kernel_transition (squat)    → assembly.comment.created
--    open_question_answered       → question.answered (via record_answer)
--    open_question_resolved       → question.resolved
--    peb_governance_event_created → peb.governance.created
--    vision_lifecycle_event_created → vision.lifecycle.created
--    segment_expired producer A   → segment.expired
--    segment_expired producer B   → segment.expired
--
--  duality_session_events is intentionally NOT converted here. Its
--  event_type mapping has no architect ruling yet, and plan 8261677
--  forbids converting it (or dropping the producer) until one exists.
--  sql/V113 keeps that producer on pg_notify.
--
--  The remaining producers live in their owning services:
--    typescript/nebula-srv/migrations/076-...  (nebula.record_answer)
--    typescript/conduit-mcp/migrations/035-... (wind.trg_bridge_conduit_events)
--
--  Idempotent: CREATE OR REPLACE only. No row is mutated or deleted.
--  Apply by the DBA lane with explicit owner confirmation (R9), then ledger
--  in resolution.migration_ledger.
-- ═══════════════════════════════════════════════════════════════════════

BEGIN;

-- ── kernel_transition_committed ───────────────────────────────────────
CREATE OR REPLACE FUNCTION kernel.trg_notify_transition()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    INSERT INTO cascade.events (
        event_id, event_type, source, event_timestamp, payload,
        aggregate_type, aggregate_id, actor_type, actor_id,
        causation_id, caused_by_event_type
    ) VALUES (
        NEW.event_id,
        'kernel.transition.committed',
        'kernel',
        NEW.timestamp,
        jsonb_build_object(
            'event_id',       NEW.event_id::text,
            'event_type',     NEW.event_type::text,
            'aggregate_type', NEW.aggregate_type,
            'aggregate_id',   NEW.aggregate_id,
            'actor',          NEW.actor,
            'timestamp',      NEW.timestamp::text,
            'causation_id',   NEW.causation_id::text,
            'correlation_id', NEW.correlation_id::text,
            'payload',        NEW.payload
        ),
        NEW.aggregate_type,
        NEW.aggregate_id,
        'agent',
        NEW.actor,
        NEW.causation_id,
        NULL
    );

    RETURN NEW;
END;
$$;

COMMENT ON FUNCTION kernel.trg_notify_transition() IS
    'AFTER INSERT: enqueues kernel.transition_event onto cascade.events
     (event_type kernel.transition.committed). W1, plan 8261677.';

-- ── kernel_transition squat → assembly.comment.created ────────────────
CREATE OR REPLACE FUNCTION duality.notify_comment_created()
RETURNS trigger AS $$
DECLARE
  thread_forum_slug TEXT;
BEGIN
  SELECT f.slug INTO thread_forum_slug
    FROM assembly.posts p
    JOIN assembly.forums f ON f.id = p.forum_uuid
   WHERE p.id = NEW.post_id;

  INSERT INTO cascade.events (
    event_id, event_type, source, event_timestamp, payload,
    aggregate_type, aggregate_id, actor_type, actor_id,
    causation_id, caused_by_event_type
  ) VALUES (
    NEW.id,
    'assembly.comment.created',
    'duality',
    COALESCE(NEW.created, NOW()),
    jsonb_build_object(
      'event_type',   'assembly.comment.created',
      'aggregate_id', NEW.id,
      'thread_id',    NEW.post_id,
      'comment_id',   NEW.id,
      'forum_slug',   thread_forum_slug,
      'role',         NEW.role,
      'posted_by_id', NEW.posted_by_id,
      'parent_id',    NEW.parent_id,
      'created_at',   NEW.created
    ),
    'assembly_thread',
    NEW.post_id::text,
    'agent',
    COALESCE(NEW.role, ''),
    NULL,
    NULL
  );
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- ── open_question_resolved (nebula.record_answer owns question.answered) ──
CREATE OR REPLACE FUNCTION nebula.notify_open_question_event()
RETURNS TRIGGER AS $$
BEGIN
  IF (TG_OP = 'UPDATE') THEN
    -- Skip when fired by the answer-insert path (answered_by changed but
    -- status did not). question.answered is owned by nebula.record_answer;
    -- emitting it here too would double-publish on every answer.
    IF (NEW.status = OLD.status AND NEW.answered_by IS DISTINCT FROM OLD.answered_by) THEN
      RETURN NEW;
    END IF;

    IF (NEW.status = 'RESOLVED' AND OLD.status IS DISTINCT FROM 'RESOLVED') THEN
      INSERT INTO cascade.events (
        event_id, event_type, source, event_timestamp, payload,
        aggregate_type, aggregate_id, actor_type, actor_id,
        causation_id, caused_by_event_type
      ) VALUES (
        gen_random_uuid(), 'question.resolved', 'nebula', NOW(),
        jsonb_build_object(
          'event_type', 'question.resolved',
          'question_id', NEW.id,
          'title', NEW.title,
          'category', NEW.category,
          'requirement_id', NEW.requirement_id,
          'candidate_id', NEW.candidate_id,
          'timestamp', NOW()
        ),
        'open_question', NEW.id::text, 'agent',
        COALESCE(NEW.answered_by, ''), NULL, NULL
      );
    END IF;
  END IF;

  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- ── peb_governance_event_created ──────────────────────────────────────
CREATE OR REPLACE FUNCTION peb.notify_governance_event()
RETURNS TRIGGER AS $TRIG$
BEGIN
    INSERT INTO cascade.events (
        event_id, event_type, source, event_timestamp, payload,
        aggregate_type, aggregate_id, actor_type, actor_id,
        causation_id, caused_by_event_type
    ) VALUES (
        gen_random_uuid(),
        'peb.governance.created',
        'peb',
        NEW.created_at,
        jsonb_build_object(
            'event_id',        NEW.id::text,
            'event_type',      NEW.event_type,
            'work_request_id', NEW.work_request_id,
            'plan_id',         NEW.plan_id,
            'agent_role',      NEW.agent_role,
            'timestamp',       NEW.created_at,
            'aggregate_type',  'governance',
            'aggregate_id',    NEW.receipt_id
        ) || NEW.payload,
        'governance',
        NEW.receipt_id,
        'agent',
        NEW.agent_role,
        NULL,
        NULL
    );

    RETURN NEW;
END;
$TRIG$ LANGUAGE plpgsql;

-- ── vision_lifecycle_event_created ────────────────────────────────────
CREATE OR REPLACE FUNCTION vision.lifecycle_events_insert_trigger()
RETURNS TRIGGER AS $$
DECLARE
    new_id INTEGER;
BEGIN
    new_id := COALESCE(NEW.id, nextval('vision.lifecycle_events_id_seq'));

    INSERT INTO vision.lifecycle_events_history
        (id, event_id, wr_id, from_state, to_state, actor, reason, metadata, created_at,
         recorded_on_dt, recorded_until_dt)
    VALUES
        (new_id, NEW.event_id, NEW.wr_id, NEW.from_state, NEW.to_state,
         NEW.actor, NEW.reason, NEW.metadata, COALESCE(NEW.created_at, NOW()),
         NOW(), '9999-12-31 23:59:59+00');

    INSERT INTO cascade.events (
        event_id, event_type, source, event_timestamp, payload,
        aggregate_type, aggregate_id, actor_type, actor_id,
        causation_id, caused_by_event_type
    ) VALUES (
        gen_random_uuid(),
        'vision.lifecycle.created',
        'vision',
        COALESCE(NEW.created_at, NOW()),
        jsonb_build_object(
            'event_id',       NEW.event_id,
            'wr_id',          NEW.wr_id,
            'from_state',     NEW.from_state,
            'to_state',       NEW.to_state,
            'actor',          NEW.actor,
            'reason',         NEW.reason,
            'timestamp',      COALESCE(NEW.created_at, NOW()),
            'aggregate_type', 'lifecycle',
            'aggregate_id',   NEW.wr_id
        ),
        'lifecycle',
        NEW.wr_id::text,
        'system',
        COALESCE(NEW.actor, ''),
        NULL,
        NULL
    );

    NEW.id := new_id;
    NEW.created_at := COALESCE(NEW.created_at, NOW());
    NEW.recorded_on_dt := NOW();
    NEW.recorded_until_dt := '9999-12-31 23:59:59+00';
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- ── segment_expired producer A ────────────────────────────────────────
CREATE OR REPLACE FUNCTION nebula.notify_segment_expired() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
DECLARE
  affected_set_ids uuid[];
  v_payload jsonb;
BEGIN
  IF OLD.expiration_dt = '9999-12-31 23:59:59+00'::timestamptz
     AND NEW.expiration_dt != '9999-12-31 23:59:59+00'::timestamptz THEN

    SELECT array_agg(DISTINCT ssm.segment_set_id)
    INTO affected_set_ids
    FROM nebula.segment_set_members ssm
    WHERE ssm.segment_id = NEW.id
      AND ssm.included = true;

    IF affected_set_ids IS NOT NULL AND array_length(affected_set_ids, 1) > 0 THEN
      v_payload := jsonb_build_object(
        'segment_id', NEW.id::text,
        'segment_set_ids', to_jsonb(affected_set_ids),
        'expired_at', now()
      );

      INSERT INTO cascade.events (
        event_id, event_type, source, event_timestamp, payload,
        aggregate_type, aggregate_id, actor_type, actor_id,
        causation_id, caused_by_event_type
      ) VALUES (
        gen_random_uuid(),
        'segment.expired',
        'nebula',
        now(),
        v_payload,
        'segment',
        NEW.id::text,
        'system',
        'nebula',
        NULL,
        NULL
      );
    END IF;
  END IF;
  RETURN NEW;
END;
$$;

-- ── segment_expired producer B (member expiry → segment expiry) ───────
CREATE OR REPLACE FUNCTION public.notify_member_expired()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
BEGIN
  IF OLD.valid_until = '9999-12-31 00:00:00+00'::timestamptz
     AND NEW.valid_until != '9999-12-31 00:00:00+00'::timestamptz THEN
    INSERT INTO cascade.events (
      event_id, event_type, source, event_timestamp, payload,
      aggregate_type, aggregate_id, actor_type, actor_id,
      causation_id, caused_by_event_type
    ) VALUES (
      gen_random_uuid(),
      'segment.expired',
      'nebula',
      now(),
      jsonb_build_object(
        'segment_id', NEW.segment_id::text,
        'segment_set_ids', to_jsonb(ARRAY[NEW.segment_set_id]),
        'reason', 'member_expired'
      ),
      'segment',
      NEW.segment_id::text,
      'system',
      'nebula',
      NULL,
      NULL
    );
  END IF;
  RETURN NEW;
END;
$function$;

-- ── Postconditions ────────────────────────────────────────────────────
DO $$
DECLARE
  v_remaining INTEGER;
BEGIN
  SELECT count(*) INTO v_remaining
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
    AND p.prosrc ILIKE '%pg_notify%'
    AND p.proname IN (
      'trg_notify_transition',
      'notify_comment_created',
      'notify_open_question_event',
      'notify_governance_event',
      'lifecycle_events_insert_trigger',
      'notify_segment_expired',
      'notify_member_expired'
    );

  IF v_remaining <> 0 THEN
    RAISE EXCEPTION 'V226: % converted function(s) still contain pg_notify', v_remaining;
  END IF;

  RAISE NOTICE 'V226 complete — sql-family pg_notify producers enqueue to cascade.events';
END $$;

-- Ledger the apply (DBA lane may also insert this explicitly; idempotent).
DO $$
BEGIN
  IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
    INSERT INTO resolution.migration_ledger
      (schema_name, migration_label, description, applied_by)
    VALUES
      ('sql', 'V226__w1_pg_notify_to_cascade_events',
       'W1 (plan 8261677): convert the sql-family pg_notify producers (except duality_session_events, pending architect ruling) to canonical cascade.events INSERTs',
       current_user)
    ON CONFLICT (schema_name, migration_label) DO NOTHING;
  END IF;
END $$;

COMMIT;

-- Rollback sketch (not applied): restore the pre-V226 pg_notify function
-- bodies from the historical migrations (V042/V048/V051/V095) and the
-- kernel function from typescript/nebula-srv/migrations/008-semantic-kernel.sql.
-- sql/V113 was never converted (duality_session_events stays on pg_notify).
