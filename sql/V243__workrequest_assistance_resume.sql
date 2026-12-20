-- V243. Opt-in assistance and revision-aware claim delivery.
-- Reuse the V230 outcome wrapper and V239 budget/claim paths. Assistance is
-- a generated request AND a blocking dependency, including after hold release.
BEGIN;

CREATE OR REPLACE FUNCTION resolution.work_request_assistance_allowed(
    o resolution.work_request_outcome, wr resolution.work_request, target text
) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT COALESCE(o.outcome_type = 'blocked'
        AND o.request_id = wr.id AND wr.consumed_at IS NULL
        AND wr.business_status IN ('DRAFT','APPROVED')
        AND target = o.suggested_role AND target <> o.role
        AND target IN ('reviewer','architect')
        AND jsonb_typeof(wr.context->'assistance_roles') = 'array'
        AND (wr.context->'assistance_roles') ? target
        AND jsonb_typeof(o.evidence->'question') = 'string'
        AND btrim(o.evidence->>'question') <> '', false);
$$;

-- Existing ordinary dependencies keep their original terminal-state rules.
-- A consultation needs an explicit positive answer. A binding decision
-- additionally requires the current refinement authorized by that child.
CREATE OR REPLACE VIEW resolution.work_request_assistance_answer AS
SELECT e.parent_work_request_id AS parent_id, child.id AS child_id,
       o.summary, o.evidence, o.role, o.created_at,
       COALESCE(child.business_status = 'COMPLETED' AND (
           (o.role = 'reviewer' AND o.evidence->>'disposition' = 'resolved')
           OR (o.role = 'architect' AND o.evidence->>'decision' = 'approved'
               AND EXISTS (
                  -- A later refinement must not reopen earlier decisions.
                  WITH RECURSIVE history(id) AS (
                      SELECT resolution.work_request_current_revision(e.parent_work_request_id)
                      UNION
                      SELECT prev.parent_revision_id
                        FROM resolution.work_request_revision prev
                        JOIN history ON prev.id = history.id
                  )
                  SELECT 1 FROM resolution.work_request_revision rev
                  JOIN resolution.receipt r ON r.id = rev.decision_receipt_id
                  JOIN resolution.work_request_edge ref
                    ON ref.parent_work_request_id = child.id
                   AND ref.child_work_request_id = e.parent_work_request_id
                   AND ref.edge_type = 'refines' AND ref.valid_until = 'infinity'
                  WHERE rev.id IN (SELECT id FROM history)
                    AND rev.work_request_id = e.parent_work_request_id
                    AND ref.metadata->>'subject_revision_id' = rev.subject_revision_id::text
                    AND (child.context->>'subject_revision_id' IS NULL OR
                         child.context->>'subject_revision_id' = rev.subject_revision_id::text)
                    AND r.kind = 'work_request_decision'
                    AND r.payload->>'decision' = 'approved'
                    AND r.payload->>'affected_work_request_id' = e.parent_work_request_id::text
                    AND r.payload->>'commissioning_work_request_id' = child.id::text
                    AND r.payload->>'subject_revision_id' = rev.subject_revision_id::text
                    AND ref.metadata->>'decision_receipt_id' = r.id::text
               ))
       ), false) AS resolved
  FROM resolution.work_request_edge e
  JOIN resolution.work_request child ON child.id = e.child_work_request_id
  LEFT JOIN resolution.work_request_outcome o
    ON o.request_id = child.id AND o.outcome_type = 'completed'
 WHERE e.edge_type = 'blocked_by' AND e.valid_until = 'infinity'
   AND child.context->>'source_outcome_type' = 'blocked'
   AND child.context->>'source_work_request_id' = e.parent_work_request_id::text;

CREATE OR REPLACE FUNCTION resolution.work_request_waiting_for_help(parent_id uuid)
RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT 1 FROM resolution.work_request_budget_hold h
         WHERE h.source_request_id = $1 AND h.state IN ('waiting','cycle_blocked')
           AND h.payload->'context'->>'source_outcome_type' = 'blocked'
    ) OR EXISTS (
        SELECT 1 FROM resolution.work_request_assistance_answer a
         WHERE a.parent_id = $1 AND NOT a.resolved
    );
$$;

-- Construct server-owned prompt fields before binding the next claim.
-- Use the last settled attempt, never a dispatch that was only released.
CREATE OR REPLACE FUNCTION resolution.work_request_dispatch_context(wr resolution.work_request)
RETURNS jsonb LANGUAGE plpgsql STABLE AS $$
DECLARE
    ctx jsonb := COALESCE(wr.context,'{}') - 'resume_revision' - 'assistance_answers';
    prior_id uuid;
    answers jsonb;
