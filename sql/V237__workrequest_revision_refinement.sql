-- V237 — Authorized revision-aware refinement (Campaign 4).
--
-- Source: collaborative WorkRequests campaign plan, Campaign 4, model
-- ratified by owner ("Live DB restored, let's proceed" after the model
-- was presented), recorded as architect decision
-- 8d68834b-7633-416d-8c23-0d721e0484b0 and engineer scoped WorkRequest
-- 983e1abf-5874-45a0-9439-72e0da49fc4a.
--
-- What this adds, in the resolution schema only:
--   * resolution.work_request_revision — append-only revision history.
--     Revision 1 snapshots the original specification with an empty
--     delta and is never edited. Each later revision carries the full
--     snapshot, a JSON Patch delta, the subject revision it refines, the
--     decision receipt that authorized it, authority basis/scope,
--     rationale, evidence references, and the affected / commissioning /
--     originating WorkRequests. Only an approved
--     work_request_decision receipt may create a refinement. Replay with
--     the same idempotency key and fingerprint returns the same
--     revision; the same key with a different fingerprint is refused as
--     a conflict. A stale subject revision is refused. The only
--     permitted UPDATE is setting retired_at on a superseded revision;
--     every other column is immutable and DELETE is always refused.
--   * Edge vocabulary restricted to the five directed semantics:
--     caused_followup, blocked_by, refines, verifies, supersedes
--     (resolution.work_request_edge_record). Parent is the source,
--     child is the target. Self-edges are refused. refines requires a
--     distinct authorizing result WorkRequest (the decision /
--     commissioning request) and an active refines edge; without one a
--     decision can resolve blockers but cannot change the
--     specification. verifies requires non-empty evidence and allows
--     concurrent distinct verifiers.
--   * resolution.work_request_claim gains a nullable revision_id.
--     New claims bind the current active revision (auto-bound on
--     insert when not supplied); a retired revision cannot be bound.
--     Old claims (revision_id NULL) read as revision 1.
--   * resolution.work_request_resume_context — a resumed harness
--     receives the latest authorized revision plus a machine-readable
--     JSON Patch diff against the revision it last acted on (last
--     claim / outcome revision, else revision 1).
--   * resolution.work_request_evidence — append-only Analyst/DBA
--     evidence and verification contributions against a named
--     revision. Contributions append; they never edit the
--     specification or another contributor's records.
--
-- Additive and idempotent. No DROP, TRUNCATE, or DELETE of data.

BEGIN;

-- 1. Revision table ---------------------------------------------------

CREATE TABLE IF NOT EXISTS resolution.work_request_revision (
    id                              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    work_request_id                 uuid NOT NULL
        REFERENCES resolution.work_request (id),
    revision_number                 integer NOT NULL
        CHECK (revision_number >= 1),
    parent_revision_id              uuid
        REFERENCES resolution.work_request_revision (id),
    snapshot                        jsonb NOT NULL,
    delta                           jsonb NOT NULL DEFAULT '[]'::jsonb,
    subject_revision_id             uuid
        REFERENCES resolution.work_request_revision (id),
    decision_receipt_id             uuid
        REFERENCES resolution.receipt (id),
    authority_basis                 jsonb,
    authority_scope                 text,
    rationale                       text,
    evidence_refs                   jsonb,
    affected_work_request_id        uuid
        REFERENCES resolution.work_request (id),
    commissioning_work_request_id   uuid
        REFERENCES resolution.work_request (id),
    originating_work_request_id     uuid
        REFERENCES resolution.work_request (id),
    author                          text,
    supersedes_revision_id          uuid
        REFERENCES resolution.work_request_revision (id),
    supersession_rationale          text,
    retired_at                      timestamptz,
    idempotency_key                 text,
    payload_fingerprint             text,
    created_at                      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (work_request_id, revision_number),
    UNIQUE (work_request_id, idempotency_key),
    CHECK (parent_revision_id IS NULL OR parent_revision_id <> id),
    CHECK (subject_revision_id IS NULL OR subject_revision_id <> id),
    CHECK (supersedes_revision_id IS NULL OR supersedes_revision_id <> id)
);

CREATE INDEX IF NOT EXISTS idx_work_request_revision_request
    ON resolution.work_request_revision (work_request_id, revision_number);
CREATE INDEX IF NOT EXISTS idx_work_request_revision_receipt
    ON resolution.work_request_revision (decision_receipt_id)
    WHERE decision_receipt_id IS NOT NULL;

