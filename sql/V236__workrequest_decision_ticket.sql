-- V236 — Non-Conduit decision ticket, receipt, and authority record
-- (Campaign 3).
--
-- Source: collaborative WorkRequests campaign plan, Campaign 3, ratified
-- by owner decision b33a8266-b75e-480e-bbaa-6b423a947e87 and amended by
-- 01c9afc6-5ef9-4979-a975-1b9b16d15c5d (authority vs execution provenance,
-- subject revisions, WorkRequest roles, governed supersession). Scoped
-- WorkRequest: 3e947716-c89b-4d93-9204-9e64413151de.
--
-- What this adds, in the resolution schema only:
--   * A producer registry entry for `workrequest-lane` with the
--     `work_request_decision` receipt kind, so decision receipts take the
--     same enforce_producer_grant path as Conduit receipts.
--   * An append-only guard on `work_request_decision` receipts
--     (UPDATE/DELETE refused), mirroring the admission-kind guard.
--   * resolution.work_request_decision_ticket_open: opens a decision
--     ticket for the affected WorkRequest. Idempotent on the ticket
--     namespace key, so a replay returns the same ticket.
--   * resolution.work_request_decision_record: records a decision on the
--     ticket and closes it. Decision authority (the governing grant,
--     policy, or delegation in authority_basis) is kept distinct from
--     execution provenance (who ran the decision). The payload binds the
--     decision to the affected subject revision and keeps the affected,
--     commissioning, and originating WorkRequests distinct. Supersession
--     is governed: supersedes_receipt_id requires supersession_rationale
--     and never updates or deletes history. Replay with the same
--     idempotency key and fingerprint is duplicate-equivalent; the same
--     key with a different fingerprint is refused as a conflict and its
--     transition row carries both fingerprints as refusal evidence.
--   * resolution.work_request_decision_lookup: read back decisions by
--     affected WorkRequest, commissioning WorkRequest, ticket, or subject
--     revision, with ticket status, in decision order.
--
-- Decision authority is separate from execution claim authority: this
-- migration writes no resolution.work_request_claim and no
-- resolution.execution_claim rows, and it never changes
-- resolution.work_request business_status or consumed_at. Closing a
-- ticket does not complete the subject WorkRequest.
--
-- Existing plan/ticket pipeline is untouched: nebula.implementation_plans,
-- vision.tickets, execution.requests, typescript/conduit-mcp,
-- python/conduit/execution_worker.py, python/conduit/db_adapter.py,
-- python/cascade/admission_subscriber.py, and scheduler behaviour are
-- neither read nor written here. Only resolution.ticket,
-- resolution.ticket_transition, resolution.receipt,
-- resolution.producer_registry, and resolution.work_request are read
-- (work_request for subject existence/settlement only).
--
-- Additive and idempotent. No DROP, TRUNCATE, or DELETE.

BEGIN;

-- 1. Producer grant for the decision receipt kind.
INSERT INTO resolution.producer_registry
    (producer_id, name, allowed_kinds, contract_version_min,
     contract_version_max, state, registered_by)
VALUES
    ('workrequest-lane', 'WorkRequest lane',
     ARRAY['work_request_decision']::text[], 1, 1, 'active', 'engineer')
ON CONFLICT (producer_id) DO NOTHING;

-- 2. Append-only guard for decision receipts.
CREATE OR REPLACE FUNCTION resolution.forbid_decision_receipt_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION
        'resolution.receipt work_request_decision rows are append-only: % blocked on source_receipt_id %',
        TG_OP, OLD.source_receipt_id
        USING ERRCODE = 'restrict_violation';
END;
$$;

DROP TRIGGER IF EXISTS trg_work_request_decision_append_only
    ON resolution.receipt;

CREATE TRIGGER trg_work_request_decision_append_only
    BEFORE UPDATE OR DELETE ON resolution.receipt
    FOR EACH ROW
    WHEN (OLD.kind = 'work_request_decision'::text)
    EXECUTE FUNCTION resolution.forbid_decision_receipt_mutation();