BEGIN
    IF resolution.work_request_current_revision(wr.id) IS NOT NULL THEN
        SELECT c.revision_id INTO prior_id
          FROM resolution.work_request_outcome o
          JOIN resolution.work_request_claim c ON c.id = o.claim_id
         WHERE o.request_id = wr.id ORDER BY o.created_at DESC LIMIT 1;
        IF prior_id IS NULL THEN
            SELECT id INTO prior_id FROM resolution.work_request_revision
             WHERE work_request_id = wr.id ORDER BY revision_number LIMIT 1;
        END IF;
        SELECT ctx || jsonb_build_object('resume_revision', to_jsonb(rc)) INTO ctx
          FROM resolution.work_request_resume_context(wr.id, prior_id) rc;
    END IF;
    SELECT jsonb_agg(to_jsonb(a) ORDER BY a.created_at, a.child_id) INTO answers
      FROM resolution.work_request_assistance_answer a
     WHERE a.parent_id = wr.id AND a.resolved;
    IF answers IS NOT NULL THEN
        ctx := ctx || jsonb_build_object('assistance_answers', answers);
    END IF;
    RETURN ctx;
END;
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_followup_create(
    p_outcome_id uuid,
    p_title text,
    p_description text,
    p_role text,
    p_request_kind text,
    p_acceptance_criteria jsonb,
    p_created_by text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_outcome resolution.work_request_outcome%ROWTYPE;
    v_source resolution.work_request%ROWTYPE;
    v_new_id uuid := gen_random_uuid();
    v_actor text := NULLIF(btrim(COALESCE(p_created_by, '')), '');
    v_evidence jsonb;
    v_live_urls jsonb;
    v_parent_lineage resolution.work_request_lineage%ROWTYPE;
    v_root uuid;
    v_parent_id uuid;
    v_child_depth integer;
    v_child_fp text;
    v_context jsonb;
    v_limit numeric;
    v_enabled boolean;
    v_reason text := NULL;
    v_count integer;
    v_budget resolution.work_request_budget%ROWTYPE;
    v_hold_id uuid;
    v_new_context jsonb;
    v_source_key text;
BEGIN
    IF p_outcome_id IS NULL THEN
        RAISE EXCEPTION 'work_request_followup_create: outcome_not_found';
    END IF;
    SELECT * INTO v_outcome
      FROM resolution.work_request_outcome
     WHERE id = p_outcome_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_followup_create: outcome_not_found';
    END IF;
    SELECT * INTO v_source
      FROM resolution.work_request
     WHERE id = v_outcome.request_id;
    IF NOT FOUND OR (CASE WHEN v_outcome.outcome_type = 'blocked' THEN
        NOT resolution.work_request_assistance_allowed(v_outcome, v_source, p_role)
        ELSE v_source.business_status <> 'COMPLETED' OR v_source.consumed_at IS NULL
    END) THEN
        RAISE EXCEPTION 'work_request_followup_create: source_not_settled';
    END IF;
    IF v_outcome.outcome_type = 'blocked' AND EXISTS (
        SELECT 1 FROM resolution.work_request_budget_hold h
         WHERE h.source_outcome_id = p_outcome_id
    ) THEN
        RAISE EXCEPTION 'work_request_followup_create: assistance_already_held';
    END IF;
    IF p_title IS NULL OR btrim(p_title) = '' THEN
        RAISE EXCEPTION 'work_request_followup_create: invalid_title';
    END IF;
    IF p_description IS NULL OR btrim(p_description) = '' THEN
        RAISE EXCEPTION 'work_request_followup_create: invalid_description';
    END IF;
    IF p_role IS NULL OR btrim(p_role) = '' OR NOT EXISTS (
        SELECT 1 FROM tackle.roles r WHERE r.name = p_role
    ) THEN
        RAISE EXCEPTION 'work_request_followup_create: role_unknown';
    END IF;
    IF p_request_kind IS NULL OR NOT EXISTS (
        SELECT 1 FROM resolution.request_kind_registry k
         WHERE k.request_kind = p_request_kind
    ) THEN
        RAISE EXCEPTION 'work_request_followup_create: request_kind_unknown';
    END IF;
    IF p_acceptance_criteria IS NOT NULL
       AND jsonb_typeof(p_acceptance_criteria) <> 'array' THEN
        RAISE EXCEPTION 'work_request_followup_create: invalid_acceptance_criteria';
    END IF;
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'work_request_followup_create: invalid_created_by';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM resolution.work_request_edge e
         WHERE e.edge_type = 'caused_followup'
           AND e.metadata->>'outcome_id' = p_outcome_id::text
    ) THEN
        RAISE EXCEPTION 'work_request_followup_create: followup_exists';
    END IF;

    v_evidence := COALESCE(v_outcome.evidence, '{}'::jsonb);
    v_live_urls := resolution.work_request_evidence_urls(v_evidence);
    v_parent_id := v_outcome.request_id;
    SELECT root_request_id, parent_request_id, depth, question_fingerprint
      INTO v_parent_lineage.root_request_id, v_parent_lineage.parent_request_id,
           v_parent_lineage.depth, v_parent_lineage.question_fingerprint
      FROM resolution.work_request_lineage_ensure(v_parent_id);
    v_root := v_parent_lineage.root_request_id;
    PERFORM resolution.work_request_budget_root_lock(v_root);
    PERFORM resolution.work_request_budget_ensure(v_root);

    SELECT * INTO v_budget
      FROM resolution.work_request_budget
     WHERE root_request_id = v_root;

    v_source_key := NULLIF(lower(btrim(COALESCE(v_source.context->>'question_key', ''))), '');
    v_context := jsonb_build_object(
        'objective', p_description,
        'acceptance_criteria', COALESCE(p_acceptance_criteria, '[]'::jsonb),
        'source_outcome_id', p_outcome_id::text,
        'source_work_request_id', v_outcome.request_id::text,
        'source_outcome_role', v_outcome.role,
        'source_outcome_type', v_outcome.outcome_type,
        'source_outcome_summary', v_outcome.summary,
        'source_outcome_evidence', v_evidence,
        'live_urls', v_live_urls
    );
    IF v_outcome.outcome_type = 'blocked' THEN
        v_context := v_context || jsonb_strip_nulls(jsonb_build_object(
            'campaign', v_source.context->>'campaign',
            'lineage', v_root, 'assistance_roles', v_source.context->'assistance_roles',
            'task_slug', CASE WHEN p_role = 'architect' THEN 'decide-architecture' END,
            'subject_revision_id', resolution.work_request_current_revision(v_parent_id)
        ));
    ELSIF v_source_key IS NOT NULL THEN
        v_context := v_context || jsonb_build_object('question_key', v_source_key);
    END IF;
    v_child_fp := resolution.work_request_question_fingerprint(
        v_context, p_title, p_description
    );
    v_child_depth := v_parent_lineage.depth + 1;

    -- Checks in deterministic order; first refusal wins.
    IF v_budget.expires_at IS NOT NULL AND now() > v_budget.expires_at THEN
        v_reason := 'budget_expired';
    END IF;

    IF v_reason IS NULL THEN
        SELECT limit_value, enabled INTO v_limit, v_enabled
          FROM resolution.work_request_budget_effective_limit(v_root)
         WHERE dimension = 'max_depth';
        IF FOUND AND v_enabled AND v_child_depth > v_limit THEN
            v_reason := 'budget_exhausted:max_depth';
        END IF;
    END IF;

    IF v_reason IS NULL THEN
        SELECT limit_value, enabled INTO v_limit, v_enabled
          FROM resolution.work_request_budget_effective_limit(v_root)
         WHERE dimension = 'max_children_per_request';
        IF FOUND AND v_enabled THEN
            SELECT count(*) INTO v_count
              FROM resolution.work_request_budget_ledger l
             WHERE l.root_request_id = v_root
               AND l.kind = 'generated_request'
               AND l.allowed
               AND l.evidence->>'parent_request_id' = v_parent_id::text;
            IF v_count >= v_limit THEN
                v_reason := 'budget_exhausted:max_children_per_request';
            END IF;
        END IF;
    END IF;

    IF v_reason IS NULL THEN
        SELECT limit_value, enabled INTO v_limit, v_enabled
          FROM resolution.work_request_budget_effective_limit(v_root)
         WHERE dimension = 'max_total_requests';
        IF FOUND AND v_enabled THEN
            SELECT count(*) INTO v_count
              FROM resolution.work_request_budget_ledger l
             WHERE l.root_request_id = v_root
               AND l.kind = 'generated_request'
               AND l.allowed;
            IF v_count >= v_limit THEN
                v_reason := 'budget_exhausted:max_total_requests';
            END IF;
        END IF;
    END IF;

    IF v_reason IS NULL THEN
        SELECT limit_value, enabled INTO v_limit, v_enabled
          FROM resolution.work_request_budget_effective_limit(v_root)
         WHERE dimension = 'max_repeated_question';
        IF FOUND AND v_enabled THEN
            SELECT count(*) INTO v_count
              FROM resolution.work_request_lineage l
             WHERE l.root_request_id = v_root
               AND l.question_fingerprint = v_child_fp;
            IF v_count > v_limit THEN
                v_reason := 'repeated_question_cycle';
            END IF;
        END IF;
    END IF;

    IF v_reason IS NOT NULL THEN
        INSERT INTO resolution.work_request_budget_ledger
            (root_request_id, request_id, kind, amount, allowed, reason,
             evidence, question_fingerprint, actor)
        VALUES
            (v_root, v_parent_id, 'refusal', 0, false, v_reason,
             jsonb_build_object(
                 'source_outcome_id', p_outcome_id::text,
                 'requested_role', p_role,
                 'depth', v_child_depth,
                 'question_fingerprint', v_child_fp
             ),
             v_child_fp, v_actor);
        INSERT INTO resolution.work_request_budget_hold
            (root_request_id, source_outcome_id, source_request_id,
             requested_role, title, description, payload, state, reason)
        VALUES
            (v_root, p_outcome_id, v_parent_id, p_role, btrim(p_title),
             p_description,
             jsonb_build_object(
                 'request_kind', p_request_kind,
                 'acceptance_criteria', COALESCE(p_acceptance_criteria, '[]'::jsonb),
                 'context', v_context,
                 'question_fingerprint', v_child_fp,
                 'parent_request_id', v_parent_id,
                 'depth', v_child_depth
             ),
             CASE WHEN v_reason IN ('repeated_question_cycle', 'cycle_detected')
                  THEN 'cycle_blocked' ELSE 'waiting' END,
             v_reason)
        RETURNING id INTO v_hold_id;
        RETURN NULL;
    END IF;

    INSERT INTO resolution.work_request
        (id, title, description, business_status, intent, context,
         constraints, created_by, request_kind, recorded_on_dt, updated_at)
    VALUES
        (v_new_id, btrim(p_title), p_description, 'APPROVED', NULL,
         v_context, '{}'::jsonb, v_actor, p_request_kind, now(), now());
    INSERT INTO resolution.request_role_eligibility (request_id, role)
    VALUES (v_new_id, p_role);
    INSERT INTO resolution.work_request_edge
        (parent_work_request_id, child_work_request_id, edge_type, metadata)
    VALUES
        (v_parent_id, v_new_id, 'caused_followup',
         jsonb_build_object('outcome_id', p_outcome_id::text,
                            'created_by', v_actor));
    INSERT INTO resolution.work_request_lineage
        (request_id, root_request_id, parent_request_id, depth,
         question_fingerprint)
    VALUES
        (v_new_id, v_root, v_parent_id, v_child_depth, v_child_fp);
    INSERT INTO resolution.work_request_budget_ledger
        (root_request_id, request_id, kind, amount, unit, allowed, reason,
         evidence, question_fingerprint, actor)
    VALUES
        (v_root, v_new_id, 'generated_request', 1, 'request', true, 'admitted',
         jsonb_build_object('parent_request_id', v_parent_id,
                            'outcome_id', p_outcome_id::text),
         v_child_fp, v_actor);
    IF v_outcome.outcome_type = 'blocked' THEN
        PERFORM resolution.work_request_blocked_by_create(v_parent_id, v_new_id, v_actor);
    END IF;
    RETURN v_new_id;