COMMENT ON TABLE resolution.work_request_revision IS
    'Campaign 4: immutable WorkRequest revision history. Revision 1 is the original specification snapshot; refinements append new rows only.';

-- Append-only guard: DELETE always refused; UPDATE may only set
-- retired_at (monotonic), every other column is immutable.
CREATE OR REPLACE FUNCTION resolution.forbid_work_request_revision_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION
            'resolution.work_request_revision rows are append-only: DELETE blocked on revision %',
            OLD.id
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.work_request_id IS DISTINCT FROM NEW.work_request_id
       OR OLD.revision_number IS DISTINCT FROM NEW.revision_number
       OR OLD.parent_revision_id IS DISTINCT FROM NEW.parent_revision_id
       OR OLD.snapshot IS DISTINCT FROM NEW.snapshot
       OR OLD.delta IS DISTINCT FROM NEW.delta
       OR OLD.subject_revision_id IS DISTINCT FROM NEW.subject_revision_id
       OR OLD.decision_receipt_id IS DISTINCT FROM NEW.decision_receipt_id
       OR OLD.authority_basis IS DISTINCT FROM NEW.authority_basis
       OR OLD.authority_scope IS DISTINCT FROM NEW.authority_scope
       OR OLD.rationale IS DISTINCT FROM NEW.rationale
       OR OLD.evidence_refs IS DISTINCT FROM NEW.evidence_refs
       OR OLD.affected_work_request_id IS DISTINCT FROM NEW.affected_work_request_id
       OR OLD.commissioning_work_request_id IS DISTINCT FROM NEW.commissioning_work_request_id
       OR OLD.originating_work_request_id IS DISTINCT FROM NEW.originating_work_request_id
       OR OLD.author IS DISTINCT FROM NEW.author
       OR OLD.supersedes_revision_id IS DISTINCT FROM NEW.supersedes_revision_id
       OR OLD.supersession_rationale IS DISTINCT FROM NEW.supersession_rationale
       OR OLD.idempotency_key IS DISTINCT FROM NEW.idempotency_key
       OR OLD.payload_fingerprint IS DISTINCT FROM NEW.payload_fingerprint
       OR OLD.created_at IS DISTINCT FROM NEW.created_at
       OR (OLD.retired_at IS NOT NULL AND NEW.retired_at IS DISTINCT FROM OLD.retired_at) THEN
        RAISE EXCEPTION
            'resolution.work_request_revision rows are append-only: UPDATE blocked on revision %',
            OLD.id
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_work_request_revision_append_only
    ON resolution.work_request_revision;
CREATE TRIGGER trg_work_request_revision_append_only
    BEFORE UPDATE OR DELETE ON resolution.work_request_revision
    FOR EACH ROW
    EXECUTE FUNCTION resolution.forbid_work_request_revision_mutation();

-- 2. Evidence table (append-only contributions) -----------------------

