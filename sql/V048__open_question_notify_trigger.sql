-- V048: open_questions answer/resolve producers → cascade.events
--
-- Enqueues onto the canonical cascade.events bus when status changes to
-- 'RESOLVED' (question.resolved). question.answered is owned by
-- nebula.record_answer (nebula-srv migration 074); the answered_by
-- side-effect of an answer insert is explicitly skipped here so the event
-- is not published twice.
--
-- Consumers (obs_subscriber.py) poll cascade.events and publish
-- CanonicalEnvelopes over NATS. W1 (plan 8261677, 2026-12-15).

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
        gen_random_uuid(),
        'question.resolved',
        'nebula',
        NOW(),
        json_build_object(
          'event_type', 'question.resolved',
          'question_id', NEW.id,
          'title', NEW.title,
          'category', NEW.category,
          'resolved_by', NEW.resolved_by,
          'requirement_id', NEW.requirement_id,
          'candidate_id', NEW.candidate_id,
          'timestamp', NOW()
        )::jsonb,
        'open_question',
        NEW.id::text,
        'agent',
        NEW.resolved_by,
        NULL,
        NULL
      );
    END IF;
  END IF;

  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_notify_open_question_event ON nebula.open_questions;
CREATE TRIGGER trg_notify_open_question_event
  AFTER UPDATE ON nebula.open_questions
  FOR EACH ROW
  EXECUTE FUNCTION nebula.notify_open_question_event();