-- 3. Open a decision ticket for the affected WorkRequest.
CREATE OR REPLACE FUNCTION resolution.work_request_decision_ticket_open(
    p_affected_work_request_id uuid,
    p_objective text,
    p_created_by text,
    p_generation integer,
    p_source_implementation text,
    p_runtime_route text,
    p_source_identity text,
    p_idempotency_key text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_ticket_id uuid;
    v_subject resolution.work_request%ROWTYPE;
    v_workflow_ref text;
BEGIN
    IF p_source_implementation IS NULL OR btrim(p_source_implementation) = ''
       OR p_runtime_route IS NULL OR btrim(p_runtime_route) = ''
       OR p_source_identity IS NULL OR btrim(p_source_identity) = ''
       OR p_idempotency_key IS NULL OR btrim(p_idempotency_key) = '' THEN
        RAISE EXCEPTION 'work_request_decision_ticket_open: invalid_provenance';
    END IF;
    IF p_objective IS NULL OR btrim(p_objective) = '' THEN
        RAISE EXCEPTION 'work_request_decision_ticket_open: invalid_objective';
    END IF;
    IF p_created_by IS NULL OR btrim(p_created_by) = '' THEN
        RAISE EXCEPTION 'work_request_decision_ticket_open: invalid_created_by';
    END IF;
    IF p_generation IS NULL OR p_generation < 0 THEN
        RAISE EXCEPTION 'work_request_decision_ticket_open: invalid_generation';
    END IF;
    IF p_affected_work_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_decision_ticket_open: request_not_found';
    END IF;

    SELECT * INTO v_subject
      FROM resolution.work_request
     WHERE id = p_affected_work_request_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_decision_ticket_open: request_not_found';
    END IF;
    IF v_subject.consumed_at IS NOT NULL
       OR v_subject.business_status IN ('COMPLETED', 'CANCELLED') THEN
        RAISE EXCEPTION 'work_request_decision_ticket_open: subject_settled';
    END IF;

    v_workflow_ref := 'work_request:' || p_affected_work_request_id::text;

    INSERT INTO resolution.ticket
        (workflow_ref, role, position, status, generation, objective,
         contract_version,
         source_implementation, runtime_route, source_identity,
         idempotency_key)
    VALUES
        (v_workflow_ref, 'architect', 1, 'open', p_generation,
         btrim(p_objective), 1,
         p_source_implementation, p_runtime_route, p_source_identity,
         p_idempotency_key)
    ON CONFLICT (workflow_ref, role, position, generation) DO NOTHING
    RETURNING id INTO v_ticket_id;

    IF v_ticket_id IS NULL THEN
        -- Idempotent replay: the ticket for this namespace key already
        -- exists, so return it instead of duplicating it.
        SELECT id INTO v_ticket_id
          FROM resolution.ticket
         WHERE workflow_ref = v_workflow_ref
           AND role = 'architect'
           AND position = 1
           AND generation = p_generation;

        IF v_ticket_id IS NULL THEN
            RAISE EXCEPTION 'work_request_decision_ticket_open: ticket_conflict';
        END IF;
    END IF;

    RETURN v_ticket_id;
END;
$$;

-- 4. Record a decision on the ticket and close it.
CREATE OR REPLACE FUNCTION resolution.work_request_decision_record(
    p_ticket_id uuid,
    p_decision text,
    p_rationale text,
    p_evidence_refs jsonb,
    p_authority_basis jsonb,
    p_authority_scope text,
    p_execution_provenance jsonb,
    p_subject_revision_id uuid,
    p_commissioning_work_request_id uuid,
    p_originating_work_request_id uuid,
    p_supersedes_receipt_id uuid,
    p_supersession_rationale text,
    p_decision_idempotency_key text,
    p_source_implementation text,
    p_runtime_route text,
    p_source_identity text,
    p_idempotency_key text
)
RETURNS TABLE (
    receipt_id uuid,
    status text
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_ticket resolution.ticket%ROWTYPE;
    v_existing resolution.receipt%ROWTYPE;
    v_receipt_id uuid;
    v_decision_id uuid := gen_random_uuid();
    v_payload jsonb;
    v_fingerprint text;
    v_from_status text;
    v_affected uuid;
    v_governing_ref text;
BEGIN
    IF p_source_implementation IS NULL OR btrim(p_source_implementation) = ''
       OR p_runtime_route IS NULL OR btrim(p_runtime_route) = ''
       OR p_source_identity IS NULL OR btrim(p_source_identity) = ''
       OR p_idempotency_key IS NULL OR btrim(p_idempotency_key) = '' THEN
        RAISE EXCEPTION 'work_request_decision_record: invalid_provenance';
    END IF;
    IF p_ticket_id IS NULL THEN
        RAISE EXCEPTION 'work_request_decision_record: ticket_not_found';
    END IF;

    SELECT * INTO v_ticket FROM resolution.ticket WHERE id = p_ticket_id;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_decision_record: ticket_not_found';
    END IF;
    IF v_ticket.role <> 'architect' THEN
        RAISE EXCEPTION 'work_request_decision_record: ticket_role_mismatch';
    END IF;
    IF v_ticket.workflow_ref NOT LIKE 'work_request:%' THEN
        RAISE EXCEPTION 'work_request_decision_record: ticket_not_work_request';
    END IF;

    v_affected := (substring(v_ticket.workflow_ref from length('work_request:') + 1))::uuid;

    IF NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = v_affected) THEN
        RAISE EXCEPTION 'work_request_decision_record: ticket_not_work_request';
    END IF;

    IF p_decision IS NULL OR p_decision NOT IN ('approved', 'rejected', 'deferred') THEN
        RAISE EXCEPTION 'work_request_decision_record: invalid_decision';
    END IF;
    IF p_rationale IS NULL OR btrim(p_rationale) = '' THEN
        RAISE EXCEPTION 'work_request_decision_record: invalid_rationale';
    END IF;
    IF p_evidence_refs IS NULL THEN
        RAISE EXCEPTION 'work_request_decision_record: invalid_evidence_refs';
    END IF;

    -- Decision authority: the governing grant, policy, or delegation
    -- that establishes the architect's authority over the subject and
    -- scope. Execution provenance below never substitutes for this.
    IF p_authority_basis IS NULL
       OR jsonb_typeof(p_authority_basis) <> 'object' THEN
        RAISE EXCEPTION 'work_request_decision_record: invalid_authority_basis';
    END IF;
    v_governing_ref := COALESCE(
        NULLIF(btrim(COALESCE(p_authority_basis->>'grant_ref', '')), ''),
        NULLIF(btrim(COALESCE(p_authority_basis->>'policy_ref', '')), ''),
        NULLIF(btrim(COALESCE(p_authority_basis->>'delegation_ref', '')), '')
    );
    IF v_governing_ref IS NULL THEN
        RAISE EXCEPTION 'work_request_decision_record: authority_basis_missing_governing_reference';
    END IF;
    IF p_authority_scope IS NULL OR btrim(p_authority_scope) = '' THEN
        RAISE EXCEPTION 'work_request_decision_record: invalid_authority_scope';
    END IF;

    -- Execution provenance: who ran the decision. Kept distinct from
    -- decision authority and never, by itself, a source of authority.
    IF p_execution_provenance IS NULL
       OR jsonb_typeof(p_execution_provenance) <> 'object' THEN
        RAISE EXCEPTION 'work_request_decision_record: invalid_execution_provenance';
    END IF;

    IF p_decision_idempotency_key IS NULL
       OR btrim(p_decision_idempotency_key) = '' THEN
        RAISE EXCEPTION 'work_request_decision_record: invalid_decision_idempotency_key';
    END IF;

    IF p_commissioning_work_request_id IS NOT NULL
       AND NOT EXISTS (
           SELECT 1 FROM resolution.work_request
            WHERE id = p_commissioning_work_request_id
       ) THEN
        RAISE EXCEPTION 'work_request_decision_record: request_not_found';
    END IF;
    IF p_originating_work_request_id IS NOT NULL
       AND NOT EXISTS (
           SELECT 1 FROM resolution.work_request
            WHERE id = p_originating_work_request_id
       ) THEN
        RAISE EXCEPTION 'work_request_decision_record: request_not_found';
    END IF;

    IF p_supersedes_receipt_id IS NOT NULL THEN
        IF p_supersession_rationale IS NULL
           OR btrim(p_supersession_rationale) = '' THEN
            RAISE EXCEPTION 'work_request_decision_record: supersession_rationale_required';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM resolution.receipt
             WHERE id = p_supersedes_receipt_id
               AND kind = 'work_request_decision'
        ) THEN
            RAISE EXCEPTION 'work_request_decision_record: supersedes_not_found';
        END IF;
    END IF;

    v_from_status := v_ticket.status;

    -- decision_id is assigned per receipt, not part of the fingerprint,
    -- so a genuine replay of the same decision is duplicate-equivalent.
    v_payload := jsonb_build_object(
        'ticket_id', p_ticket_id,
        'affected_work_request_id', v_affected,
        'subject_work_request_id', v_affected,
        'originating_work_request_id', p_originating_work_request_id,
        'commissioning_work_request_id', p_commissioning_work_request_id,
        'decision_work_request_id', p_commissioning_work_request_id,
        'subject_revision_id', p_subject_revision_id,
        'decision', p_decision,
        'rationale', btrim(p_rationale),
        'evidence_refs', p_evidence_refs,
        'authority_basis', p_authority_basis,
        'authority_scope', btrim(p_authority_scope),
        'governing_reference', v_governing_ref,
        'execution_provenance', p_execution_provenance,
        'refinement_revision_id', NULL,
        'supersedes_receipt_id', p_supersedes_receipt_id,
        'supersession_rationale',
            NULLIF(btrim(COALESCE(p_supersession_rationale, '')), ''),
        'decision_idempotency_key', btrim(p_decision_idempotency_key)
    );
    v_fingerprint := md5(v_payload::text);

    -- Replay / conflict handling on (source_system, source_receipt_id).
    SELECT * INTO v_existing
      FROM resolution.receipt
     WHERE source_system = 'workrequest-lane'
       AND source_receipt_id = btrim(p_decision_idempotency_key);

    IF FOUND THEN
        IF v_existing.payload_fingerprint = v_fingerprint THEN
            INSERT INTO resolution.ticket_transition
                (ticket_id, input_receipt_id, from_status, to_status,
                 fanout_policy_version, outcome_class, payload,
                 source_implementation, runtime_route, source_identity,
                 idempotency_key)
            VALUES
                (p_ticket_id, v_existing.id, v_from_status, v_from_status, 1,
                 'duplicate-equivalent',
                 jsonb_build_object(
                     'decision_id', v_decision_id,
                     'source_receipt_id', btrim(p_decision_idempotency_key)),
                 p_source_implementation, p_runtime_route, p_source_identity,
                 p_idempotency_key)
            ON CONFLICT (ticket_id, from_status, to_status, input_receipt_id,
                         fanout_policy_version) DO NOTHING;

            RETURN QUERY SELECT v_existing.id, 'duplicate_equivalent'::text;
            RETURN;
        END IF;

        INSERT INTO resolution.ticket_transition
            (ticket_id, input_receipt_id, from_status, to_status,
             fanout_policy_version, outcome_class, payload,
             source_implementation, runtime_route, source_identity,
             idempotency_key)
        VALUES
            (p_ticket_id, v_existing.id, v_from_status, v_from_status, 1,
             'conflict',
             jsonb_build_object(
                 'decision_id', v_decision_id,
                 'source_receipt_id', btrim(p_decision_idempotency_key),
                 'existing_fingerprint', v_existing.payload_fingerprint,
                 'attempted_fingerprint', v_fingerprint),
             p_source_implementation, p_runtime_route, p_source_identity,
             p_idempotency_key)
        ON CONFLICT (ticket_id, from_status, to_status, input_receipt_id,
                     fanout_policy_version) DO NOTHING;

        RETURN QUERY SELECT NULL::uuid, 'conflict_refused'::text;
        RETURN;
    END IF;

    -- A first-time decision cannot close a ticket that is already closed.
    -- (A genuine replay was answered above as duplicate-equivalent.)
    IF v_ticket.status = 'closed' THEN
        RAISE EXCEPTION 'work_request_decision_record: ticket_closed';
    END IF;

    INSERT INTO resolution.receipt
        (producer_id, kind, source_system, source_receipt_id,
         payload_fingerprint, payload, refs, contract_version,
         source_implementation, runtime_route, source_identity,
         idempotency_key)
    VALUES
        ('workrequest-lane', 'work_request_decision', 'workrequest-lane',
         btrim(p_decision_idempotency_key), v_fingerprint,
         v_payload || jsonb_build_object('decision_id', v_decision_id),
         jsonb_build_object(
             'affected_work_request_id', v_affected,
             'subject_work_request_id', v_affected,
             'commissioning_work_request_id', p_commissioning_work_request_id,
             'decision_work_request_id', p_commissioning_work_request_id,
             'originating_work_request_id', p_originating_work_request_id,
             'ticket_id', p_ticket_id,
             'subject_revision_id', p_subject_revision_id,
             'decision_id', v_decision_id,
             'decision', p_decision),
         1,
         p_source_implementation, p_runtime_route, p_source_identity,
         p_idempotency_key)
    RETURNING id INTO v_receipt_id;

    INSERT INTO resolution.ticket_transition
        (ticket_id, input_receipt_id, from_status, to_status,
         fanout_policy_version, outcome_class, payload,
         source_implementation, runtime_route, source_identity,
         idempotency_key)
    VALUES
        (p_ticket_id, v_receipt_id, v_from_status, 'closed', 1, 'accepted',
         jsonb_build_object(
             'decision_id', v_decision_id,
             'decision', p_decision,
             'rationale', btrim(p_rationale),
             'supersedes_receipt_id', p_supersedes_receipt_id),
         p_source_implementation, p_runtime_route, p_source_identity,
         p_idempotency_key)
    ON CONFLICT (ticket_id, from_status, to_status, input_receipt_id,
                 fanout_policy_version) DO NOTHING;

    UPDATE resolution.ticket
       SET status = 'closed',
           predecessor_receipt_id = v_receipt_id,
           updated_at = now()
     WHERE id = p_ticket_id;

    RETURN QUERY SELECT v_receipt_id, 'recorded'::text;