CREATE TABLE IF NOT EXISTS resolution.work_request_evidence (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    work_request_id uuid NOT NULL REFERENCES resolution.work_request (id),
    revision_id     uuid NOT NULL
        REFERENCES resolution.work_request_revision (id),
    contributor_role text NOT NULL,
    contributor     text NOT NULL,
    evidence_kind   text NOT NULL DEFAULT 'analysis',
    evidence_refs   jsonb NOT NULL,
    idempotency_key text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (work_request_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_work_request_evidence_revision
    ON resolution.work_request_evidence (revision_id);

CREATE OR REPLACE FUNCTION resolution.forbid_work_request_evidence_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION
        'resolution.work_request_evidence rows are append-only: % blocked on id %',
        TG_OP, OLD.id
        USING ERRCODE = 'restrict_violation';
END;
$$;

DROP TRIGGER IF EXISTS trg_work_request_evidence_append_only
    ON resolution.work_request_evidence;
CREATE TRIGGER trg_work_request_evidence_append_only
    BEFORE UPDATE OR DELETE ON resolution.work_request_evidence
    FOR EACH ROW
    EXECUTE FUNCTION resolution.forbid_work_request_evidence_mutation();

-- 3. Claim revision binding -------------------------------------------

ALTER TABLE resolution.work_request_claim
    ADD COLUMN IF NOT EXISTS revision_id uuid
        REFERENCES resolution.work_request_revision (id);

CREATE INDEX IF NOT EXISTS idx_work_request_claim_revision
    ON resolution.work_request_claim (revision_id)
    WHERE revision_id IS NOT NULL;

-- Latest non-retired revision for a WorkRequest (NULL when none).
CREATE OR REPLACE FUNCTION resolution.work_request_current_revision(
    p_work_request_id uuid
)
RETURNS uuid
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    v_id uuid;
BEGIN
    SELECT id INTO v_id
      FROM resolution.work_request_revision
     WHERE work_request_id = p_work_request_id
       AND retired_at IS NULL
     ORDER BY revision_number DESC
     LIMIT 1;
    RETURN v_id;
END;
$$;

-- On insert/update of a claim: refuse retired revisions; auto-bind the
-- current active revision when none is supplied. Claims with no
-- revision history yet keep revision_id NULL and read as revision 1.
CREATE OR REPLACE FUNCTION resolution.work_request_claim_revision_guard()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_rev resolution.work_request_revision%ROWTYPE;
    v_current uuid;
BEGIN
    IF NEW.revision_id IS NOT NULL THEN
        SELECT * INTO v_rev
          FROM resolution.work_request_revision WHERE id = NEW.revision_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'work_request_claim_revision_guard: revision_not_found';
        END IF;
        IF v_rev.work_request_id <> NEW.request_id THEN
            RAISE EXCEPTION 'work_request_claim_revision_guard: revision_request_mismatch';
        END IF;
        IF v_rev.retired_at IS NOT NULL THEN
            RAISE EXCEPTION 'work_request_claim_revision_guard: revision_retired';
        END IF;
    ELSE
        v_current := resolution.work_request_current_revision(NEW.request_id);
        IF v_current IS NOT NULL THEN
            NEW.revision_id := v_current;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_work_request_claim_revision_guard
    ON resolution.work_request_claim;
CREATE TRIGGER trg_work_request_claim_revision_guard
    BEFORE INSERT OR UPDATE OF revision_id ON resolution.work_request_claim
    FOR EACH ROW
    EXECUTE FUNCTION resolution.work_request_claim_revision_guard();

-- Explicit bind helper (same checks as the trigger).
CREATE OR REPLACE FUNCTION resolution.work_request_claim_bind_revision(
    p_claim_id uuid,
    p_revision_id uuid
)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    v_claim resolution.work_request_claim%ROWTYPE;
BEGIN
    SELECT * INTO v_claim FROM resolution.work_request_claim WHERE id = p_claim_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_claim_bind_revision: claim_not_found';
    END IF;
    IF p_revision_id IS NULL THEN
        RAISE EXCEPTION 'work_request_claim_bind_revision: revision_not_found';
    END IF;
    UPDATE resolution.work_request_claim
       SET revision_id = p_revision_id
     WHERE id = p_claim_id;
END;
$$;

-- 4. Edge vocabulary ----------------------------------------------------

-- Active-edge uniqueness key (already present in the live schema;
-- created defensively so hermetically built databases match).
CREATE UNIQUE INDEX IF NOT EXISTS idx_work_request_edge_active_pair
    ON resolution.work_request_edge
        (parent_work_request_id, child_work_request_id, edge_type)
    WHERE valid_until = 'infinity'::timestamptz;

-- Restricted vocabulary guard on the shared edge table.
CREATE OR REPLACE FUNCTION resolution.work_request_edge_vocabulary_guard()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF NEW.edge_type NOT IN (
        'caused_followup', 'blocked_by', 'refines', 'verifies', 'supersedes'
    ) THEN
        RAISE EXCEPTION 'work_request_edge_vocabulary_guard: edge_type_not_allowed';
    END IF;
    IF NEW.parent_work_request_id = NEW.child_work_request_id THEN
        RAISE EXCEPTION 'work_request_edge_vocabulary_guard: self_edge_refused';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_work_request_edge_vocabulary
    ON resolution.work_request_edge;
CREATE TRIGGER trg_work_request_edge_vocabulary
    BEFORE INSERT OR UPDATE OF edge_type, parent_work_request_id,
        child_work_request_id
    ON resolution.work_request_edge
    FOR EACH ROW
    EXECUTE FUNCTION resolution.work_request_edge_vocabulary_guard();

-- Record (or replay) a directed edge. Idempotent on the active
-- (parent, child, edge_type) key the existing partial unique index
-- enforces. refines metadata must name subject_revision_id,
-- result_revision_id, and decision_receipt_id; verifies metadata must
-- name verified_revision_id and non-empty evidence_refs.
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
    RETURN v_id;
END;
$$;

-- 5. Revision 1 (original specification snapshot) -----------------------

CREATE OR REPLACE FUNCTION resolution.work_request_revision_open(
    p_work_request_id uuid,
    p_snapshot jsonb,
    p_author text,
    p_idempotency_key text,
    p_source_implementation text,
    p_runtime_route text,
    p_source_identity text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_id uuid;
BEGIN
    IF p_source_implementation IS NULL OR btrim(p_source_implementation) = ''
       OR p_runtime_route IS NULL OR btrim(p_runtime_route) = ''
       OR p_source_identity IS NULL OR btrim(p_source_identity) = ''
       OR p_idempotency_key IS NULL OR btrim(p_idempotency_key) = '' THEN
        RAISE EXCEPTION 'work_request_revision_open: invalid_provenance';
    END IF;
    IF p_work_request_id IS NULL
       OR NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_work_request_id) THEN
        RAISE EXCEPTION 'work_request_revision_open: request_not_found';
    END IF;
    IF p_snapshot IS NULL OR jsonb_typeof(p_snapshot) <> 'object'
       OR (SELECT count(*) FROM jsonb_object_keys(p_snapshot)) = 0 THEN
        RAISE EXCEPTION 'work_request_revision_open: invalid_snapshot';
    END IF;
    IF p_author IS NULL OR btrim(p_author) = '' THEN
        RAISE EXCEPTION 'work_request_revision_open: invalid_author';
    END IF;

    INSERT INTO resolution.work_request_revision
        (work_request_id, revision_number, parent_revision_id, snapshot,
         delta, affected_work_request_id, author, idempotency_key,
         payload_fingerprint)
    VALUES
        (p_work_request_id, 1, NULL, p_snapshot, '[]'::jsonb,
         p_work_request_id, btrim(p_author), btrim(p_idempotency_key),
         md5(p_snapshot::text))
    ON CONFLICT (work_request_id, revision_number) DO NOTHING
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        SELECT id INTO v_id
          FROM resolution.work_request_revision
         WHERE work_request_id = p_work_request_id AND revision_number = 1;
    END IF;
    RETURN v_id;
END;
$$;

-- 6. Authorized refinement ----------------------------------------------

CREATE OR REPLACE FUNCTION resolution.work_request_revision_refine(
    p_work_request_id uuid,
    p_subject_revision_id uuid,
    p_decision_receipt_id uuid,
    p_authorizing_work_request_id uuid,
    p_snapshot jsonb,
    p_delta jsonb,
    p_authority_basis jsonb,
    p_authority_scope text,
    p_rationale text,
    p_evidence_refs jsonb,
    p_commissioning_work_request_id uuid,
    p_originating_work_request_id uuid,
    p_supersedes_revision_id uuid,
    p_supersession_rationale text,
    p_author text,
    p_idempotency_key text,
    p_source_implementation text,
    p_runtime_route text,
    p_source_identity text
)
RETURNS TABLE (revision_id uuid, status text)
LANGUAGE plpgsql
AS $$
DECLARE
    v_receipt resolution.receipt%ROWTYPE;
    v_subject resolution.work_request_revision%ROWTYPE;
    v_existing resolution.work_request_revision%ROWTYPE;
    v_superseded resolution.work_request_revision%ROWTYPE;
    v_payload jsonb;
    v_fingerprint text;
    v_governing_ref text;
    v_new_id uuid;
    v_number integer;
BEGIN
    IF p_source_implementation IS NULL OR btrim(p_source_implementation) = ''
       OR p_runtime_route IS NULL OR btrim(p_runtime_route) = ''
       OR p_source_identity IS NULL OR btrim(p_source_identity) = ''
       OR p_idempotency_key IS NULL OR btrim(p_idempotency_key) = '' THEN
        RAISE EXCEPTION 'work_request_revision_refine: invalid_provenance';
    END IF;
    IF p_work_request_id IS NULL
       OR NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_work_request_id) THEN
        RAISE EXCEPTION 'work_request_revision_refine: request_not_found';
    END IF;
    IF p_idempotency_key IS NULL OR btrim(p_idempotency_key) = '' THEN
        RAISE EXCEPTION 'work_request_revision_refine: invalid_idempotency_key';
    END IF;

    -- The decision receipt must be an approved work_request_decision
    -- on this WorkRequest. Authority comes from the receipt, never
    -- from the caller's claim about it.
    IF p_decision_receipt_id IS NULL THEN
        RAISE EXCEPTION 'work_request_revision_refine: decision_receipt_required';
    END IF;
    SELECT * INTO v_receipt FROM resolution.receipt WHERE id = p_decision_receipt_id;
    IF NOT FOUND OR v_receipt.kind <> 'work_request_decision' THEN
        RAISE EXCEPTION 'work_request_revision_refine: decision_receipt_not_found';
    END IF;
    IF COALESCE(v_receipt.payload->>'decision', '') <> 'approved' THEN
        RAISE EXCEPTION 'work_request_revision_refine: decision_not_approved';
    END IF;
    IF COALESCE(v_receipt.payload->>'affected_work_request_id', '') <> p_work_request_id::text THEN
        RAISE EXCEPTION 'work_request_revision_refine: decision_receipt_request_mismatch';
    END IF;

    -- Missing authority, rationale, or evidence fails validation.
    IF p_authority_basis IS NULL OR jsonb_typeof(p_authority_basis) <> 'object' THEN
        RAISE EXCEPTION 'work_request_revision_refine: invalid_authority_basis';
    END IF;
    v_governing_ref := COALESCE(
        NULLIF(btrim(COALESCE(p_authority_basis->>'grant_ref', '')), ''),
        NULLIF(btrim(COALESCE(p_authority_basis->>'policy_ref', '')), ''),
        NULLIF(btrim(COALESCE(p_authority_basis->>'delegation_ref', '')), '')
    );
    IF v_governing_ref IS NULL THEN
        RAISE EXCEPTION 'work_request_revision_refine: authority_basis_missing_governing_reference';
    END IF;
    IF p_authority_scope IS NULL OR btrim(p_authority_scope) = '' THEN
        RAISE EXCEPTION 'work_request_revision_refine: invalid_authority_scope';
    END IF;
    IF p_rationale IS NULL OR btrim(p_rationale) = '' THEN
        RAISE EXCEPTION 'work_request_revision_refine: invalid_rationale';
    END IF;
    IF p_evidence_refs IS NULL
       OR (jsonb_typeof(p_evidence_refs) = 'array' AND jsonb_array_length(p_evidence_refs) = 0)
       OR (jsonb_typeof(p_evidence_refs) = 'object'
           AND (SELECT count(*) FROM jsonb_object_keys(p_evidence_refs)) = 0) THEN
        RAISE EXCEPTION 'work_request_revision_refine: invalid_evidence_refs';
    END IF;
    IF p_snapshot IS NULL OR jsonb_typeof(p_snapshot) <> 'object'
       OR (SELECT count(*) FROM jsonb_object_keys(p_snapshot)) = 0 THEN
        RAISE EXCEPTION 'work_request_revision_refine: invalid_snapshot';
    END IF;
    IF p_delta IS NULL OR jsonb_typeof(p_delta) <> 'array' THEN
        RAISE EXCEPTION 'work_request_revision_refine: invalid_delta';
    END IF;
    IF p_author IS NULL OR btrim(p_author) = '' THEN
        RAISE EXCEPTION 'work_request_revision_refine: invalid_author';
    END IF;

    v_payload := jsonb_build_object(
        'work_request_id', p_work_request_id,
        'subject_revision_id', p_subject_revision_id,
        'decision_receipt_id', p_decision_receipt_id,
        'authorizing_work_request_id', p_authorizing_work_request_id,
        'snapshot', p_snapshot,
        'delta', p_delta,
        'authority_basis', p_authority_basis,
        'authority_scope', btrim(p_authority_scope),
        'governing_reference', v_governing_ref,
        'rationale', btrim(p_rationale),
        'evidence_refs', p_evidence_refs,
        'commissioning_work_request_id', p_commissioning_work_request_id,
        'originating_work_request_id', p_originating_work_request_id,
        'supersedes_revision_id', p_supersedes_revision_id,
        'supersession_rationale',
            NULLIF(btrim(COALESCE(p_supersession_rationale, '')), ''),
        'author', btrim(p_author)
    );
    v_fingerprint := md5(v_payload::text);

    SELECT * INTO v_existing
      FROM resolution.work_request_revision
     WHERE work_request_id = p_work_request_id
       AND idempotency_key = btrim(p_idempotency_key);

    IF FOUND THEN
        IF v_existing.payload_fingerprint = v_fingerprint THEN
            RETURN QUERY SELECT v_existing.id, 'duplicate_equivalent'::text;
            RETURN;
        END IF;
        RETURN QUERY SELECT NULL::uuid, 'conflict_refused'::text;
        RETURN;
    END IF;

    -- Subject revision must be the current active revision (not stale,
    -- not retired).
    IF p_subject_revision_id IS NULL THEN
        RAISE EXCEPTION 'work_request_revision_refine: subject_revision_required';
    END IF;
    SELECT * INTO v_subject
      FROM resolution.work_request_revision WHERE id = p_subject_revision_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_revision_refine: subject_revision_not_found';
    END IF;
    IF v_subject.work_request_id <> p_work_request_id THEN
        RAISE EXCEPTION 'work_request_revision_refine: subject_revision_request_mismatch';
    END IF;
    IF v_subject.retired_at IS NOT NULL THEN
        RAISE EXCEPTION 'work_request_revision_refine: subject_revision_retired';
    END IF;
    IF v_subject.id <> resolution.work_request_current_revision(p_work_request_id) THEN
        RAISE EXCEPTION 'work_request_revision_refine: stale_subject_revision';
    END IF;

    -- A distinct authorizing result WorkRequest is required, and an
    -- active refines edge from it to the affected WorkRequest.
    IF p_authorizing_work_request_id IS NULL THEN
        RAISE EXCEPTION 'work_request_revision_refine: authorizing_request_required';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_authorizing_work_request_id) THEN
        RAISE EXCEPTION 'work_request_revision_refine: request_not_found';
    END IF;
    IF p_authorizing_work_request_id = p_work_request_id THEN
        RAISE EXCEPTION 'work_request_revision_refine: authorizing_must_be_distinct';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM resolution.work_request_edge
         WHERE parent_work_request_id = p_authorizing_work_request_id
           AND child_work_request_id = p_work_request_id
           AND edge_type = 'refines'
           AND valid_until = 'infinity'::timestamptz
    ) THEN
        RAISE EXCEPTION 'work_request_revision_refine: refines_edge_required';
    END IF;

    IF p_commissioning_work_request_id IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_commissioning_work_request_id) THEN
        RAISE EXCEPTION 'work_request_revision_refine: request_not_found';
    END IF;
    IF p_originating_work_request_id IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_originating_work_request_id) THEN
        RAISE EXCEPTION 'work_request_revision_refine: request_not_found';
    END IF;

    IF p_supersedes_revision_id IS NOT NULL THEN
        IF p_supersession_rationale IS NULL OR btrim(p_supersession_rationale) = '' THEN
            RAISE EXCEPTION 'work_request_revision_refine: supersession_rationale_required';
        END IF;
        SELECT * INTO v_superseded
          FROM resolution.work_request_revision WHERE id = p_supersedes_revision_id;
        IF NOT FOUND OR v_superseded.work_request_id <> p_work_request_id THEN
            RAISE EXCEPTION 'work_request_revision_refine: supersedes_not_found';
        END IF;
    END IF;

    SELECT COALESCE(max(revision_number), 0) + 1 INTO v_number
      FROM resolution.work_request_revision
     WHERE work_request_id = p_work_request_id;

    INSERT INTO resolution.work_request_revision
        (work_request_id, revision_number, parent_revision_id, snapshot,
         delta, subject_revision_id, decision_receipt_id, authority_basis,
         authority_scope, rationale, evidence_refs,
         affected_work_request_id, commissioning_work_request_id,
         originating_work_request_id, author, supersedes_revision_id,
         supersession_rationale, idempotency_key, payload_fingerprint)
    VALUES
        (p_work_request_id, v_number, v_subject.id, p_snapshot, p_delta,
         p_subject_revision_id, p_decision_receipt_id, p_authority_basis,
         btrim(p_authority_scope), btrim(p_rationale), p_evidence_refs,
         p_work_request_id, p_commissioning_work_request_id,
         p_originating_work_request_id, btrim(p_author),
         p_supersedes_revision_id,
         NULLIF(btrim(COALESCE(p_supersession_rationale, '')), ''),
         btrim(p_idempotency_key), v_fingerprint)
    RETURNING id INTO v_new_id;

    -- Supersession retires the prior revision (the only permitted
    -- UPDATE on a revision row). New claims against the retired
    -- revision are refused by the claim revision guard.
    IF p_supersedes_revision_id IS NOT NULL THEN
        UPDATE resolution.work_request_revision
           SET retired_at = now()
         WHERE id = p_supersedes_revision_id
           AND retired_at IS NULL;
    END IF;

    RETURN QUERY SELECT v_new_id, 'recorded'::text;