EXCEPTION
    WHEN unique_violation THEN
        IF SQLERRM LIKE '%uq_work_request_edge_caused_outcome%'
           OR SQLERRM LIKE '%uq_work_request_edge_caused_child%' THEN
            RAISE EXCEPTION 'work_request_followup_create: followup_exists';
        END IF;
        RAISE;
END;
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_budget_release_holds(
    p_root_request_id uuid,
    p_actor text DEFAULT 'workrequest-budget'
)
RETURNS TABLE (
    hold_id uuid,
    released boolean,
    reason text
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_hold resolution.work_request_budget_hold%ROWTYPE;
    v_budget resolution.work_request_budget%ROWTYPE;
    v_parent_lineage resolution.work_request_lineage%ROWTYPE;
    v_parent uuid;
    v_depth integer;
    v_fp text;
    v_context jsonb;
    v_role text;
    v_kind text;
    v_acceptance jsonb;
    v_new_id uuid;
    v_reason text;
    v_limit numeric;
    v_enabled boolean;
    v_count integer;
    v_actor text := COALESCE(NULLIF(btrim(COALESCE(p_actor, '')), ''), 'workrequest-budget');
    v_life numeric;
    v_life_enabled boolean;
BEGIN
    PERFORM resolution.work_request_budget_root_lock(p_root_request_id);
    PERFORM resolution.work_request_budget_ensure(p_root_request_id);
    SELECT * INTO v_budget
      FROM resolution.work_request_budget
     WHERE root_request_id = p_root_request_id;

    FOR v_hold IN
        SELECT h.*
          FROM resolution.work_request_budget_hold h
         WHERE h.root_request_id = p_root_request_id
           AND h.state IN ('waiting', 'cycle_blocked')
         ORDER BY h.created_at ASC, h.id ASC
        FOR UPDATE
    LOOP
        v_reason := NULL;
        v_parent := (v_hold.payload->>'parent_request_id')::uuid;
        v_depth := (v_hold.payload->>'depth')::integer;
        v_fp := COALESCE(v_hold.payload->>'question_fingerprint', '');
        v_role := v_hold.requested_role;
        v_kind := v_hold.payload->>'request_kind';
        v_acceptance := COALESCE(v_hold.payload->'acceptance_criteria', '[]'::jsonb);
        v_context := COALESCE(v_hold.payload->'context', '{}'::jsonb);

        -- Recheck the original opt-in before materializing a held consultation.
        IF v_hold.source_request_id IS NULL
           OR NOT EXISTS (
               SELECT 1 FROM resolution.work_request wr
                WHERE wr.id = v_hold.source_request_id
                  AND CASE WHEN v_context->>'source_outcome_type' = 'blocked' THEN
                      EXISTS (SELECT 1 FROM resolution.work_request_outcome o
                               WHERE o.id = v_hold.source_outcome_id
                                 AND resolution.work_request_assistance_allowed(o, wr, v_role))
                      ELSE wr.business_status = 'COMPLETED' AND wr.consumed_at IS NOT NULL END
           ) THEN
            v_reason := 'source_not_settled';
        END IF;

        IF v_reason IS NULL THEN
            SELECT root_request_id, parent_request_id, depth, question_fingerprint
              INTO v_parent_lineage.root_request_id, v_parent_lineage.parent_request_id,
                   v_parent_lineage.depth, v_parent_lineage.question_fingerprint
              FROM resolution.work_request_lineage_ensure(v_parent);
            IF v_parent_lineage.root_request_id <> p_root_request_id THEN
                v_reason := 'parentage_conflict';
            END IF;
        END IF;

        IF v_reason IS NULL AND v_budget.expires_at IS NOT NULL
           AND now() > v_budget.expires_at THEN
            v_reason := 'budget_expired';
        END IF;

        IF v_reason IS NULL THEN
            SELECT limit_value, enabled INTO v_limit, v_enabled
              FROM resolution.work_request_budget_effective_limit(p_root_request_id)
             WHERE dimension = 'max_depth';
            IF FOUND AND v_enabled AND v_depth > v_limit THEN
                v_reason := 'budget_exhausted:max_depth';
            END IF;
        END IF;

        IF v_reason IS NULL THEN
            SELECT limit_value, enabled INTO v_limit, v_enabled
              FROM resolution.work_request_budget_effective_limit(p_root_request_id)
             WHERE dimension = 'max_children_per_request';
            IF FOUND AND v_enabled THEN
                SELECT count(*) INTO v_count
                  FROM resolution.work_request_budget_ledger l
                 WHERE l.root_request_id = p_root_request_id
                   AND l.kind = 'generated_request' AND l.allowed
                   AND l.evidence->>'parent_request_id' = v_parent::text;
                IF v_count >= v_limit THEN
                    v_reason := 'budget_exhausted:max_children_per_request';
                END IF;
            END IF;
        END IF;

        IF v_reason IS NULL THEN
            SELECT limit_value, enabled INTO v_limit, v_enabled
              FROM resolution.work_request_budget_effective_limit(p_root_request_id)
             WHERE dimension = 'max_total_requests';
            IF FOUND AND v_enabled THEN
                SELECT count(*) INTO v_count
                  FROM resolution.work_request_budget_ledger l
                 WHERE l.root_request_id = p_root_request_id
                   AND l.kind = 'generated_request' AND l.allowed;
                IF v_count >= v_limit THEN
                    v_reason := 'budget_exhausted:max_total_requests';
                END IF;
            END IF;
        END IF;

        IF v_reason IS NULL THEN
            SELECT limit_value, enabled INTO v_limit, v_enabled
              FROM resolution.work_request_budget_effective_limit(p_root_request_id)
             WHERE dimension = 'max_repeated_question';
            IF FOUND AND v_enabled THEN
                SELECT count(*) INTO v_count
                  FROM resolution.work_request_lineage l
                 WHERE l.root_request_id = p_root_request_id
                   AND l.question_fingerprint = v_fp;
                IF v_count > v_limit THEN
                    v_reason := 'repeated_question_cycle';
                END IF;
            END IF;
        END IF;

        IF v_reason IS NULL THEN
            -- Released: create the request and record the generation debit.
            v_new_id := gen_random_uuid();
            INSERT INTO resolution.work_request
                (id, title, description, business_status, intent, context,
                 constraints, created_by, request_kind, recorded_on_dt, updated_at)
            VALUES
                (v_new_id, v_hold.title, v_hold.description, 'APPROVED', NULL,
                 v_context, '{}'::jsonb, v_actor, v_kind, now(), now());
            INSERT INTO resolution.request_role_eligibility (request_id, role)
            VALUES (v_new_id, v_role);
            INSERT INTO resolution.work_request_edge
                (parent_work_request_id, child_work_request_id, edge_type, metadata)
            VALUES
                (v_parent, v_new_id, 'caused_followup',
                 jsonb_build_object(
                     'outcome_id', v_hold.source_outcome_id::text,
                     'hold_id', v_hold.id::text,
                     'created_by', v_actor));
            IF v_context->>'source_outcome_type' = 'blocked' THEN
                PERFORM resolution.work_request_blocked_by_create(v_parent, v_new_id, v_actor);
            END IF;
            INSERT INTO resolution.work_request_lineage
                (request_id, root_request_id, parent_request_id, depth,
                 question_fingerprint)
            VALUES
                (v_new_id, p_root_request_id, v_parent, v_depth, v_fp);
            INSERT INTO resolution.work_request_budget_ledger
                (root_request_id, request_id, hold_id, kind, amount, unit,
                 allowed, reason, evidence, question_fingerprint, actor)
            VALUES
                (p_root_request_id, v_new_id, v_hold.id,
                 'generated_request', 1, 'request', true, 'hold_released',
                 jsonb_build_object('parent_request_id', v_parent,
                                    'source_outcome_id', v_hold.source_outcome_id::text),
                 v_fp, v_actor);
            INSERT INTO resolution.work_request_budget_ledger
                (root_request_id, request_id, hold_id, kind, amount,
                 allowed, reason, evidence, actor)
            VALUES
                (p_root_request_id, v_new_id, v_hold.id,
                 'hold_release', 0, true, 'released',
                 jsonb_build_object('hold_id', v_hold.id::text), v_actor);
            UPDATE resolution.work_request_budget_hold
               SET state = 'released',
                   reason = 'released',
                   released_request_id = v_new_id,
                   attempt_count = attempt_count + 1,
                   updated_at = now()
             WHERE id = v_hold.id;
            hold_id := v_hold.id;
            released := true;
            reason := 'released';
            RETURN NEXT;
            CONTINUE;
        END IF;

        -- Continued hold: record the attempt and keep the hold visible.
        INSERT INTO resolution.work_request_budget_ledger
            (root_request_id, request_id, hold_id, kind, amount,
             allowed, reason, evidence, question_fingerprint, actor)
        VALUES
            (p_root_request_id, v_hold.source_request_id, v_hold.id,
             'hold_release', 0, false, v_reason,
             jsonb_build_object('hold_id', v_hold.id::text), v_fp, v_actor);
        UPDATE resolution.work_request_budget_hold
           SET state = CASE WHEN v_reason IN ('repeated_question_cycle', 'cycle_detected')
                            THEN 'cycle_blocked' ELSE 'waiting' END,
               reason = v_reason,
               attempt_count = attempt_count + 1,
               updated_at = now()
         WHERE id = v_hold.id;
        hold_id := v_hold.id;
        released := false;
        reason := v_reason;
        RETURN NEXT;

        -- Capacity is exhausted for the whole root: stop attempting later
        -- holds. Cycle refusals are item-specific and allow later items.
        IF v_reason IN ('budget_expired', 'budget_exhausted:max_depth',
                        'budget_exhausted:max_children_per_request',
                        'budget_exhausted:max_total_requests') THEN
            EXIT;
        END IF;
    END LOOP;
END;
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_outcome_record_with_followup(
    p_request_id uuid,
    p_claim_id uuid,
    p_harness_job_id text,
    p_role text,
    p_outcome_type text,
    p_summary text,
    p_evidence jsonb,
    p_suggested_role text
)
RETURNS TABLE (
    outcome_id uuid,
    followup_id uuid
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_outcome_id uuid;
    v_followup_id uuid;
    v_summary text;
    v_role text;
    v_actor text;
    v_request_kind text;
    v_acceptance_criteria jsonb;
BEGIN
    v_outcome_id := resolution.work_request_outcome_record(
        p_request_id,
        p_claim_id,
        p_harness_job_id,
        p_role,
        p_outcome_type,
        p_summary,
        p_evidence,
        p_suggested_role
    );

    IF p_outcome_type = 'blocked' AND EXISTS (
        SELECT 1 FROM resolution.work_request_outcome o
        JOIN resolution.work_request wr ON wr.id = o.request_id
         WHERE o.id = v_outcome_id
           AND resolution.work_request_assistance_allowed(o, wr, o.suggested_role)
    ) THEN
        v_role := btrim(p_suggested_role);
        v_summary := btrim(p_evidence->>'question');
        v_followup_id := resolution.work_request_followup_create(
            v_outcome_id, 'Assistance: ' || left(v_summary, 160), v_summary, v_role,
            CASE WHEN v_role = 'architect' THEN 'decision' ELSE 'attestation' END,
            jsonb_build_array(CASE WHEN v_role = 'architect'
                THEN 'Record a decision. Approval requires a governed receipt and refinement of the subject.'
                ELSE 'Return evidence with disposition resolved only if the dependency is cleared. Otherwise return unresolved.' END),
            p_role);
    ELSIF p_outcome_type = 'completed' THEN
        v_summary := btrim(p_summary);
        v_role := COALESCE(
            NULLIF(btrim(COALESCE(p_suggested_role, '')), ''),
            btrim(p_role)
        );

        -- Loop guard: one completed outcome never creates a follow-up for the
        -- role that just completed it. Self-suggestions and omitted
        -- suggestions settle without a follow-up so an enabled role lane
        -- becomes idle instead of claiming its own follow-up forever.
        IF lower(btrim(v_role)) = lower(btrim(COALESCE(p_role, ''))) THEN
            v_followup_id := NULL;
        ELSE
            v_actor := COALESCE(
                NULLIF(btrim(COALESCE(p_role, '')), ''),
                'workrequest-lane'
            );
            v_request_kind := CASE
                WHEN lower(v_role) IN ('reviewer', 'inspector', 'analyst', 'tester') THEN 'attestation'
                WHEN lower(v_role) IN ('architect', 'planner') THEN 'decision'
                ELSE 'build'
            END;
            v_acceptance_criteria := jsonb_build_array(
                'Complete the follow-up work from outcome ' || v_outcome_id::text || '.',
                'Record a typed outcome for this follow-up WorkRequest.'
            );

            v_followup_id := resolution.work_request_followup_create(
                v_outcome_id,
                'Follow-up: ' || v_summary,
                v_summary || E'\n\nSource WorkRequest: ' || p_request_id::text
                    || E'\nOutcome: ' || v_outcome_id::text,
                v_role,
                v_request_kind,
                v_acceptance_criteria,
                v_actor
            );
        END IF;
    END IF;

    RETURN QUERY SELECT v_outcome_id, v_followup_id;
END;
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_claim_next(
    p_role text,
    p_lease_seconds integer DEFAULT 900
)
RETURNS TABLE (
    claim_id uuid,
    request_id uuid,
    role text,
    title text,
    description text,
    context jsonb,
    constraints jsonb,
    request_kind text,
    prior_business_status text,
    lease_expires_at timestamptz
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_request_id uuid;
    v_prior_status text;
    v_claim_id uuid;
    v_lease_expires_at timestamptz;
    v_allowed boolean;
    v_denied_dimension text;
    v_denied_key text;
    v_limit integer;
    v_active integer;
    v_reason text;
    v_event uuid;
    v_lineage resolution.work_request_lineage%ROWTYPE;
    v_budget resolution.work_request_budget%ROWTYPE;
    v_blimit numeric;
    v_benabled boolean;
    v_count integer;
    v_refusal_reason text := NULL;
    v_root uuid;
BEGIN
    IF p_role IS NULL OR btrim(p_role) = '' THEN
        RAISE EXCEPTION 'work_request_claim_next: invalid_role';
    END IF;
    IF p_lease_seconds IS NULL OR p_lease_seconds <= 0 THEN
        RAISE EXCEPTION 'work_request_claim_next: invalid_lease_seconds';
    END IF;

    -- Lock order per root: resolve the candidate's root read-only, take the
    -- per-root advisory lock, then lock the request row. This serializes
    -- checks and avoids row/advisory deadlocks across lineages.
    LOOP
        SELECT wr.id, wr.business_status
          INTO v_request_id, v_prior_status
          FROM resolution.work_request wr
         WHERE wr.business_status IN ('DRAFT', 'APPROVED')
           AND wr.consumed_at IS NULL
           AND NOT resolution.work_request_waiting_for_help(wr.id)
           AND EXISTS (
                 SELECT 1
                   FROM resolution.request_role_eligibility e
                  WHERE e.request_id = wr.id
                    AND e.role = p_role
               )
           AND NOT EXISTS (
                 SELECT 1
                   FROM resolution.work_request_claim c
                  WHERE c.request_id = wr.id
                    AND c.state = 'ACTIVE'
               )
           AND NOT EXISTS (
                 SELECT 1
                   FROM resolution.work_request_dead_letter dl
                  WHERE dl.request_id = wr.id
                    AND dl.requeued_at IS NULL
               )
           AND NOT EXISTS (
                 SELECT 1
                   FROM resolution.work_request_edge e
                   JOIN resolution.work_request blocker
                     ON blocker.id = e.child_work_request_id
                  WHERE e.parent_work_request_id = wr.id
                    AND e.edge_type = 'blocked_by'
                    AND e.valid_until = 'infinity'::timestamptz
                    AND blocker.business_status NOT IN ('COMPLETED', 'CANCELLED')
               )
         ORDER BY wr.created_at ASC, wr.id ASC
         LIMIT 1;
        IF v_request_id IS NULL THEN
            RETURN;
        END IF;

        v_root := resolution.work_request_resolve_root(v_request_id);
        PERFORM resolution.work_request_budget_root_lock(v_root);

        -- Re-check and lock the candidate after the root lock; another
        -- claimant may have taken it while this session waited.
        SELECT wr.id, wr.business_status
          INTO v_request_id, v_prior_status
          FROM resolution.work_request wr
         WHERE wr.id = v_request_id
           AND wr.business_status IN ('DRAFT', 'APPROVED')
           AND wr.consumed_at IS NULL
           AND NOT resolution.work_request_waiting_for_help(wr.id)
           AND EXISTS (
                 SELECT 1
                   FROM resolution.request_role_eligibility e
                  WHERE e.request_id = wr.id
                    AND e.role = p_role
               )
           AND NOT EXISTS (
                 SELECT 1
                   FROM resolution.work_request_claim c
                  WHERE c.request_id = wr.id
                    AND c.state = 'ACTIVE'
               )
           AND NOT EXISTS (
                 SELECT 1
                   FROM resolution.work_request_dead_letter dl
                  WHERE dl.request_id = wr.id
                    AND dl.requeued_at IS NULL
               )
           AND NOT EXISTS (
                 SELECT 1
                   FROM resolution.work_request_edge e
                   JOIN resolution.work_request blocker
                     ON blocker.id = e.child_work_request_id
                  WHERE e.parent_work_request_id = wr.id
                    AND e.edge_type = 'blocked_by'
                    AND e.valid_until = 'infinity'::timestamptz
                    AND blocker.business_status NOT IN ('COMPLETED', 'CANCELLED')
               )
         FOR UPDATE OF wr SKIP LOCKED;
        IF FOUND THEN
            EXIT;
        END IF;
        v_request_id := NULL;
    END LOOP;

    -- Budget checks run under the per-root advisory lock. Lineage/ensure now
    -- inserts rows under that lock, serialized for this root.
    SELECT root_request_id, parent_request_id, depth, question_fingerprint
      INTO v_lineage.root_request_id, v_lineage.parent_request_id,
           v_lineage.depth, v_lineage.question_fingerprint
      FROM resolution.work_request_lineage_ensure(v_request_id);
    PERFORM resolution.work_request_budget_ensure(v_lineage.root_request_id);
    SELECT * INTO v_budget
      FROM resolution.work_request_budget
     WHERE root_request_id = v_lineage.root_request_id;

    IF v_budget.expires_at IS NOT NULL AND now() > v_budget.expires_at THEN
        v_refusal_reason := 'budget_expired';
    END IF;

    IF v_refusal_reason IS NULL THEN
        SELECT limit_value, enabled INTO v_blimit, v_benabled
          FROM resolution.work_request_budget_effective_limit(v_lineage.root_request_id)
         WHERE dimension = 'max_harness_executions';
        IF FOUND AND v_benabled THEN
            SELECT count(*) INTO v_count
              FROM resolution.work_request_budget_ledger l
             WHERE l.root_request_id = v_lineage.root_request_id
               AND l.kind = 'harness_execution'
               AND l.allowed;
            SELECT v_count + count(*) INTO v_count
              FROM resolution.work_request_claim c
              JOIN resolution.work_request_lineage l ON l.request_id = c.request_id
             WHERE c.state = 'ACTIVE'
               AND c.harness_job_id IS NULL
               AND l.root_request_id = v_lineage.root_request_id;
            IF v_count >= v_blimit THEN
                v_refusal_reason := 'budget_exhausted:max_harness_executions';
            END IF;
        END IF;
    END IF;

    IF v_refusal_reason IS NULL THEN
        SELECT limit_value, enabled INTO v_blimit, v_benabled
          FROM resolution.work_request_budget_effective_limit(v_lineage.root_request_id)
         WHERE dimension = 'max_simultaneous_descendants';
        IF FOUND AND v_benabled THEN
            SELECT count(*) INTO v_count
              FROM resolution.work_request_admission_active() a
              JOIN resolution.work_request_lineage l ON l.request_id = a.request_id
             WHERE l.root_request_id = v_lineage.root_request_id
               AND a.request_id <> v_lineage.root_request_id;
            IF v_count >= v_blimit THEN
                v_refusal_reason := 'budget_exhausted:max_simultaneous_descendants';
            END IF;
        END IF;
    END IF;

    IF v_refusal_reason IS NOT NULL THEN
        INSERT INTO resolution.work_request_budget_ledger
            (root_request_id, request_id, kind, allowed, reason, evidence, actor)
        VALUES
            (v_lineage.root_request_id, v_request_id, 'refusal', false,
             v_refusal_reason,
             jsonb_build_object('role', p_role), p_role);
        RETURN;
    END IF;

    SELECT ac.allowed, ac.denied_dimension, ac.denied_key,
           ac.limit_value, ac.active_count, ac.reason, ac.event_id
      INTO v_allowed, v_denied_dimension, v_denied_key,
           v_limit, v_active, v_reason, v_event
      FROM resolution.work_request_admission_check(p_role, v_request_id) ac;
    IF NOT COALESCE(v_allowed, false) THEN
        RETURN;
    END IF;

    v_lease_expires_at := now() + make_interval(secs => p_lease_seconds);

    INSERT INTO resolution.work_request_claim
        (request_id, role, state, prior_business_status, lease_expires_at)
    VALUES
        (v_request_id, p_role, 'ACTIVE', v_prior_status, v_lease_expires_at)
    RETURNING id INTO v_claim_id;

    UPDATE resolution.work_request
       SET business_status = 'DISPATCHED',
           updated_at = now()
     WHERE id = v_request_id;

    RETURN QUERY
    SELECT v_claim_id,
           wr.id,
           p_role,
           wr.title,
           wr.description,
           resolution.work_request_dispatch_context(wr),
           wr.constraints,
           wr.request_kind,
           v_prior_status,
           v_lease_expires_at
      FROM resolution.work_request wr
     WHERE wr.id = v_request_id;
END;
$$;

DO $$
BEGIN
    IF to_regclass('resolution.migration_ledger') IS NOT NULL THEN
        INSERT INTO resolution.migration_ledger
            (schema_name, migration_label, description, applied_by)
        VALUES
            ('sql', 'V243__workrequest_assistance_resume',
             'Opt-in blocking assistance and revision-aware dispatch.',
             current_user)
        ON CONFLICT (schema_name, migration_label) DO NOTHING;
    END IF;
END $$;

COMMIT;
