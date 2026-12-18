-- V239 — Recursive execution budgets and cycle protection (Campaign 6).
--
-- Source: collaborative WorkRequests campaign plan, Campaign 6, model
-- ratified with owner amendments (architect record
-- 432157cc-cc7d-498e-8835-064fc38bcaba; scoped WorkRequest
-- ca2f8fc7-c9e0-4517-bd59-2938430ec286).
--
-- In the resolution schema only:
--   * immutable lineage (resolution.work_request_lineage) with one
--     caused_followup parent per request and a stable root;
--   * configurable budget limits (resolution.work_request_budget_limit),
--     read per check, with 0 = zero usage allowed and enabled=false to
--     disable a dimension;
--   * per-root budget state, append-only ledger + extension, holds, and a
--     status view;
--   * atomic per-root check/debit under a transaction advisory lock;
--   * execution debit at the launch receipt (work_request_claim_bind_job);
--   * refused follow-ups held visibly and released through the normal
--     checks by an authorized extension.
--
-- Additive and idempotent. No DROP, TRUNCATE, or DELETE of data. No Conduit
-- path changes. No change to existing retry/dead-letter tables.

BEGIN;

-- 1. Configuration ----------------------------------------------------------

CREATE TABLE IF NOT EXISTS resolution.work_request_budget_limit (
    dimension   text        PRIMARY KEY CHECK (dimension IN (
                    'max_children_per_request', 'max_depth',
                    'max_total_requests', 'max_harness_executions',
                    'max_simultaneous_descendants', 'max_repeated_question',
                    'max_lifetime_seconds', 'max_inference_spend_usd')),
    max_value   numeric     NOT NULL CHECK (max_value >= 0),
    enabled     boolean     NOT NULL DEFAULT true,
    updated_by  text,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE resolution.work_request_budget_limit IS
    'Initial configurable recursive-budget limits; 0 = zero usage allowed, enabled=false disables the dimension. Read per check.';

INSERT INTO resolution.work_request_budget_limit
    (dimension, max_value, enabled, updated_by)
VALUES
    ('max_children_per_request', 3, true, 'migration:V239'),
    ('max_depth', 4, true, 'migration:V239'),
    ('max_total_requests', 25, true, 'migration:V239'),
    ('max_harness_executions', 12, true, 'migration:V239'),
    ('max_simultaneous_descendants', 3, true, 'migration:V239'),
    ('max_repeated_question', 1, true, 'migration:V239'),
    ('max_lifetime_seconds', 86400, true, 'migration:V239'),
    ('max_inference_spend_usd', 0, false, 'migration:V239')
ON CONFLICT (dimension) DO NOTHING;

-- 2. Immutable lineage ------------------------------------------------------

CREATE TABLE IF NOT EXISTS resolution.work_request_lineage (
    request_id             uuid        PRIMARY KEY
                                       REFERENCES resolution.work_request (id) ON DELETE CASCADE,
    root_request_id        uuid        NOT NULL
                                       REFERENCES resolution.work_request (id) ON DELETE CASCADE,
    parent_request_id      uuid        NULL
                                       REFERENCES resolution.work_request (id) ON DELETE CASCADE,
    depth                  integer     NOT NULL DEFAULT 0 CHECK (depth >= 0),
    question_fingerprint   text        NOT NULL DEFAULT '',
    assigned_at            timestamptz NOT NULL DEFAULT now(),
    CHECK (root_request_id = request_id OR parent_request_id IS NOT NULL),
    CHECK (parent_request_id IS NULL OR parent_request_id <> request_id),
    CHECK (depth = 0 OR parent_request_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_work_request_lineage_root
    ON resolution.work_request_lineage (root_request_id);
CREATE INDEX IF NOT EXISTS idx_work_request_lineage_parent
    ON resolution.work_request_lineage (parent_request_id);

CREATE OR REPLACE FUNCTION resolution.forbid_work_request_lineage_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'work_request_lineage is immutable: % refused', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_work_request_lineage_immutable
    ON resolution.work_request_lineage;
CREATE TRIGGER trg_work_request_lineage_immutable
    BEFORE UPDATE OR DELETE ON resolution.work_request_lineage
    FOR EACH ROW
    EXECUTE FUNCTION resolution.forbid_work_request_lineage_mutation();

-- One immutable caused_followup parent per child.
CREATE UNIQUE INDEX IF NOT EXISTS uq_work_request_edge_caused_child
    ON resolution.work_request_edge (child_work_request_id)
    WHERE edge_type = 'caused_followup'
      AND valid_until = 'infinity'::timestamptz;

-- 3. Budget state, ledger, extension, holds ---------------------------------

CREATE TABLE IF NOT EXISTS resolution.work_request_budget (
    root_request_id uuid        PRIMARY KEY
                                 REFERENCES resolution.work_request (id) ON DELETE CASCADE,
    policy          text        NOT NULL DEFAULT 'default',
    created_at      timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz NULL
);

CREATE TABLE IF NOT EXISTS resolution.work_request_budget_ledger (
    id                    uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    root_request_id       uuid        NOT NULL
                                      REFERENCES resolution.work_request (id) ON DELETE CASCADE,
    request_id            uuid        NULL
                                      REFERENCES resolution.work_request (id) ON DELETE SET NULL,
    claim_id              uuid        NULL,
    hold_id               uuid        NULL,
    kind                  text        NOT NULL CHECK (kind IN (
                              'generated_request', 'harness_execution',
                              'inference_spend', 'refusal', 'hold_release')),
    amount                numeric     NOT NULL DEFAULT 0,
    unit                  text        NULL,
    allowed               boolean     NOT NULL DEFAULT true,
    reason                text        NULL,
    evidence              jsonb       NOT NULL DEFAULT '{}'::jsonb,
    question_fingerprint  text        NULL,
    actor                 text        NULL,
    created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_work_request_budget_ledger_root
    ON resolution.work_request_budget_ledger (root_request_id, kind, created_at);
CREATE INDEX IF NOT EXISTS idx_work_request_budget_ledger_request
    ON resolution.work_request_budget_ledger (request_id);
-- Exactly one execution debit per bound claim (launch receipt).
CREATE UNIQUE INDEX IF NOT EXISTS uq_work_request_budget_exec_claim
    ON resolution.work_request_budget_ledger (claim_id)
    WHERE kind = 'harness_execution' AND allowed AND claim_id IS NOT NULL;

CREATE OR REPLACE FUNCTION resolution.forbid_work_request_budget_ledger_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'work_request_budget_ledger is append-only: % refused', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_work_request_budget_ledger_append_only
    ON resolution.work_request_budget_ledger;
CREATE TRIGGER trg_work_request_budget_ledger_append_only
    BEFORE UPDATE OR DELETE ON resolution.work_request_budget_ledger
    FOR EACH ROW
    EXECUTE FUNCTION resolution.forbid_work_request_budget_ledger_mutation();

CREATE TABLE IF NOT EXISTS resolution.work_request_budget_extension (
    id                               uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    root_request_id                  uuid        NOT NULL
                                                 REFERENCES resolution.work_request (id) ON DELETE CASCADE,
    added_children                   numeric     NOT NULL DEFAULT 0 CHECK (added_children >= 0),
    added_depth                      numeric     NOT NULL DEFAULT 0 CHECK (added_depth >= 0),
    added_total_requests             numeric     NOT NULL DEFAULT 0 CHECK (added_total_requests >= 0),
    added_harness_executions         numeric     NOT NULL DEFAULT 0 CHECK (added_harness_executions >= 0),
    added_simultaneous_descendants   numeric     NOT NULL DEFAULT 0 CHECK (added_simultaneous_descendants >= 0),
    added_repeated_question          numeric     NOT NULL DEFAULT 0 CHECK (added_repeated_question >= 0),
    added_lifetime_seconds           numeric     NOT NULL DEFAULT 0 CHECK (added_lifetime_seconds >= 0),
    added_inference_spend_usd        numeric     NOT NULL DEFAULT 0 CHECK (added_inference_spend_usd >= 0),
    authorized_by                    text        NOT NULL,
    authority_basis                  text        NOT NULL,
    rationale                        text        NOT NULL,
    idempotency_key                  text        NOT NULL,
    fingerprint                      text        NOT NULL,
    created_at                       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (root_request_id, idempotency_key)
);

CREATE OR REPLACE FUNCTION resolution.forbid_work_request_budget_extension_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'work_request_budget_extension is append-only: % refused', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_work_request_budget_extension_append_only
    ON resolution.work_request_budget_extension;
CREATE TRIGGER trg_work_request_budget_extension_append_only
    BEFORE UPDATE OR DELETE ON resolution.work_request_budget_extension
    FOR EACH ROW
    EXECUTE FUNCTION resolution.forbid_work_request_budget_extension_mutation();

CREATE TABLE IF NOT EXISTS resolution.work_request_budget_hold (
    id                    uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    root_request_id       uuid        NOT NULL
                                      REFERENCES resolution.work_request (id) ON DELETE CASCADE,
    source_outcome_id     uuid        NULL,
    source_request_id     uuid        NULL,
    requested_role        text        NOT NULL,
    title                 text        NOT NULL,
    description           text        NOT NULL,
    payload               jsonb       NOT NULL DEFAULT '{}'::jsonb,
    state                 text        NOT NULL DEFAULT 'waiting'
                                      CHECK (state IN ('waiting', 'cycle_blocked',
                                                       'released', 'cancelled')),
    reason                text        NULL,
    attempt_count         integer     NOT NULL DEFAULT 0,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    released_request_id   uuid        NULL
);

CREATE INDEX IF NOT EXISTS idx_work_request_budget_hold_root_state
    ON resolution.work_request_budget_hold (root_request_id, state, created_at, id);

-- 4. Helpers ---------------------------------------------------------------

CREATE OR REPLACE FUNCTION resolution.work_request_budget_root_lock(p_root_request_id uuid)
RETURNS void
LANGUAGE plpgsql
AS $$
BEGIN
    IF p_root_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_budget_root_lock: invalid_root';
    END IF;
    PERFORM pg_advisory_xact_lock(
        hashtext('work_request_budget:' || p_root_request_id::text)
    );
END;
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_question_fingerprint(
    p_context jsonb,
    p_title text DEFAULT NULL,
    p_description text DEFAULT NULL
)
RETURNS text
LANGUAGE plpgsql
IMMUTABLE
AS $$
DECLARE
    v_key text;
    v_text text;
    v_norm text;
BEGIN
    v_key := lower(btrim(COALESCE(p_context->>'question_key', '')));
    IF v_key <> '' THEN
        RETURN 'key:' || v_key;
    END IF;
    v_text := COALESCE(
        NULLIF(btrim(COALESCE(p_context->>'objective', '')), ''),
        NULLIF(btrim(COALESCE(p_description, '')), ''),
        NULLIF(btrim(COALESCE(p_title, '')), ''),
        ''
    );
    v_norm := lower(v_text);
    v_norm := regexp_replace(v_norm, '[^a-z0-9 ]+', ' ', 'g');
    v_norm := regexp_replace(v_norm, '\s+', ' ', 'g');
    v_norm := btrim(v_norm);
    RETURN 'text:' || md5(v_norm);
END;
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_lineage_ensure(
    p_request_id uuid
)
RETURNS TABLE (
    root_request_id uuid,
    parent_request_id uuid,
    depth integer,
    question_fingerprint text
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_request resolution.work_request%ROWTYPE;
    v_current uuid;
    v_parent uuid;
    v_parent_count integer;
    v_direct_parent uuid;
    v_depth integer := 0;
    v_visited uuid[] := ARRAY[]::uuid[];
    v_fp text;
    v_row resolution.work_request_lineage%ROWTYPE;
    v_parent_root uuid;
BEGIN
    IF p_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_lineage_ensure: request_not_found';
    END IF;

    SELECT * INTO v_row
      FROM resolution.work_request_lineage
     WHERE request_id = p_request_id;
    IF FOUND THEN
        RETURN QUERY SELECT v_row.root_request_id, v_row.parent_request_id,
                            v_row.depth, v_row.question_fingerprint;
        RETURN;
    END IF;

    SELECT * INTO v_request
      FROM resolution.work_request
     WHERE id = p_request_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_lineage_ensure: request_not_found';
    END IF;

    v_current := p_request_id;
    v_direct_parent := NULL;
    LOOP
        SELECT count(*), (array_agg(e.parent_work_request_id))[1]
          INTO v_parent_count, v_parent
          FROM resolution.work_request_edge e
         WHERE e.child_work_request_id = v_current
           AND e.edge_type = 'caused_followup'
           AND e.valid_until = 'infinity'::timestamptz;
        IF v_parent_count > 1 THEN
            RAISE EXCEPTION 'work_request_lineage_ensure: ambiguous_parentage';
        END IF;
        IF v_parent_count = 0 THEN
            EXIT;
        END IF;
        IF v_parent = ANY(v_visited) OR v_parent = v_current THEN
            RAISE EXCEPTION 'work_request_lineage_ensure: lineage_cycle';
        END IF;
        IF v_direct_parent IS NULL THEN
            v_direct_parent := v_parent;
        END IF;
        v_visited := array_append(v_visited, v_current);
        v_current := v_parent;
        v_depth := v_depth + 1;
    END LOOP;

    -- If the immediate parent already has an immutable lineage root, the
    -- computed root must agree with it.
    IF v_direct_parent IS NOT NULL THEN
        SELECT l.root_request_id INTO v_parent_root
          FROM resolution.work_request_lineage l
         WHERE l.request_id = v_direct_parent;
        IF FOUND AND v_parent_root <> v_current THEN
            RAISE EXCEPTION 'work_request_lineage_ensure: lineage_conflict';
        END IF;
    END IF;

    IF v_depth = 0 THEN
        v_fp := resolution.work_request_question_fingerprint(
            v_request.context, v_request.title, v_request.description
        );
    ELSE
        -- Inherit an explicit question_key when one exists on the lineage;
        -- otherwise fingerprint the request's own objective/title.
        v_fp := resolution.work_request_question_fingerprint(
            v_request.context, v_request.title, v_request.description
        );
        IF v_request.context ? 'question_key' THEN
            NULL;
        END IF;
    END IF;

    INSERT INTO resolution.work_request_lineage
        (request_id, root_request_id, parent_request_id, depth,
         question_fingerprint)
    VALUES
        (p_request_id, v_current, v_direct_parent, v_depth, v_fp)
    ON CONFLICT (request_id) DO NOTHING;

    SELECT * INTO v_row
      FROM resolution.work_request_lineage
     WHERE request_id = p_request_id;
    RETURN QUERY SELECT v_row.root_request_id, v_row.parent_request_id,
                        v_row.depth, v_row.question_fingerprint;
END;
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_resolve_root(p_request_id uuid)
RETURNS uuid
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    v_root uuid;
    v_current uuid;
    v_parent uuid;
    v_parent_count integer;
    v_visited uuid[] := ARRAY[]::uuid[];
BEGIN
    IF p_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_resolve_root: request_not_found';
    END IF;
    SELECT l.root_request_id INTO v_root
      FROM resolution.work_request_lineage l
     WHERE l.request_id = p_request_id;
    IF FOUND THEN
        RETURN v_root;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_request_id) THEN
        RAISE EXCEPTION 'work_request_resolve_root: request_not_found';
    END IF;
    v_current := p_request_id;
    LOOP
        SELECT count(*), (array_agg(e.parent_work_request_id))[1]
          INTO v_parent_count, v_parent
          FROM resolution.work_request_edge e
         WHERE e.child_work_request_id = v_current
           AND e.edge_type = 'caused_followup'
           AND e.valid_until = 'infinity'::timestamptz;
        IF v_parent_count > 1 THEN
            RAISE EXCEPTION 'work_request_resolve_root: ambiguous_parentage';
        END IF;
        IF v_parent_count = 0 THEN
            RETURN v_current;
        END IF;
        IF v_parent = ANY(v_visited) OR v_parent = v_current THEN
            RAISE EXCEPTION 'work_request_resolve_root: lineage_cycle';
        END IF;
        v_visited := array_append(v_visited, v_current);
        v_current := v_parent;
    END LOOP;
END;
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_budget_effective_limit(
    p_root_request_id uuid
)
RETURNS TABLE (
    dimension   text,
    limit_value numeric,
    enabled     boolean
)
LANGUAGE sql
STABLE
AS $$
    WITH ext AS (
        SELECT COALESCE(sum(added_children), 0) AS a_children,
               COALESCE(sum(added_depth), 0) AS a_depth,
               COALESCE(sum(added_total_requests), 0) AS a_total,
               COALESCE(sum(added_harness_executions), 0) AS a_exec,
               COALESCE(sum(added_simultaneous_descendants), 0) AS a_sim,
               COALESCE(sum(added_repeated_question), 0) AS a_rep,
               COALESCE(sum(added_lifetime_seconds), 0) AS a_life,
               COALESCE(sum(added_inference_spend_usd), 0) AS a_spend
          FROM resolution.work_request_budget_extension
         WHERE root_request_id = p_root_request_id
    )
    SELECT 'max_children_per_request', l.max_value + ext.a_children, l.enabled
      FROM resolution.work_request_budget_limit l, ext
     WHERE l.dimension = 'max_children_per_request'
    UNION ALL
    SELECT 'max_depth', l.max_value + ext.a_depth, l.enabled
      FROM resolution.work_request_budget_limit l, ext
     WHERE l.dimension = 'max_depth'
    UNION ALL
    SELECT 'max_total_requests', l.max_value + ext.a_total, l.enabled
      FROM resolution.work_request_budget_limit l, ext
     WHERE l.dimension = 'max_total_requests'
    UNION ALL
    SELECT 'max_harness_executions', l.max_value + ext.a_exec, l.enabled
      FROM resolution.work_request_budget_limit l, ext
     WHERE l.dimension = 'max_harness_executions'
    UNION ALL
    SELECT 'max_simultaneous_descendants', l.max_value + ext.a_sim, l.enabled
      FROM resolution.work_request_budget_limit l, ext
     WHERE l.dimension = 'max_simultaneous_descendants'
    UNION ALL
    SELECT 'max_repeated_question', l.max_value + ext.a_rep, l.enabled
      FROM resolution.work_request_budget_limit l, ext
     WHERE l.dimension = 'max_repeated_question'
    UNION ALL
    SELECT 'max_lifetime_seconds', l.max_value + ext.a_life, l.enabled
      FROM resolution.work_request_budget_limit l, ext
     WHERE l.dimension = 'max_lifetime_seconds'
    UNION ALL
    SELECT 'max_inference_spend_usd', l.max_value + ext.a_spend, l.enabled
      FROM resolution.work_request_budget_limit l, ext
     WHERE l.dimension = 'max_inference_spend_usd';
$$;

CREATE OR REPLACE FUNCTION resolution.work_request_budget_ensure(p_root_request_id uuid)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    v_life numeric;
    v_life_enabled boolean;
    v_expires timestamptz;
    v_req resolution.work_request%ROWTYPE;
    v_fp text;
BEGIN
    IF p_root_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_budget_ensure: invalid_root';
    END IF;

    SELECT * INTO v_req
      FROM resolution.work_request
     WHERE id = p_root_request_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_budget_ensure: request_not_found';
    END IF;

    v_fp := resolution.work_request_question_fingerprint(
        v_req.context, v_req.title, v_req.description
    );
    INSERT INTO resolution.work_request_lineage
        (request_id, root_request_id, parent_request_id, depth,
         question_fingerprint)
    VALUES
        (p_root_request_id, p_root_request_id, NULL, 0, v_fp)
    ON CONFLICT (request_id) DO NOTHING;

    SELECT limit_value, enabled
      INTO v_life, v_life_enabled
      FROM resolution.work_request_budget_effective_limit(p_root_request_id)
     WHERE dimension = 'max_lifetime_seconds';
    IF FOUND AND COALESCE(v_life_enabled, false) THEN
        v_expires := now() + make_interval(secs => v_life);
    ELSE
        v_expires := NULL;
    END IF;

    INSERT INTO resolution.work_request_budget
        (root_request_id, policy, created_at, expires_at)
    VALUES
        (p_root_request_id, 'default', now(), v_expires)
    ON CONFLICT (root_request_id) DO NOTHING;
END;
$$;

-- 5. Outcome spend recording (never blocks the outcome) ---------------------

CREATE OR REPLACE FUNCTION resolution.work_request_outcome_record(
    p_request_id uuid,
    p_claim_id uuid,
    p_harness_job_id text,
    p_role text,
    p_outcome_type text,
    p_summary text,
    p_evidence jsonb,
    p_suggested_role text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_claim resolution.work_request_claim%ROWTYPE;
    v_outcome_id uuid;
    v_suggested_role text;
    v_prior_status text;
    v_lineage resolution.work_request_lineage%ROWTYPE;
    v_root uuid;
    v_cost_text text;
    v_cost numeric := 0;
BEGIN
    IF p_claim_id IS NULL OR p_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_outcome_record: claim_not_found';
    END IF;

    -- Lock order: resolve root read-only, take the root advisory lock, then
    -- lock the claim row.
    SELECT * INTO v_claim
      FROM resolution.work_request_claim
     WHERE id = p_claim_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_outcome_record: claim_not_found';
    END IF;
    v_root := resolution.work_request_resolve_root(v_claim.request_id);
    PERFORM resolution.work_request_budget_root_lock(v_root);
    SELECT * INTO v_claim
      FROM resolution.work_request_claim
     WHERE id = p_claim_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_outcome_record: claim_not_found';
    END IF;
    IF v_claim.request_id <> p_request_id THEN
        RAISE EXCEPTION 'work_request_outcome_record: request_mismatch';
    END IF;
    IF v_claim.state <> 'ACTIVE' THEN
        RAISE EXCEPTION 'work_request_outcome_record: claim_not_active';
    END IF;
    IF v_claim.lease_expires_at <= now() THEN
        RAISE EXCEPTION 'work_request_outcome_record: claim_expired';
    END IF;
    IF p_harness_job_id IS NULL
       OR v_claim.harness_job_id IS NULL
       OR v_claim.harness_job_id <> p_harness_job_id THEN
        RAISE EXCEPTION 'work_request_outcome_record: job_mismatch';
    END IF;
    IF p_role IS NULL OR v_claim.role <> p_role THEN
        RAISE EXCEPTION 'work_request_outcome_record: role_mismatch';
    END IF;
    IF NOT EXISTS (
        SELECT 1
          FROM resolution.request_role_eligibility e
         WHERE e.request_id = v_claim.request_id
           AND e.role = p_role
    ) THEN
        RAISE EXCEPTION 'work_request_outcome_record: role_not_eligible';
    END IF;
    IF p_outcome_type IS NULL OR NOT EXISTS (
        SELECT 1
          FROM resolution.work_request_outcome_type t
         WHERE t.outcome_type = p_outcome_type
    ) THEN
        RAISE EXCEPTION 'work_request_outcome_record: unknown_outcome_type';
    END IF;
    IF p_summary IS NULL OR btrim(p_summary) = '' THEN
        RAISE EXCEPTION 'work_request_outcome_record: invalid_summary';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM resolution.work_request_outcome o
         WHERE o.claim_id = p_claim_id
    ) THEN
        RAISE EXCEPTION 'work_request_outcome_record: outcome_exists';
    END IF;

    v_suggested_role := NULLIF(btrim(COALESCE(p_suggested_role, '')), '');

    INSERT INTO resolution.work_request_outcome
        (request_id, claim_id, harness_job_id, role, outcome_type,
         summary, evidence, suggested_role)
    VALUES
        (p_request_id, p_claim_id, p_harness_job_id, p_role, p_outcome_type,
         btrim(p_summary), COALESCE(p_evidence, '{}'::jsonb), v_suggested_role)
    RETURNING id INTO v_outcome_id;

    IF p_outcome_type = 'completed' THEN
        UPDATE resolution.work_request_claim
           SET state = 'COMPLETED',
               released_at = now(),
               release_reason = NULL
         WHERE id = p_claim_id;
        UPDATE resolution.work_request
           SET business_status = 'COMPLETED',
               consumed_at = now(),
               updated_at = now()
         WHERE id = p_request_id;
    ELSE
        v_prior_status := COALESCE(
            NULLIF(btrim(v_claim.prior_business_status), ''), 'APPROVED'
        );
        UPDATE resolution.work_request_claim
           SET state = 'RELEASED',
               released_at = now(),
               release_reason = CASE
                   WHEN p_outcome_type = 'blocked' THEN 'outcome_blocked'
                   ELSE 'outcome_failed'
               END
         WHERE id = p_claim_id;
        UPDATE resolution.work_request
           SET business_status = v_prior_status,
               updated_at = now()
         WHERE id = p_request_id
           AND consumed_at IS NULL;
    END IF;

    -- Inference spend is recorded against the root budget; this never blocks
    -- the outcome. A malformed cost value is treated as zero.
    SELECT root_request_id, parent_request_id, depth, question_fingerprint
      INTO v_lineage.root_request_id, v_lineage.parent_request_id,
           v_lineage.depth, v_lineage.question_fingerprint
      FROM resolution.work_request_lineage_ensure(p_request_id);
    PERFORM resolution.work_request_budget_root_lock(v_lineage.root_request_id);
    PERFORM resolution.work_request_budget_ensure(v_lineage.root_request_id);
    v_cost_text := COALESCE(
        NULLIF(COALESCE(p_evidence, '{}'::jsonb)->>'cost_usd', ''),
        NULLIF(COALESCE(p_evidence, '{}'::jsonb)->>'cost', '')
    );
    IF v_cost_text ~ '^[0-9]+(\.[0-9]+)?$' THEN
        v_cost := v_cost_text::numeric;
    END IF;
    IF v_cost > 0 THEN
        INSERT INTO resolution.work_request_budget_ledger
            (root_request_id, request_id, claim_id, kind, amount, unit,
             allowed, reason, evidence, actor)
        VALUES
            (v_lineage.root_request_id, p_request_id, p_claim_id,
             'inference_spend', v_cost, 'usd', true, 'outcome_cost',
             jsonb_build_object('outcome_id', v_outcome_id, 'cost', v_cost),
             p_role);
    END IF;

    RETURN v_outcome_id;
END;
$$;

-- 6. Follow-up creation with budget checks and holds ------------------------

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
    IF NOT FOUND OR v_source.business_status <> 'COMPLETED' OR v_source.consumed_at IS NULL THEN
        RAISE EXCEPTION 'work_request_followup_create: source_not_settled';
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
    IF v_source_key IS NOT NULL THEN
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

-- 7. Edge record with cycle + parentage protection --------------------------

CREATE OR REPLACE FUNCTION resolution.work_request_edge_record(
    p_parent_work_request_id uuid,
    p_child_work_request_id uuid,
    p_edge_type text,
    p_metadata jsonb,
    p_source_implementation text,
    p_runtime_route text,
    p_source_identity text,
    p_idempotency_key text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_id uuid;
    v_evidence jsonb;
    v_existing_parent uuid;
    v_parent_lineage resolution.work_request_lineage%ROWTYPE;
    v_child_lineage resolution.work_request_lineage%ROWTYPE;
    v_child_has_lineage boolean := false;
    v_current uuid;
    v_parent uuid;
    v_parent_count integer;
    v_cycles integer := 0;
    v_root uuid;
BEGIN
    IF p_source_implementation IS NULL OR btrim(p_source_implementation) = ''
       OR p_runtime_route IS NULL OR btrim(p_runtime_route) = ''
       OR p_source_identity IS NULL OR btrim(p_source_identity) = ''
       OR p_idempotency_key IS NULL OR btrim(p_idempotency_key) = '' THEN
        RAISE EXCEPTION 'work_request_edge_record: invalid_provenance';
    END IF;
    IF p_parent_work_request_id IS NULL OR p_child_work_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_edge_record: request_not_found';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_parent_work_request_id)
       OR NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_child_work_request_id) THEN
        RAISE EXCEPTION 'work_request_edge_record: request_not_found';
    END IF;
    IF p_parent_work_request_id = p_child_work_request_id THEN
        RAISE EXCEPTION 'work_request_edge_record: self_edge_refused';
    END IF;
    IF p_edge_type NOT IN (
        'caused_followup', 'blocked_by', 'refines', 'verifies', 'supersedes'
    ) THEN
        RAISE EXCEPTION 'work_request_edge_record: edge_type_not_allowed';
    END IF;

    IF p_edge_type = 'refines' THEN
        IF p_metadata IS NULL
           OR NULLIF(btrim(COALESCE(p_metadata->>'subject_revision_id', '')), '') IS NULL
           OR NULLIF(btrim(COALESCE(p_metadata->>'result_revision_id', '')), '') IS NULL
           OR NULLIF(btrim(COALESCE(p_metadata->>'decision_receipt_id', '')), '') IS NULL THEN
            RAISE EXCEPTION 'work_request_edge_record: refines_metadata_incomplete';
        END IF;
    END IF;
    IF p_edge_type = 'verifies' THEN
        IF p_metadata IS NULL
           OR NULLIF(btrim(COALESCE(p_metadata->>'verified_revision_id', '')), '') IS NULL THEN
            RAISE EXCEPTION 'work_request_edge_record: verifies_metadata_incomplete';
        END IF;
        v_evidence := p_metadata->'evidence_refs';
        IF v_evidence IS NULL
           OR (jsonb_typeof(v_evidence) = 'array' AND jsonb_array_length(v_evidence) = 0)
           OR (jsonb_typeof(v_evidence) = 'object'
               AND (SELECT count(*) FROM jsonb_object_keys(v_evidence)) = 0) THEN
            RAISE EXCEPTION 'work_request_edge_record: verifies_evidence_required';
        END IF;
    END IF;

    IF p_edge_type = 'caused_followup' THEN
        -- Serialize lineage/parentage changes per root before any lineage
        -- insert or edge row lock.
        v_root := resolution.work_request_resolve_root(p_parent_work_request_id);
        PERFORM resolution.work_request_budget_root_lock(v_root);
        -- Directed cycle check runs first so a cycle is reported as such:
        -- parent must not already be a descendant of child.
        v_current := p_parent_work_request_id;
        LOOP
            SELECT count(*), (array_agg(e.parent_work_request_id))[1]
              INTO v_parent_count, v_parent
              FROM resolution.work_request_edge e
             WHERE e.child_work_request_id = v_current
               AND e.edge_type = 'caused_followup'
               AND e.valid_until = 'infinity'::timestamptz;
            IF v_parent_count = 0 THEN
                EXIT;
            END IF;
            IF v_parent = p_child_work_request_id THEN
                RAISE EXCEPTION 'work_request_edge_record: cycle_detected';
            END IF;
            v_cycles := v_cycles + 1;
            IF v_cycles > 1000 THEN
                RAISE EXCEPTION 'work_request_edge_record: cycle_detected';
            END IF;
            v_current := v_parent;
        END LOOP;

        -- One immutable parent per child: a second or different active
        -- caused_followup parent is refused.
        SELECT e.parent_work_request_id INTO v_existing_parent
          FROM resolution.work_request_edge e
         WHERE e.child_work_request_id = p_child_work_request_id
           AND e.edge_type = 'caused_followup'
           AND e.valid_until = 'infinity'::timestamptz
         LIMIT 1;
        IF v_existing_parent IS NOT NULL
           AND v_existing_parent <> p_parent_work_request_id THEN
            RAISE EXCEPTION 'work_request_edge_record: parentage_conflict';
        END IF;

        SELECT * INTO v_child_lineage
          FROM resolution.work_request_lineage
         WHERE request_id = p_child_work_request_id;
        IF FOUND THEN
            v_child_has_lineage := true;
            IF v_child_lineage.parent_request_id IS NOT NULL
               AND v_child_lineage.parent_request_id <> p_parent_work_request_id THEN
                RAISE EXCEPTION 'work_request_edge_record: parentage_conflict';
            END IF;
            IF v_child_lineage.parent_request_id IS NULL THEN
                -- Child already has an immutable root assignment; reparenting
                -- would move its budget scope.
                RAISE EXCEPTION 'work_request_edge_record: parentage_conflict';
            END IF;
        END IF;

        -- Directed cycle check: parent must not already be a descendant of
        -- child over caused_followup edges.
        v_current := p_parent_work_request_id;
        LOOP
            SELECT count(*), (array_agg(e.parent_work_request_id))[1]
              INTO v_parent_count, v_parent
              FROM resolution.work_request_edge e
             WHERE e.child_work_request_id = v_current
               AND e.edge_type = 'caused_followup'
               AND e.valid_until = 'infinity'::timestamptz;
            IF v_parent_count = 0 THEN
                EXIT;
            END IF;
            IF v_parent = p_child_work_request_id THEN
                RAISE EXCEPTION 'work_request_edge_record: cycle_detected';
            END IF;
            v_cycles := v_cycles + 1;
            IF v_cycles > 1000 THEN
                RAISE EXCEPTION 'work_request_edge_record: cycle_detected';
            END IF;
            v_current := v_parent;
        END LOOP;

        SELECT root_request_id, parent_request_id, depth, question_fingerprint
          INTO v_parent_lineage.root_request_id, v_parent_lineage.parent_request_id,
               v_parent_lineage.depth, v_parent_lineage.question_fingerprint
          FROM resolution.work_request_lineage_ensure(p_parent_work_request_id);
    END IF;

    INSERT INTO resolution.work_request_edge
        (parent_work_request_id, child_work_request_id, edge_type, metadata)
    VALUES
        (p_parent_work_request_id, p_child_work_request_id, p_edge_type,
         COALESCE(p_metadata, '{}'::jsonb))
    ON CONFLICT (parent_work_request_id, child_work_request_id, edge_type)
        WHERE valid_until = 'infinity'::timestamptz
    DO NOTHING
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        SELECT id INTO v_id
          FROM resolution.work_request_edge
         WHERE parent_work_request_id = p_parent_work_request_id
           AND child_work_request_id = p_child_work_request_id
           AND edge_type = p_edge_type
           AND valid_until = 'infinity'::timestamptz;
    END IF;

    IF p_edge_type = 'caused_followup' AND NOT v_child_has_lineage THEN
        INSERT INTO resolution.work_request_lineage
            (request_id, root_request_id, parent_request_id, depth,
             question_fingerprint)
        SELECT p_child_work_request_id,
               v_parent_lineage.root_request_id,
               p_parent_work_request_id,
               v_parent_lineage.depth + 1,
               resolution.work_request_question_fingerprint(
                   wr.context, wr.title, wr.description
               )
          FROM resolution.work_request wr
         WHERE wr.id = p_child_work_request_id
        ON CONFLICT (request_id) DO NOTHING;
    END IF;

    RETURN v_id;
END;
$$;

-- 8. Admission-aware claim_next + budget reservation ------------------------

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
           wr.context,
           wr.constraints,
           wr.request_kind,
           v_prior_status,
           v_lease_expires_at
      FROM resolution.work_request wr
     WHERE wr.id = v_request_id;
END;
$$;

-- 9. Launch receipt: execution debit at bind ---------------------------------

CREATE OR REPLACE FUNCTION resolution.work_request_claim_bind_job(
    p_claim_id uuid,
    p_harness_job_id text,
    p_role text
)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    v_claim resolution.work_request_claim%ROWTYPE;
    v_lineage resolution.work_request_lineage%ROWTYPE;
    v_root uuid;
BEGIN
    IF p_claim_id IS NULL THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_not_found';
    END IF;
    IF p_harness_job_id IS NULL OR btrim(p_harness_job_id) = '' THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: invalid_job_id';
    END IF;

    -- Lock order: resolve root read-only, take the root advisory lock, then
    -- lock the claim row.
    SELECT * INTO v_claim
      FROM resolution.work_request_claim
     WHERE id = p_claim_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_not_found';
    END IF;
    v_root := resolution.work_request_resolve_root(v_claim.request_id);
    PERFORM resolution.work_request_budget_root_lock(v_root);
    SELECT * INTO v_claim
      FROM resolution.work_request_claim
     WHERE id = p_claim_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_not_found';
    END IF;
    IF v_claim.state <> 'ACTIVE' THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_not_active';
    END IF;
    IF v_claim.lease_expires_at <= now() THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_expired';
    END IF;
    IF p_role IS NULL OR v_claim.role <> p_role THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: role_mismatch';
    END IF;
    IF NOT EXISTS (
        SELECT 1
          FROM resolution.request_role_eligibility e
         WHERE e.request_id = v_claim.request_id
           AND e.role = p_role
    ) THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: role_not_eligible';
    END IF;
    IF v_claim.harness_job_id IS NOT NULL THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: claim_already_bound';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM resolution.work_request_claim c
         WHERE c.harness_job_id = p_harness_job_id
    ) THEN
        RAISE EXCEPTION 'work_request_claim_bind_job: job_already_bound';
    END IF;

    -- The successful bind is the launch receipt: exactly one execution
    -- debit is recorded here, under the root lock, and a bound claim is
    -- never refunded, so a retry is a new claim + new bind (one new debit).
    SELECT root_request_id, parent_request_id, depth, question_fingerprint
      INTO v_lineage.root_request_id, v_lineage.parent_request_id,
           v_lineage.depth, v_lineage.question_fingerprint
      FROM resolution.work_request_lineage_ensure(v_claim.request_id);
    PERFORM resolution.work_request_budget_root_lock(v_lineage.root_request_id);
    PERFORM resolution.work_request_budget_ensure(v_lineage.root_request_id);

    INSERT INTO resolution.work_request_budget_ledger
        (root_request_id, request_id, claim_id, kind, amount, unit,
         allowed, reason, evidence, actor)
    VALUES
        (v_lineage.root_request_id, v_claim.request_id, p_claim_id,
         'harness_execution', 1, 'execution', true, 'launch_receipt_bound',
         jsonb_build_object('harness_job_id', p_harness_job_id), p_role)
    ON CONFLICT DO NOTHING;

    UPDATE resolution.work_request_claim
       SET harness_job_id = p_harness_job_id,
           bound_at = now()
     WHERE id = p_claim_id;
END;
$$;

-- 10. Authorized extension + hold release -----------------------------------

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

        -- Source must still be a settled completed request.
        IF v_hold.source_request_id IS NULL
           OR NOT EXISTS (
               SELECT 1 FROM resolution.work_request wr
                WHERE wr.id = v_hold.source_request_id
                  AND wr.business_status = 'COMPLETED'
                  AND wr.consumed_at IS NOT NULL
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

CREATE OR REPLACE FUNCTION resolution.work_request_budget_extend(
    p_root_request_id uuid,
    p_added_children numeric DEFAULT 0,
    p_added_depth numeric DEFAULT 0,
    p_added_total_requests numeric DEFAULT 0,
    p_added_harness_executions numeric DEFAULT 0,
    p_added_simultaneous_descendants numeric DEFAULT 0,
    p_added_repeated_question numeric DEFAULT 0,
    p_added_lifetime_seconds numeric DEFAULT 0,
    p_added_inference_spend_usd numeric DEFAULT 0,
    p_authorized_by text DEFAULT NULL,
    p_authority_basis text DEFAULT NULL,
    p_rationale text DEFAULT NULL,
    p_idempotency_key text DEFAULT NULL
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_fingerprint text;
    v_existing resolution.work_request_budget_extension%ROWTYPE;
    v_id uuid;
BEGIN
    IF p_root_request_id IS NULL
       OR NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_root_request_id) THEN
        RAISE EXCEPTION 'work_request_budget_extend: request_not_found';
    END IF;
    IF p_authorized_by IS NULL OR btrim(p_authorized_by) = ''
       OR p_authority_basis IS NULL OR btrim(p_authority_basis) = ''
       OR p_rationale IS NULL OR btrim(p_rationale) = ''
       OR p_idempotency_key IS NULL OR btrim(p_idempotency_key) = '' THEN
        RAISE EXCEPTION 'work_request_budget_extend: authority_or_rationale_missing';
    END IF;
    IF COALESCE(p_added_children, 0) < 0
       OR COALESCE(p_added_depth, 0) < 0
       OR COALESCE(p_added_total_requests, 0) < 0
       OR COALESCE(p_added_harness_executions, 0) < 0
       OR COALESCE(p_added_simultaneous_descendants, 0) < 0
       OR COALESCE(p_added_repeated_question, 0) < 0
       OR COALESCE(p_added_lifetime_seconds, 0) < 0
       OR COALESCE(p_added_inference_spend_usd, 0) < 0 THEN
        RAISE EXCEPTION 'work_request_budget_extend: invalid_addition';
    END IF;

    v_fingerprint := md5(concat_ws('|',
        COALESCE(p_added_children, 0)::text,
        COALESCE(p_added_depth, 0)::text,
        COALESCE(p_added_total_requests, 0)::text,
        COALESCE(p_added_harness_executions, 0)::text,
        COALESCE(p_added_simultaneous_descendants, 0)::text,
        COALESCE(p_added_repeated_question, 0)::text,
        COALESCE(p_added_lifetime_seconds, 0)::text,
        COALESCE(p_added_inference_spend_usd, 0)::text,
        btrim(p_authorized_by), btrim(p_authority_basis), btrim(p_rationale)
    ));

    PERFORM resolution.work_request_budget_root_lock(p_root_request_id);
    PERFORM resolution.work_request_budget_ensure(p_root_request_id);

    SELECT * INTO v_existing
      FROM resolution.work_request_budget_extension
     WHERE root_request_id = p_root_request_id
       AND idempotency_key = btrim(p_idempotency_key);
    IF FOUND THEN
        IF v_existing.fingerprint <> v_fingerprint THEN
            RAISE EXCEPTION 'work_request_budget_extend: conflict';
        END IF;
        RETURN v_existing.id;
    END IF;

    INSERT INTO resolution.work_request_budget_extension
        (root_request_id, added_children, added_depth, added_total_requests,
         added_harness_executions, added_simultaneous_descendants,
         added_repeated_question, added_lifetime_seconds,
         added_inference_spend_usd, authorized_by, authority_basis,
         rationale, idempotency_key, fingerprint)
    VALUES
        (p_root_request_id, COALESCE(p_added_children, 0),
         COALESCE(p_added_depth, 0), COALESCE(p_added_total_requests, 0),
         COALESCE(p_added_harness_executions, 0),
         COALESCE(p_added_simultaneous_descendants, 0),
         COALESCE(p_added_repeated_question, 0),
         COALESCE(p_added_lifetime_seconds, 0),
         COALESCE(p_added_inference_spend_usd, 0),
         btrim(p_authorized_by), btrim(p_authority_basis),
         btrim(p_rationale), btrim(p_idempotency_key), v_fingerprint)
    RETURNING id INTO v_id;

    IF COALESCE(p_added_lifetime_seconds, 0) > 0 THEN
        UPDATE resolution.work_request_budget
           SET expires_at = GREATEST(COALESCE(expires_at, now()), now())
                            + make_interval(secs => p_added_lifetime_seconds)
         WHERE root_request_id = p_root_request_id;
    END IF;

    PERFORM resolution.work_request_budget_release_holds(
        p_root_request_id, btrim(p_authorized_by)
    );
    RETURN v_id;
END;
$$;

-- 11. Budget status view ----------------------------------------------------

CREATE OR REPLACE VIEW resolution.work_request_budget_status AS
SELECT
    b.root_request_id,
    b.created_at,
    b.expires_at,
    (SELECT count(*) FROM resolution.work_request_budget_ledger l
      WHERE l.root_request_id = b.root_request_id
        AND l.kind = 'generated_request' AND l.allowed) AS generated_requests_used,
    (SELECT limit_value FROM resolution.work_request_budget_effective_limit(b.root_request_id)
      WHERE dimension = 'max_total_requests') AS max_total_requests_limit,
    (SELECT count(*) FROM resolution.work_request_budget_ledger l
      WHERE l.root_request_id = b.root_request_id
        AND l.kind = 'harness_execution' AND l.allowed) AS harness_executions_used,
    (SELECT limit_value FROM resolution.work_request_budget_effective_limit(b.root_request_id)
      WHERE dimension = 'max_harness_executions') AS max_harness_executions_limit,
    (SELECT COALESCE(sum(amount), 0) FROM resolution.work_request_budget_ledger l
      WHERE l.root_request_id = b.root_request_id
        AND l.kind = 'inference_spend' AND l.allowed) AS inference_spend_used_usd,
    (SELECT limit_value FROM resolution.work_request_budget_effective_limit(b.root_request_id)
      WHERE dimension = 'max_inference_spend_usd') AS max_inference_spend_usd_limit,
    (SELECT enabled FROM resolution.work_request_budget_effective_limit(b.root_request_id)
      WHERE dimension = 'max_inference_spend_usd') AS inference_spend_enabled,
    (SELECT count(*) FROM resolution.work_request_budget_hold h
      WHERE h.root_request_id = b.root_request_id
        AND h.state = 'waiting') AS holds_waiting,
    (SELECT count(*) FROM resolution.work_request_budget_hold h
      WHERE h.root_request_id = b.root_request_id
        AND h.state = 'cycle_blocked') AS holds_cycle_blocked,
    CASE
        WHEN b.expires_at IS NOT NULL AND now() > b.expires_at THEN 'expired'
        WHEN (SELECT count(*) FROM resolution.work_request_budget_hold h
               WHERE h.root_request_id = b.root_request_id
                 AND h.state IN ('waiting', 'cycle_blocked')) > 0 THEN 'held'
        ELSE 'active'
    END AS state
FROM resolution.work_request_budget b;

COMMIT;