END;
$$;

-- 7. JSON Patch diff + resume context -----------------------------------

-- Recursive worker: returns a JSON Patch array for the subtree at
-- p_path. Defined as a separate function so the public entry point
-- can stay thin.
CREATE OR REPLACE FUNCTION resolution.work_request_json_patch_diff_at(
    p_old jsonb,
    p_new jsonb,
    p_path text
)
RETURNS jsonb
LANGUAGE plpgsql
IMMUTABLE
AS $$
DECLARE
    v_result jsonb := '[]'::jsonb;
    v_key text;
    v_child_path text;
    v_old_child jsonb;
    v_new_child jsonb;
    v_keys text[];
    v_i integer;
    v_esc text;
BEGIN
    IF p_old IS NOT DISTINCT FROM p_new THEN
        RETURN '[]'::jsonb;
    END IF;

    IF jsonb_typeof(p_old) = 'object' AND jsonb_typeof(p_new) = 'object' THEN
        SELECT array_agg(k ORDER BY k) INTO v_keys
          FROM (SELECT DISTINCT jsonb_object_keys(p_old) AS k
                UNION
                SELECT DISTINCT jsonb_object_keys(p_new) AS k) u;
        FOREACH v_key IN ARRAY v_keys LOOP
            v_esc := replace(replace(v_key, '~', '~0'), '/', '~1');
            v_child_path := p_path || '/' || v_esc;
            v_old_child := p_old -> v_key;
            v_new_child := p_new -> v_key;
            IF NOT (p_old ? v_key) THEN
                v_result := v_result || jsonb_build_object(
                    'op', 'add', 'path', v_child_path, 'value', v_new_child);
            ELSIF NOT (p_new ? v_key) THEN
                v_result := v_result || jsonb_build_object(
                    'op', 'remove', 'path', v_child_path);
            ELSE
                v_result := v_result ||
                    resolution.work_request_json_patch_diff_at(
                        v_old_child, v_new_child, v_child_path);
            END IF;
        END LOOP;
        RETURN v_result;
    END IF;

    IF jsonb_typeof(p_old) = 'array' AND jsonb_typeof(p_new) = 'array'
       AND jsonb_array_length(p_old) = jsonb_array_length(p_new) THEN
        FOR v_i IN 0 .. jsonb_array_length(p_old) - 1 LOOP
            v_result := v_result ||
                resolution.work_request_json_patch_diff_at(
                    p_old -> v_i, p_new -> v_i, p_path || '/' || v_i::text);
        END LOOP;
        RETURN v_result;
    END IF;

    RETURN jsonb_build_array(jsonb_build_object(
        'op', 'replace', 'path', p_path, 'value', p_new));
