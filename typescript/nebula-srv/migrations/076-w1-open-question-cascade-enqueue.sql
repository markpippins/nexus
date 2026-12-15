-- Migration 076: W1 — nebula.record_answer enqueues to cascade.events
--
-- Plan 8261677 / docs/db/pre-audit-db-cleanup.md W1.0–W1.5 (2026-12-15).
-- Replaces the pg_notify('open_question_answered', …) producer with one
-- canonical INSERT into cascade.events. The answer-row semantics are
-- unchanged; only the delivery substrate moves. Consumers poll
-- cascade.events for event_type = 'question.answered'.
--
-- Apply through the nebula-srv runner (it stamps nebula.schema_version 076
-- after the file commits). DDL remains DBA-owned; this file is the DBA's to
-- review and apply with explicit owner confirmation (R9).

BEGIN;

CREATE OR REPLACE FUNCTION nebula.record_answer(
  p_question_id uuid,
  p_role text,
  p_answer text,
  p_confidence text DEFAULT 'MEDIUM'::text,
  p_reasoning text DEFAULT NULL::text
)
RETURNS TABLE(
  out_id uuid,
  out_question_id uuid,
  out_role text,
  out_answer text,
  out_confidence text,
  out_reasoning text,
  out_version integer,
  out_answered_at timestamptz
)
LANGUAGE plpgsql
AS $$
DECLARE
  next_version integer;
BEGIN
  UPDATE nebula.open_question_answers_history
     SET valid_until = now(), recorded_until_dt = now()
   WHERE question_id = p_question_id
     AND role = p_role
     AND valid_until > now();

  SELECT COALESCE(MAX(version), 0) + 1
    INTO next_version
    FROM nebula.open_question_answers_history
   WHERE question_id = p_question_id
     AND role = p_role;

  RETURN QUERY
  INSERT INTO nebula.open_question_answers_history
    (question_id, role, answer, confidence, reasoning, version,
     valid_from, recorded_on_dt)
  VALUES
    (p_question_id, p_role, p_answer, p_confidence, p_reasoning, next_version,
     now(), now())
  RETURNING id, question_id, role, answer, confidence, reasoning, version, answered_at;

  UPDATE nebula.open_questions_history
     SET answered_by = p_role,
         answered_at = now()
   WHERE id = p_question_id;

  INSERT INTO cascade.events (
    event_id, event_type, source, event_timestamp, payload,
    aggregate_type, aggregate_id, actor_type, actor_id,
    causation_id, caused_by_event_type
  ) VALUES (
    gen_random_uuid(),
    'question.answered',
    'nebula',
    now(),
    jsonb_build_object(
      'event_type', 'question.answered',
      'question_id', p_question_id,
      'role', p_role,
      'version', next_version,
      'timestamp', now()
    ),
    'open_question',
    p_question_id::text,
    'agent',
    p_role,
    NULL,
    NULL
  );
END;
$$;

-- Postcondition: this writer must not contain pg_notify.
DO $$
DECLARE
  v_src text;
BEGIN
  SELECT prosrc INTO v_src
  FROM pg_proc p
  JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname = 'nebula' AND p.proname = 'record_answer'
  LIMIT 1;

  IF v_src IS NULL THEN
    RAISE EXCEPTION 'Migration 076: nebula.record_answer is missing';
  END IF;
  IF v_src ILIKE '%pg_notify%' THEN
    RAISE EXCEPTION 'Migration 076: nebula.record_answer still contains pg_notify';
  END IF;

  RAISE NOTICE 'Migration 076 complete — record_answer enqueues question.answered to cascade.events';
END $$;

COMMIT;