END;
$$;

-- 5. Read back decisions by affected, commissioning, ticket, or revision,
--    in decision order.
CREATE OR REPLACE FUNCTION resolution.work_request_decision_lookup(
    p_affected_work_request_id uuid,
    p_commissioning_work_request_id uuid,
    p_ticket_id uuid,
    p_subject_revision_id uuid
)
RETURNS TABLE (
    receipt_id uuid,
    ticket_id uuid,
    ticket_status text,
    affected_work_request_id uuid,
    originating_work_request_id uuid,
    commissioning_work_request_id uuid,
    subject_revision_id uuid,
    decision text,
    rationale text,
    evidence_refs jsonb,
    authority_basis jsonb,
    governing_reference text,
    authority_scope text,
    execution_provenance jsonb,
    supersedes_receipt_id uuid,
    supersession_rationale text,
    payload_fingerprint text,
    created_at timestamptz
)
LANGUAGE plpgsql
AS $$
BEGIN
    IF p_affected_work_request_id IS NULL
       AND p_commissioning_work_request_id IS NULL
       AND p_ticket_id IS NULL
       AND p_subject_revision_id IS NULL THEN
        RAISE EXCEPTION 'work_request_decision_lookup: lookup_requires_filter';
    END IF;

    RETURN QUERY
    SELECT r.id,
           t.id,
           t.status,
           (r.payload->>'affected_work_request_id')::uuid,
           NULLIF(r.payload->>'originating_work_request_id', '')::uuid,
           NULLIF(r.payload->>'commissioning_work_request_id', '')::uuid,
           NULLIF(r.payload->>'subject_revision_id', '')::uuid,
           r.payload->>'decision',
           r.payload->>'rationale',
           r.payload->'evidence_refs',
           r.payload->'authority_basis',
           r.payload->>'governing_reference',
           r.payload->>'authority_scope',
           r.payload->'execution_provenance',
           NULLIF(r.payload->>'supersedes_receipt_id', '')::uuid,
           r.payload->>'supersession_rationale',
           r.payload_fingerprint,
           r.created_at
      FROM resolution.receipt r
      JOIN resolution.ticket t ON t.id = (r.payload->>'ticket_id')::uuid
     WHERE r.kind = 'work_request_decision'
       AND (p_affected_work_request_id IS NULL
            OR (r.payload->>'affected_work_request_id')::uuid = p_affected_work_request_id)
       AND (p_commissioning_work_request_id IS NULL
            OR (r.payload->>'commissioning_work_request_id')::uuid = p_commissioning_work_request_id)
       AND (p_ticket_id IS NULL
            OR (r.payload->>'ticket_id')::uuid = p_ticket_id)
       AND (p_subject_revision_id IS NULL
            OR (r.payload->>'subject_revision_id')::uuid = p_subject_revision_id)
     ORDER BY r.created_at ASC, r.id ASC;
END;
$$;

COMMIT;