END;
$$;

-- Public diff: redefine to delegate to the recursive worker.
CREATE OR REPLACE FUNCTION resolution.work_request_json_patch_diff(
    p_old jsonb,
    p_new jsonb
)
RETURNS jsonb
LANGUAGE plpgsql
IMMUTABLE
AS $$
BEGIN
    IF p_old IS NOT DISTINCT FROM p_new THEN
        RETURN '[]'::jsonb;
    END IF;
    RETURN resolution.work_request_json_patch_diff_at(p_old, p_new, '');
END;
$$;

-- Resume context for a fresh harness: latest authorized revision plus
-- the machine-readable diff against the revision last acted on.
CREATE OR REPLACE FUNCTION resolution.work_request_resume_context(
    p_work_request_id uuid,
    p_last_acted_revision_id uuid
)
RETURNS TABLE (
    latest_revision_id uuid,
    latest_revision_number integer,
    latest_snapshot jsonb,
    last_acted_revision_id uuid,
    last_acted_revision_number integer,
    delta jsonb
)
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    v_latest resolution.work_request_revision%ROWTYPE;
    v_last resolution.work_request_revision%ROWTYPE;
    v_last_id uuid;
BEGIN
    IF p_work_request_id IS NULL
       OR NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_work_request_id) THEN
        RAISE EXCEPTION 'work_request_resume_context: request_not_found';
    END IF;

    SELECT * INTO v_latest
      FROM resolution.work_request_revision
     WHERE work_request_id = p_work_request_id
       AND retired_at IS NULL
     ORDER BY revision_number DESC
     LIMIT 1;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_resume_context: revision_not_found';
    END IF;

    v_last_id := p_last_acted_revision_id;

    IF v_last_id IS NULL THEN
        SELECT revision_id INTO v_last_id
          FROM resolution.work_request_claim
         WHERE request_id = p_work_request_id
           AND revision_id IS NOT NULL
         ORDER BY claimed_at DESC
         LIMIT 1;
    END IF;
    IF v_last_id IS NULL THEN
        SELECT revision_id INTO v_last_id
          FROM resolution.work_request_outcome o
          JOIN resolution.work_request_claim c ON c.id = o.claim_id
         WHERE o.request_id = p_work_request_id
           AND c.revision_id IS NOT NULL
         ORDER BY o.created_at DESC
         LIMIT 1;
    END IF;
    IF v_last_id IS NULL THEN
        SELECT id INTO v_last_id
          FROM resolution.work_request_revision
         WHERE work_request_id = p_work_request_id
         ORDER BY revision_number ASC
         LIMIT 1;
    END IF;

    SELECT * INTO v_last
      FROM resolution.work_request_revision WHERE id = v_last_id;

    IF NOT FOUND OR v_last.work_request_id <> p_work_request_id THEN
        RAISE EXCEPTION 'work_request_resume_context: last_acted_revision_mismatch';
    END IF;

    RETURN QUERY
    SELECT v_latest.id, v_latest.revision_number, v_latest.snapshot,
           v_last.id, v_last.revision_number,
           resolution.work_request_json_patch_diff(
               v_last.snapshot, v_latest.snapshot);
