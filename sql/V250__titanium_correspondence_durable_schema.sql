-- V250 — Titanium JVM Correspondence durable storage (NC-01..NC-08)
--
-- Review notes
-- * This migration is storage-only. It does not enroll peers, grant authority,
--   commission work, or modify any existing receipt/evidence stream.
-- * Every protocol artifact is append-only. Corrections, retries, reassessments,
--   adoptions, and closures are represented by new rows.
-- * SHA-256 values are persisted with the repository convention `sha256:<hex>`.
-- * The canonical/raw pair is retained everywhere an ingress or package digest
--   is relevant; a canonical digest alone is never sufficient for quarantine.
-- * Apply only after explicit operator approval. No production database was
--   contacted while authoring or validating this file.

BEGIN;

CREATE SCHEMA IF NOT EXISTS correspondence;

CREATE OR REPLACE FUNCTION correspondence.forbid_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'correspondence.% is append-only: % blocked for row %',
        TG_TABLE_NAME, TG_OP, OLD.id USING ERRCODE = 'restrict_violation';
END;
$$;

CREATE TABLE IF NOT EXISTS correspondence.messages (
    id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    origin_id                  text NOT NULL,
    message_id                 text NOT NULL,
    envelope_version           text NOT NULL,
    target_instance            text NOT NULL,
    sent_at                    timestamptz NOT NULL,
    kind                       text NOT NULL CHECK (kind IN
        ('observation_report','correction','retraction','inquiry','inquiry_response',
         'spec_package','discrepancy_referral')),
    classification             text,
    canonicalization_version   text NOT NULL,
    canonical_digest            text NOT NULL CHECK (canonical_digest ~ '^sha256:[0-9a-f]{64}$'),
    raw_digest                  text NOT NULL CHECK (raw_digest ~ '^sha256:[0-9a-f]{64}$'),
    body                       jsonb NOT NULL,
    state                      text NOT NULL DEFAULT 'stored' CHECK (state IN
        ('stored','replayed','quarantined_collision','unresolved_predecessor')),
    recorded_at                timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (origin_id, message_id),
    UNIQUE (id, origin_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_correspondence_messages_origin_recorded
    ON correspondence.messages (origin_id, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_correspondence_messages_canonical_digest
    ON correspondence.messages (canonical_digest);

CREATE TABLE IF NOT EXISTS correspondence.delivery_attempts (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    message_id         uuid NOT NULL REFERENCES correspondence.messages(id) ON DELETE RESTRICT,
    adapter             text NOT NULL CHECK (adapter IN ('rest','mcp','file')),
    attempt_number      integer NOT NULL CHECK (attempt_number > 0),
    attempt_id          text NOT NULL,
    caller_origin       text NOT NULL,
    received_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    outcome             text NOT NULL DEFAULT 'accepted' CHECK (outcome IN ('accepted','replayed','quarantined','rejected')),
    UNIQUE (message_id, adapter, attempt_number),
    UNIQUE (message_id, adapter, attempt_id)
);
CREATE INDEX IF NOT EXISTS idx_correspondence_delivery_attempts_message
    ON correspondence.delivery_attempts (message_id, adapter, attempt_number DESC);

CREATE TABLE IF NOT EXISTS correspondence.receipts (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    receipt_id            text NOT NULL UNIQUE,
    message_id            uuid NOT NULL REFERENCES correspondence.messages(id) ON DELETE RESTRICT,
    origin_id             text NOT NULL,
    external_message_id   text NOT NULL,
    canonical_digest      text NOT NULL CHECK (canonical_digest ~ '^sha256:[0-9a-f]{64}$'),
    raw_digest             text NOT NULL CHECK (raw_digest ~ '^sha256:[0-9a-f]{64}$'),
    state                 text NOT NULL CHECK (state IN
        ('stored','replayed','quarantined_collision','unresolved_predecessor')),
    replayed              boolean NOT NULL DEFAULT false,
    replay_of_receipt_id  uuid REFERENCES correspondence.receipts(id) ON DELETE RESTRICT,
    delivery_count        integer NOT NULL DEFAULT 1 CHECK (delivery_count > 0),
    lineage_chain         jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(lineage_chain) = 'array'),
    receipt_only          boolean NOT NULL DEFAULT true CHECK (receipt_only),
    direct_dots_advertised boolean NOT NULL DEFAULT false CHECK (NOT direct_dots_advertised),
    recorded_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (origin_id, external_message_id, canonical_digest, raw_digest)
);
CREATE INDEX IF NOT EXISTS idx_correspondence_receipts_origin_message
    ON correspondence.receipts (origin_id, external_message_id, recorded_at DESC);

CREATE TABLE IF NOT EXISTS correspondence.collision_quarantine (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    origin_id             text NOT NULL,
    external_message_id   text NOT NULL,
    existing_message_id   uuid REFERENCES correspondence.messages(id) ON DELETE RESTRICT,
    existing_canonical_digest text NOT NULL CHECK (existing_canonical_digest ~ '^sha256:[0-9a-f]{64}$'),
    existing_raw_digest      text NOT NULL CHECK (existing_raw_digest ~ '^sha256:[0-9a-f]{64}$'),
    incoming_canonical_digest text NOT NULL CHECK (incoming_canonical_digest ~ '^sha256:[0-9a-f]{64}$'),
    incoming_raw_digest      text NOT NULL CHECK (incoming_raw_digest ~ '^sha256:[0-9a-f]{64}$'),
    adapter               text NOT NULL CHECK (adapter IN ('rest','mcp','file')),
    incoming_body         jsonb NOT NULL,
    detected_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (origin_id, external_message_id, incoming_canonical_digest, incoming_raw_digest)
);

CREATE TABLE IF NOT EXISTS correspondence.lineage_links (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    child_message_id   uuid NOT NULL REFERENCES correspondence.messages(id) ON DELETE RESTRICT,
    parent_message_id  uuid NOT NULL REFERENCES correspondence.messages(id) ON DELETE RESTRICT,
    relation           text NOT NULL CHECK (relation IN ('quotes','supersedes','retracts','corrects')),
    recorded_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (child_message_id <> parent_message_id),
    UNIQUE (child_message_id, parent_message_id, relation)
);
CREATE INDEX IF NOT EXISTS idx_correspondence_lineage_parent
    ON correspondence.lineage_links (parent_message_id, relation);

CREATE TABLE IF NOT EXISTS correspondence.candidate_claims (
    id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    claim_id                 text NOT NULL UNIQUE,
    correspondence_id        uuid NOT NULL REFERENCES correspondence.messages(id) ON DELETE RESTRICT,
    source_root_origin_id    text NOT NULL,
    proposition_key          text NOT NULL,
    scope                    text NOT NULL CHECK (scope IN ('path_observation','host_outage','capability_declaration','general')),
    subject                  text NOT NULL,
    vantage                  text,
    interface_name           text,
    statement                text NOT NULL,
    effective_at             timestamptz NOT NULL,
    recorded_at              timestamptz NOT NULL DEFAULT clock_timestamp(),
    retracted_at             timestamptz,
    retracted_by_message_id  uuid REFERENCES correspondence.messages(id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS idx_correspondence_claims_proposition
    ON correspondence.candidate_claims (proposition_key, effective_at DESC);

CREATE TABLE IF NOT EXISTS correspondence.independent_evidence (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    evidence_id           text NOT NULL UNIQUE,
    witness_root_origin_id text NOT NULL,
    source_correspondence_id uuid REFERENCES correspondence.messages(id) ON DELETE RESTRICT,
    proposition_key       text NOT NULL,
    scope                 text NOT NULL CHECK (scope IN ('path_observation','host_outage','capability_declaration','general')),
    subject               text NOT NULL,
    vantage               text,
    interface_name        text,
    polarity              text NOT NULL CHECK (polarity IN ('SUPPORTS','CONTRADICTS')),
    authority_weight      numeric(12,6) NOT NULL DEFAULT 1 CHECK (authority_weight >= 0),
    effective_at          timestamptz NOT NULL,
    recorded_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    readable              boolean NOT NULL DEFAULT true,
    witness_digest        text NOT NULL CHECK (witness_digest ~ '^sha256:[0-9a-f]{64}$'),
    UNIQUE (witness_root_origin_id, proposition_key, witness_digest)
);
CREATE INDEX IF NOT EXISTS idx_correspondence_evidence_proposition
    ON correspondence.independent_evidence (proposition_key, effective_at DESC);

CREATE TABLE IF NOT EXISTS correspondence.framed_assessments (
    id                         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    assessment_id              text NOT NULL UNIQUE,
    claim_id                   text NOT NULL REFERENCES correspondence.candidate_claims(claim_id) ON DELETE RESTRICT,
    proposition_key            text NOT NULL,
    frame                      jsonb NOT NULL,
    verdict                    text NOT NULL CHECK (verdict IN ('SUPPORTED','REFUTED','UNDETERMINED','CONFLICTING','INAPPLICABLE')),
    valid_at                   timestamptz NOT NULL,
    recorded_cutoff            timestamptz NOT NULL,
    independent_supporting_count integer NOT NULL DEFAULT 0 CHECK (independent_supporting_count >= 0),
    independent_contrary_count integer NOT NULL DEFAULT 0 CHECK (independent_contrary_count >= 0),
    echoes_ignored             integer NOT NULL DEFAULT 0 CHECK (echoes_ignored >= 0),
    out_of_frame_count         integer NOT NULL DEFAULT 0 CHECK (out_of_frame_count >= 0),
    unreadable_count           integer NOT NULL DEFAULT 0 CHECK (unreadable_count >= 0),
    reasons                    jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(reasons) = 'array'),
    operational_effects        integer NOT NULL DEFAULT 0 CHECK (operational_effects = 0),
    assessment_digest          text NOT NULL CHECK (assessment_digest ~ '^sha256:[0-9a-f]{64}$'),
    recorded_at                timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS correspondence.specification_packages (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    package_id            text NOT NULL UNIQUE,
    source_instance       text NOT NULL,
    as_of_cutoff          timestamptz NOT NULL,
    canonicalization_version text NOT NULL,
    source_digest         text NOT NULL CHECK (source_digest ~ '^sha256:[0-9a-f]{64}$'),
    original_bytes_digest text NOT NULL CHECK (original_bytes_digest ~ '^sha256:[0-9a-f]{64}$'),
    recorded_at           timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS correspondence.package_versions (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    package_id            uuid NOT NULL REFERENCES correspondence.specification_packages(id) ON DELETE RESTRICT,
    revision              integer NOT NULL CHECK (revision > 0),
    package_digest        text NOT NULL CHECK (package_digest ~ '^sha256:[0-9a-f]{64}$'),
    canonicalization_version text NOT NULL,
    state                 text NOT NULL CHECK (state IN ('received','integrity_checked','understood','quarantined','incomplete')),
    required_items        integer NOT NULL CHECK (required_items >= 0),
    verified_items        integer NOT NULL CHECK (verified_items >= 0),
    unresolved_required   integer NOT NULL CHECK (unresolved_required >= 0),
    ruling_accounted      boolean NOT NULL DEFAULT false,
    recorded_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (package_id, revision),
    UNIQUE (package_id, package_digest),
    UNIQUE (id, package_id)
);

CREATE TABLE IF NOT EXISTS correspondence.package_items (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    package_version_id    uuid NOT NULL,
    package_id            uuid NOT NULL,
    source_instance       text NOT NULL,
    stable_id             text NOT NULL,
    kind                  text NOT NULL CHECK (kind IN ('specification','governing_decision','doctrine','predicate','supersession','evidence_ref')),
    revision              integer NOT NULL CHECK (revision > 0),
    canonicalization_version text NOT NULL,
    item_digest           text NOT NULL CHECK (item_digest ~ '^sha256:[0-9a-f]{64}$'),
    required              boolean NOT NULL,
    depends_on            jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(depends_on) = 'array'),
    withheld              boolean NOT NULL DEFAULT false,
    payload               jsonb,
    recorded_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (package_version_id, package_id) REFERENCES correspondence.package_versions(id, package_id) ON DELETE RESTRICT,
    UNIQUE (package_version_id, stable_id)
);

CREATE TABLE IF NOT EXISTS correspondence.local_adoption_decisions (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    decision_id           text NOT NULL UNIQUE,
    package_version_id    uuid NOT NULL REFERENCES correspondence.package_versions(id) ON DELETE RESTRICT,
    decision              text NOT NULL CHECK (decision IN ('accepted','declined')),
    decided_by            text NOT NULL,
    rationale             text NOT NULL,
    decided_at            timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (package_version_id, decision_id)
);

CREATE TABLE IF NOT EXISTS correspondence.compatibility_inputs (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    input_id              text NOT NULL UNIQUE,
    peer_id               text NOT NULL,
    store_id              text NOT NULL,
    artifact_digest       text NOT NULL CHECK (artifact_digest ~ '^sha256:[0-9a-f]{64}$'),
    governing_decision_ids jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(governing_decision_ids) = 'array'),
    blocked_by_direction  text NOT NULL CHECK (blocked_by_direction IN ('blocker_to_blocked','blocked_to_blocker','omitted')),
    temporal_convention   text NOT NULL CHECK (temporal_convention IN ('half_open_utc','closed_local')),
    mapping_accepted      boolean NOT NULL,
    provider_tech         text,
    independent_evidence boolean NOT NULL,
    evidence_captured_at  timestamptz NOT NULL,
    input_digest          text NOT NULL CHECK (input_digest ~ '^sha256:[0-9a-f]{64}$'),
    recorded_at           timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS correspondence.compatibility_comparisons (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    comparison_id         text NOT NULL UNIQUE,
    input_a_id            uuid NOT NULL REFERENCES correspondence.compatibility_inputs(id) ON DELETE RESTRICT,
    input_b_id            uuid NOT NULL REFERENCES correspondence.compatibility_inputs(id) ON DELETE RESTRICT,
    as_of_cutoff          timestamptz NOT NULL,
    content_matched       boolean NOT NULL,
    governing_context_matched boolean NOT NULL,
    mapping_accepted      boolean NOT NULL,
    conformance_status    text NOT NULL CHECK (conformance_status IN ('CONFORMING','SEMANTIC_DISCREPANCY','BEHAVIOR_MISMATCH','IMPLEMENTATION_UNVERIFIED','INCOMPLETE_EVIDENCE')),
    first_incompatible_obligation text,
    counterexample        jsonb,
    independent_stores    integer NOT NULL CHECK (independent_stores >= 0),
    expected_cases        integer NOT NULL CHECK (expected_cases >= 0),
    compared_cases        integer NOT NULL CHECK (compared_cases >= 0),
    unresolved_cases      integer NOT NULL CHECK (unresolved_cases >= 0),
    behavior_differences  integer NOT NULL CHECK (behavior_differences >= 0),
    independent_evidence boolean NOT NULL,
    axes                  jsonb NOT NULL,
    comparison_digest     text NOT NULL CHECK (comparison_digest ~ '^sha256:[0-9a-f]{64}$'),
    recorded_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (input_a_id <> input_b_id)
);

CREATE TABLE IF NOT EXISTS correspondence.compatibility_observations (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    comparison_id         uuid NOT NULL REFERENCES correspondence.compatibility_comparisons(id) ON DELETE RESTRICT,
    input_id              uuid NOT NULL REFERENCES correspondence.compatibility_inputs(id) ON DELETE RESTRICT,
    case_id               text NOT NULL,
    veto                  boolean NOT NULL,
    reason_code           text NOT NULL,
    evidence_ref          text,
    recorded_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (comparison_id, input_id, case_id)
);

CREATE TABLE IF NOT EXISTS correspondence.gestalt_findings (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    finding_id            text NOT NULL UNIQUE,
    finding_key           text NOT NULL UNIQUE,
    normalized_obligation text NOT NULL,
    affected_subject      text NOT NULL,
    comparison_frame      text NOT NULL,
    policy_version        text NOT NULL,
    classification        text NOT NULL CHECK (classification IN ('path_observation','host_unavailability','incomplete_evidence','contract_violation')),
    status                text NOT NULL DEFAULT 'open' CHECK (status IN ('open','closed')),
    source_lineage_kept   boolean NOT NULL DEFAULT true CHECK (source_lineage_kept),
    automatic_jobs        integer NOT NULL DEFAULT 0 CHECK (automatic_jobs = 0),
    automatic_work        integer NOT NULL DEFAULT 0 CHECK (automatic_work = 0),
    grant_changes         integer NOT NULL DEFAULT 0 CHECK (grant_changes = 0),
    echo_amplification    integer NOT NULL DEFAULT 0 CHECK (echo_amplification = 0),
    unsupported_closures  integer NOT NULL DEFAULT 0 CHECK (unsupported_closures = 0),
    created_at            timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS correspondence.gestalt_occurrences (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    finding_id            uuid NOT NULL REFERENCES correspondence.gestalt_findings(id) ON DELETE RESTRICT,
    source_message_id    uuid NOT NULL REFERENCES correspondence.messages(id) ON DELETE RESTRICT,
    source_peer_path      text NOT NULL,
    source_root_origin_id text NOT NULL,
    recorded_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (finding_id, source_message_id, source_peer_path)
);
CREATE INDEX IF NOT EXISTS idx_correspondence_gestalt_occurrences_root
    ON correspondence.gestalt_occurrences (source_root_origin_id, recorded_at DESC);

CREATE TABLE IF NOT EXISTS correspondence.gestalt_reassessments (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    finding_id            uuid NOT NULL REFERENCES correspondence.gestalt_findings(id) ON DELETE RESTRICT,
    verdict               text NOT NULL,
    reason                text NOT NULL,
    recorded_at           timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS correspondence.gestalt_closures (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    finding_id            uuid NOT NULL REFERENCES correspondence.gestalt_findings(id) ON DELETE RESTRICT,
    reviewer_id           text NOT NULL,
    decision_id           text NOT NULL,
    replay_verified       boolean NOT NULL CHECK (replay_verified),
    closed_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (finding_id, decision_id)
);

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'messages','delivery_attempts','receipts','collision_quarantine','lineage_links',
        'candidate_claims','independent_evidence','framed_assessments',
        'specification_packages','package_versions','package_items','local_adoption_decisions',
        'compatibility_inputs','compatibility_comparisons','compatibility_observations',
        'gestalt_findings','gestalt_occurrences','gestalt_reassessments','gestalt_closures'
    ] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS trg_%I_append_only ON correspondence.%I', t, t);
        EXECUTE format('CREATE TRIGGER trg_%I_append_only BEFORE UPDATE OR DELETE ON correspondence.%I FOR EACH ROW EXECUTE FUNCTION correspondence.forbid_mutation()', t, t);
    END LOOP;
END;
$$;

COMMENT ON SCHEMA correspondence IS
    'Titanium JVM Correspondence durable protocol state; append-only, non-commissioning, and independent of legacy receipt stores';
COMMENT ON TABLE correspondence.collision_quarantine IS
    'Quarantines origin/message identity collisions while retaining both canonical and raw digests';
COMMENT ON TABLE correspondence.compatibility_comparisons IS
    'Immutable comparison result bound to two persisted assessed inputs and an as-of cutoff';
COMMENT ON TABLE correspondence.gestalt_findings IS
    'Deduplicated non-commissioning finding; occurrences retain every source path without echo amplification';

COMMIT;