END;
$$;

-- 8. Evidence append ------------------------------------------------------

CREATE OR REPLACE FUNCTION resolution.work_request_evidence_append(
    p_work_request_id uuid,
    p_revision_id uuid,
    p_contributor_role text,
    p_contributor text,
    p_evidence_kind text,
    p_evidence_refs jsonb,
    p_idempotency_key text,
    p_source_implementation text,
    p_runtime_route text,
    p_source_identity text
)
RETURNS uuid
LANGUAGE plpgsql
AS $$
DECLARE
    v_rev resolution.work_request_revision%ROWTYPE;
    v_id uuid;
BEGIN
    IF p_source_implementation IS NULL OR btrim(p_source_implementation) = ''
       OR p_runtime_route IS NULL OR btrim(p_runtime_route) = ''
       OR p_source_identity IS NULL OR btrim(p_source_identity) = ''
       OR p_idempotency_key IS NULL OR btrim(p_idempotency_key) = '' THEN
        RAISE EXCEPTION 'work_request_evidence_append: invalid_provenance';
    END IF;
    IF p_work_request_id IS NULL
       OR NOT EXISTS (SELECT 1 FROM resolution.work_request WHERE id = p_work_request_id) THEN
        RAISE EXCEPTION 'work_request_evidence_append: request_not_found';
    END IF;
    IF p_revision_id IS NULL THEN
        RAISE EXCEPTION 'work_request_evidence_append: revision_not_found';
    END IF;
    SELECT * INTO v_rev
      FROM resolution.work_request_revision WHERE id = p_revision_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'work_request_evidence_append: revision_not_found';
    END IF;
    IF v_rev.work_request_id <> p_work_request_id THEN
        RAISE EXCEPTION 'work_request_evidence_append: revision_request_mismatch';
    END IF;
    IF p_contributor_role IS NULL OR btrim(p_contributor_role) = ''
       OR p_contributor IS NULL OR btrim(p_contributor) = '' THEN
        RAISE EXCEPTION 'work_request_evidence_append: invalid_contributor';
    END IF;
    IF p_evidence_refs IS NULL
       OR (jsonb_typeof(p_evidence_refs) = 'array' AND jsonb_array_length(p_evidence_refs) = 0)
       OR (jsonb_typeof(p_evidence_refs) = 'object'
           AND (SELECT count(*) FROM jsonb_object_keys(p_evidence_refs)) = 0) THEN
        RAISE EXCEPTION 'work_request_evidence_append: invalid_evidence_refs';
    END IF;

    INSERT INTO resolution.work_request_evidence
        (work_request_id, revision_id, contributor_role, contributor,
         evidence_kind, evidence_refs, idempotency_key)
    VALUES
        (p_work_request_id, p_revision_id, btrim(p_contributor_role),
         btrim(p_contributor),
         COALESCE(NULLIF(btrim(COALESCE(p_evidence_kind, '')), ''), 'analysis'),
         p_evidence_refs, btrim(p_idempotency_key))
    ON CONFLICT (work_request_id, idempotency_key) DO NOTHING
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        SELECT id INTO v_id
          FROM resolution.work_request_evidence
         WHERE work_request_id = p_work_request_id
           AND idempotency_key = btrim(p_idempotency_key);
    END IF;
    RETURN v_id;
END;
$$;

COMMIT;
