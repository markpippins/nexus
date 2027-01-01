package org.nexus.solscript.commit;

import com.fasterxml.jackson.core.JsonGenerator;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.JsonSerializer;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.SerializationFeature;
import com.fasterxml.jackson.databind.SerializerProvider;
import com.fasterxml.jackson.databind.module.SimpleModule;
import org.nexus.solscript.commit.GovernedDispatchModels.AuthorityGrant;
import org.nexus.solscript.commit.GovernedDispatchModels.CommitOutcome;
import org.nexus.solscript.commit.GovernedDispatchModels.DispatchPolicyConfig;
import org.nexus.solscript.commit.GovernedDispatchModels.GovernedDispatchReceipt;
import org.nexus.solscript.commit.GovernedDispatchModels.GovernedDispatchRequest;
import org.nexus.solscript.dispatch.DispatchEdgeVocabulary;
import org.nexus.solscript.dispatch.DispatchEligibilityEvaluator;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.AssistanceOutcome;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.DispatchEligibilityExplanation;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.Disposition;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.IncidentEdgeRecord;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SnapshotFrame;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.WorkRequestSnapshot;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Service;

import javax.sql.DataSource;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.UUID;

/**
 * GS-07 Host-owned transactional effect committer for WorkRequest APPROVED -> DISPATCHED.
 *
 * Guarantees:
 * - Single atomic PostgreSQL transaction updating resolution.work_request,
 *   inserting durable receipt in resolution.receipt, and recording idempotency in
 *   resolution.work_request_dispense_idempotency (V249).
 * - Survives lost response, restart, duplicate delivery, and concurrent races with
 *   exactly ONE logical effect and ONE recoverable receipt.
 * - Zero calls to external engineering helpers or fleet endpoints.
 */
@Service
public class GovernedDispatchCommitter {

    public static final String PRODUCER_ID = "nexus-core-jvm";
    private static final Instant PG_INFINITY_THRESHOLD = Instant.parse("9999-01-01T00:00:00Z");

    private final ObjectProvider<DataSource> dataSourceProvider;
    private final GovernedDispatchPolicyStore policyStore;
    private final DispatchEligibilityEvaluator evaluator = new DispatchEligibilityEvaluator();
    private final ObjectMapper mapper;

    @Autowired
    public GovernedDispatchCommitter(
        ObjectProvider<DataSource> dataSourceProvider,
        GovernedDispatchPolicyStore policyStore
    ) {
        this.dataSourceProvider = dataSourceProvider;
        this.policyStore = policyStore;
        this.mapper = createMapper();
    }

    private static ObjectMapper createMapper() {
        ObjectMapper m = new ObjectMapper();
        SimpleModule mod = new SimpleModule();
        mod.addSerializer(Instant.class, new JsonSerializer<>() {
            @Override
            public void serialize(Instant value, JsonGenerator gen, SerializerProvider serializers) throws java.io.IOException {
                gen.writeString(value.toString());
            }
        });
        m.registerModule(mod);
        m.configure(SerializationFeature.ORDER_MAP_ENTRIES_BY_KEYS, true);
        m.configure(SerializationFeature.WRITE_DATES_AS_TIMESTAMPS, false);
        return m;
    }

    public static String computeAuthorityFingerprint(
        String workRequestId,
        AuthorityGrant authority,
        String expectedRevision,
        DispatchPolicyConfig policy
    ) {
        String role = authority != null ? authority.role() : "";
        String scope = authority != null ? authority.scope() : "";
        return DispatchEdgeVocabulary.sha256Hex(
            "wr=" + workRequestId
            + "|role=" + role
            + "|scope=" + scope
            + "|rev=" + (expectedRevision != null ? expectedRevision : "")
            + "|policy=" + policy.policyDigest()
        );
    }

    /**
     * Pure pre-commit decision gate (used both inside live PG transactions and unit tests).
     */
    public GovernedDispatchReceipt evaluatePreCommit(
        GovernedDispatchRequest req,
        DispatchPolicyConfig policy,
        SnapshotFrame snapshot,
        String currentIntent
    ) {
        Instant now = req.validAt() != null ? req.validAt() : Instant.now();
        String fp = computeAuthorityFingerprint(req.workRequestId(), req.authority(), req.expectedRevision(), policy);

        if (req.authority() == null || !req.authority().isCurrentAt(now)) {
            return refused(CommitOutcome.REFUSED_AUTHORITY, 403, req, fp, policy,
                null, null, null, null, List.of("AUTHORITY_MISSING_OR_EXPIRED"));
        }

        WorkRequestSnapshot subj = snapshot != null ? snapshot.subject() : null;
        if (subj == null || !subj.exists() || !subj.readable()) {
            return refused(CommitOutcome.REFUSED_GUARD, 422, req, fp, policy,
                null, null, null, null, List.of("SUBJECT_UNREADABLE"));
        }

        if (policy.requireApprovedStatus() && !"APPROVED".equalsIgnoreCase(subj.businessStatus())) {
            return refused(CommitOutcome.REFUSED_INVALID_STATE, 409, req, fp, policy,
                subj.businessStatus(), subj.businessStatus(), subj.revision(), null,
                List.of("INVALID_STATUS:" + subj.businessStatus()));
        }

        if (req.expectedRevision() != null && !req.expectedRevision().isBlank()
            && !Objects.equals(req.expectedRevision(), subj.revision())) {
            return refused(CommitOutcome.REFUSED_STALE_REVISION, 409, req, fp, policy,
                subj.businessStatus(), subj.businessStatus(), subj.revision(), null,
                List.of("STALE_REVISION:expected=" + req.expectedRevision() + ",actual=" + subj.revision()));
        }

        if (policy.requireNonEmptyIntent() && (currentIntent == null || currentIntent.isBlank())) {
            return refused(CommitOutcome.REFUSED_POLICY, 422, req, fp, policy,
                subj.businessStatus(), subj.businessStatus(), subj.revision(), null,
                List.of("POLICY_REQUIRE_NON_EMPTY_INTENT"));
        }

        DispatchEligibilityExplanation exp = evaluator.evaluate(snapshot);
        if (exp.disposition() != Disposition.ELIGIBLE || !exp.dependencySatisfied()) {
            List<String> reasons = new ArrayList<>();
            reasons.add("GUARD_" + exp.disposition().name());
            reasons.addAll(exp.nonProofReasons());
            exp.blockingEdges().forEach(b -> reasons.add("BLOCKER:" + b.edgeId() + ":" + b.resolutionStatus()));
            return refused(CommitOutcome.REFUSED_GUARD, 422, req, fp, policy,
                subj.businessStatus(), subj.businessStatus(), subj.revision(), exp.explanationDigest(), reasons);
        }

        return new GovernedDispatchReceipt(
            CommitOutcome.COMMITTED,
            200,
            UUID.randomUUID().toString(),
            req.idempotencyKey(),
            fp,
            req.workRequestId(),
            subj.businessStatus(),
            "DISPATCHED",
            subj.revision(),
            policy.policyVersion(),
            policy.policyDigest(),
            exp.explanationDigest(),
            false,
            List.of(),
            now
        );
    }

    public GovernedDispatchReceipt commit(GovernedDispatchRequest req) {
        DispatchPolicyConfig policy = policyStore.current();
        Instant validAt = req.validAt() != null ? req.validAt() : Instant.now();
        Instant cutoff = req.recordedCutoff() != null ? req.recordedCutoff() : validAt;
        String fp = computeAuthorityFingerprint(req.workRequestId(), req.authority(), req.expectedRevision(), policy);

        if (req.idempotencyKey() == null || req.idempotencyKey().isBlank() || req.idempotencyKey().length() > 128) {
            return refused(CommitOutcome.REFUSED_POLICY, 400, req, fp, policy,
                null, null, null, null, List.of("INVALID_IDEMPOTENCY_KEY"));
        }

        DataSource ds = dataSourceProvider != null ? dataSourceProvider.getIfAvailable() : null;
        if (ds == null) {
            return refused(CommitOutcome.UNAVAILABLE, 503, req, fp, policy,
                null, null, null, null, List.of("DATASOURCE_UNAVAILABLE"));
        }

        UUID subjectUuid;
        try {
            subjectUuid = UUID.fromString(req.workRequestId());
        } catch (IllegalArgumentException e) {
            return refused(CommitOutcome.REFUSED_POLICY, 400, req, fp, policy,
                null, null, null, null, List.of("INVALID_WORK_REQUEST_UUID"));
        }

        try (Connection conn = ds.getConnection()) {
            boolean prevAuto = conn.getAutoCommit();
            int prevIso = conn.getTransactionIsolation();
            try {
                conn.setAutoCommit(false);
                conn.setTransactionIsolation(Connection.TRANSACTION_READ_COMMITTED);

                // 1. Check durable idempotency table FIRST (survives restart & lost response)
                GovernedDispatchReceipt existing = lookupIdempotency(conn, req.idempotencyKey(), fp);
                if (existing != null) {
                    conn.commit();
                    return existing;
                }

                // 2. Validate authority before acquiring row lock
                if (req.authority() == null || !req.authority().isCurrentAt(validAt)) {
                    conn.rollback();
                    return refused(CommitOutcome.REFUSED_AUTHORITY, 403, req, fp, policy,
                        null, null, null, null, List.of("AUTHORITY_MISSING_OR_EXPIRED"));
                }

                // 3. Serialize concurrent dispatchers on the target WorkRequest row
                LockedSubject locked = lockSubjectForUpdate(conn, subjectUuid);
                if (locked == null) {
                    conn.rollback();
                    return refused(CommitOutcome.REFUSED_GUARD, 422, req, fp, policy,
                        null, null, null, null, List.of("SUBJECT_NOT_FOUND"));
                }

                // Re-check idempotency after acquiring row lock (handles tight race with same key)
                GovernedDispatchReceipt raced = lookupIdempotency(conn, req.idempotencyKey(), fp);
                if (raced != null) {
                    conn.commit();
                    return raced;
                }

                // 4. Read full incident edge set inside the same locked transaction & evaluate GS-05 + policy
                int expectedCount = queryIncidentEdgeCount(conn, subjectUuid);
                List<IncidentEdgeRecord> edges = queryIncidentEdges(conn, subjectUuid, validAt, cutoff);
                SnapshotFrame frame = new SnapshotFrame(
                    req.workRequestId(), locked.snapshot(), validAt, cutoff,
                    querySnapshotId(conn), "READ_COMMITTED_FOR_UPDATE",
                    true, expectedCount, edges, null
                );

                GovernedDispatchReceipt decision = evaluatePreCommit(req, policy, frame, locked.intent());
                if (decision.outcome() != CommitOutcome.COMMITTED) {
                    conn.rollback();
                    return decision;
                }

                // 5. Commit transition + durable receipt + V249 idempotency row ATOMICALLY
                int updated;
                try (PreparedStatement ps = conn.prepareStatement(
                    "UPDATE resolution.work_request SET business_status = 'DISPATCHED', updated_at = now() "
                        + "WHERE id = ? AND business_status = 'APPROVED'"
                )) {
                    ps.setObject(1, subjectUuid);
                    updated = ps.executeUpdate();
                }
                if (updated != 1) {
                    conn.rollback();
                    return refused(CommitOutcome.REFUSED_INVALID_STATE, 409, req, fp, policy,
                        locked.snapshot().businessStatus(), locked.snapshot().businessStatus(),
                        locked.snapshot().revision(), decision.explanationDigest(),
                        List.of("CONCURRENT_STATE_CHANGE"));
                }

                ensureProducerRegistered(conn);
                insertCanonicalReceipt(conn, decision, req);
                insertIdempotencyRow(conn, decision, req);

                conn.commit();
                return decision;
            } catch (SQLException e) {
                try {
                    conn.rollback();
                } catch (SQLException ignored) {
                    // ignore rollback failure
                }
                // Handle concurrent unique-key race on resolution.work_request_dispense_idempotency
                if ("23505".equals(e.getSQLState())) {
                    GovernedDispatchReceipt raced = recoverByIdempotencyKey(req.idempotencyKey(), fp);
                    if (raced != null) {
                        return raced;
                    }
                }
                return refused(CommitOutcome.UNAVAILABLE, 503, req, fp, policy,
                    null, null, null, null, List.of("SQL_ERROR:" + e.getSQLState() + ":" + e.getMessage()));
            } finally {
                try {
                    conn.setTransactionIsolation(prevIso);
                    conn.setAutoCommit(prevAuto);
                } catch (SQLException ignored) {
                    // ignore
                }
            }
        } catch (SQLException e) {
            return refused(CommitOutcome.UNAVAILABLE, 503, req, fp, policy,
                null, null, null, null, List.of("CONNECTION_ERROR:" + e.getMessage()));
        }
    }

    public GovernedDispatchReceipt getReceiptByIdempotencyKey(String idempotencyKey) {
        return recoverByIdempotencyKey(idempotencyKey, null);
    }

    private GovernedDispatchReceipt recoverByIdempotencyKey(String idempotencyKey, String expectedFingerprint) {
        DataSource ds = dataSourceProvider != null ? dataSourceProvider.getIfAvailable() : null;
        if (ds == null) {
            return null;
        }
        try (Connection conn = ds.getConnection()) {
            return lookupIdempotency(conn, idempotencyKey, expectedFingerprint);
        } catch (SQLException e) {
            return null;
        }
    }

    private GovernedDispatchReceipt lookupIdempotency(Connection conn, String key, String expectedFingerprint)
        throws SQLException {
        String sql = "SELECT authority_fingerprint, response_body FROM resolution.work_request_dispense_idempotency WHERE idempotency_key = ?";
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setString(1, key);
            try (ResultSet rs = ps.executeQuery()) {
                if (!rs.next()) {
                    return null;
                }
                String storedFp = rs.getString("authority_fingerprint");
                String bodyJson = rs.getString("response_body");
                if (expectedFingerprint != null && !Objects.equals(storedFp, expectedFingerprint)) {
                    return new GovernedDispatchReceipt(
                        CommitOutcome.CONFLICT_IDEMPOTENCY_KEY,
                        409,
                        null,
                        key,
                        expectedFingerprint,
                        null,
                        null,
                        null,
                        null,
                        policyStore.current().policyVersion(),
                        policyStore.current().policyDigest(),
                        null,
                        false,
                        List.of("IDEMPOTENCY_KEY_CONFLICT"),
                        Instant.now()
                    );
                }
                return parseStoredReceipt(bodyJson);
            }
        }
    }

    private GovernedDispatchReceipt parseStoredReceipt(String bodyJson) {
        try {
            JsonNode n = mapper.readTree(bodyJson);
            return new GovernedDispatchReceipt(
                CommitOutcome.REPLAYED,
                200,
                textOrNull(n, "receiptId"),
                textOrNull(n, "idempotencyKey"),
                textOrNull(n, "authorityFingerprint"),
                textOrNull(n, "workRequestId"),
                textOrNull(n, "previousStatus"),
                textOrNull(n, "newStatus"),
                textOrNull(n, "subjectRevision"),
                textOrNull(n, "policyVersion"),
                textOrNull(n, "policyDigest"),
                textOrNull(n, "explanationDigest"),
                true,
                List.of(),
                n.hasNonNull("committedAt") ? Instant.parse(n.get("committedAt").asText()) : null
            );
        } catch (Exception e) {
            throw new IllegalStateException("Corrupt stored receipt JSON", e);
        }
    }

    private void ensureProducerRegistered(Connection conn) throws SQLException {
        String sql = """
            INSERT INTO resolution.producer_registry
              (producer_id, name, allowed_kinds, contract_version_min, contract_version_max, state, registered_by)
            VALUES
              (?, 'Nexus Core JVM (GS-07 governed committer)', ARRAY['work_request_decision'], 1, 1, 'active', 'nexus-core-jvm')
            ON CONFLICT (producer_id) DO NOTHING
            """;
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setString(1, PRODUCER_ID);
            ps.executeUpdate();
        }
    }

    private void insertCanonicalReceipt(Connection conn, GovernedDispatchReceipt receipt, GovernedDispatchRequest req)
        throws SQLException {
        String payloadJson = toJson(receipt);
        String refsJson = toJson(Map.of(
            "workRequestId", receipt.workRequestId(),
            "grantId", req.authority().grantId(),
            "role", req.authority().role(),
            "scope", req.authority().scope()
        ));
        String payloadFp = DispatchEdgeVocabulary.sha256Hex(payloadJson);
        String sql = """
            INSERT INTO resolution.receipt
              (id, producer_id, kind, source_system, source_receipt_id, payload_fingerprint, payload, refs,
               contract_version, source_implementation, runtime_route, source_identity, idempotency_key)
            VALUES
              (?::uuid, ?, 'work_request_decision', 'nexus-core-jvm', ?, ?, ?::jsonb, ?::jsonb,
               1, 'jvm-spring', 'POST /api/solscript/dispatch-commit', ?, ?)
            """;
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setString(1, receipt.receiptId());
            ps.setString(2, PRODUCER_ID);
            ps.setString(3, receipt.idempotencyKey());
            ps.setString(4, payloadFp);
            ps.setString(5, payloadJson);
            ps.setString(6, refsJson);
            ps.setString(7, req.authority().grantId());
            ps.setString(8, receipt.idempotencyKey());
            ps.executeUpdate();
        }
    }

    private void insertIdempotencyRow(Connection conn, GovernedDispatchReceipt receipt, GovernedDispatchRequest req)
        throws SQLException {
        String sql = """
            INSERT INTO resolution.work_request_dispense_idempotency
              (idempotency_key, authority_fingerprint, role, scope, request_id, response_status, response_body)
            VALUES
              (?, ?, ?, ?, ?::uuid, 200, ?::jsonb)
            """;
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setString(1, receipt.idempotencyKey());
            ps.setString(2, receipt.authorityFingerprint());
            ps.setString(3, req.authority().role());
            ps.setString(4, req.authority().scope());
            ps.setString(5, receipt.workRequestId());
            ps.setString(6, toJson(receipt));
            ps.executeUpdate();
        }
    }

    private record LockedSubject(WorkRequestSnapshot snapshot, String intent) {}

    private LockedSubject lockSubjectForUpdate(Connection conn, UUID id) throws SQLException {
        String sql = """
            SELECT id, business_status, intent, context, constraints, recorded_on_dt, updated_at
            FROM resolution.work_request
            WHERE id = ?
            FOR UPDATE
            """;
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setObject(1, id);
            try (ResultSet rs = ps.executeQuery()) {
                if (!rs.next()) {
                    return null;
                }
                String status = rs.getString("business_status");
                String intent = rs.getString("intent");
                String ctx = rs.getString("context");
                String cns = rs.getString("constraints");
                Timestamp recTs = rs.getTimestamp("recorded_on_dt");
                String rev = extractJsonText(ctx, "revision");
                if (rev == null) {
                    Timestamp upd = rs.getTimestamp("updated_at");
                    rev = upd != null ? upd.toInstant().toString() : "rev-0";
                }
                boolean wfh = extractJsonBool(ctx, "waiting_for_help") || extractJsonBool(cns, "waiting_for_help");
                boolean bh = extractJsonBool(ctx, "budget_hold") || extractJsonBool(cns, "budget_hold");
                return new LockedSubject(
                    new WorkRequestSnapshot(id.toString(), status, rev, true, true, wfh, bh,
                        recTs != null ? recTs.toInstant() : null),
                    intent
                );
            }
        }
    }

    private String querySnapshotId(Connection conn) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement("SELECT pg_current_snapshot()::text");
             ResultSet rs = ps.executeQuery()) {
            return rs.next() ? rs.getString(1) : null;
        }
    }

    private int queryIncidentEdgeCount(Connection conn, UUID subjectId) throws SQLException {
        String sql = "SELECT count(*)::int FROM resolution.work_request_edge WHERE parent_work_request_id = ? OR child_work_request_id = ?";
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setObject(1, subjectId);
            ps.setObject(2, subjectId);
            try (ResultSet rs = ps.executeQuery()) {
                return rs.next() ? rs.getInt(1) : 0;
            }
        }
    }

    private List<IncidentEdgeRecord> queryIncidentEdges(Connection conn, UUID subjectId, Instant validAt, Instant cutoff)
        throws SQLException {
        String sql = """
            SELECT id, parent_work_request_id, child_work_request_id, edge_type,
                   metadata, created_at, valid_from, valid_until
            FROM resolution.work_request_edge
            WHERE parent_work_request_id = ? OR child_work_request_id = ?
            ORDER BY id
            """;
        List<IncidentEdgeRecord> out = new ArrayList<>();
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setObject(1, subjectId);
            ps.setObject(2, subjectId);
            try (ResultSet rs = ps.executeQuery()) {
                while (rs.next()) {
                    UUID edgeId = (UUID) rs.getObject("id");
                    UUID parentId = (UUID) rs.getObject("parent_work_request_id");
                    UUID childId = (UUID) rs.getObject("child_work_request_id");
                    String edgeType = rs.getString("edge_type");
                    String metaJson = rs.getString("metadata");
                    Timestamp createdTs = rs.getTimestamp("created_at");
                    Timestamp vfTs = rs.getTimestamp("valid_from");
                    Timestamp vuTs = rs.getTimestamp("valid_until");
                    boolean assistance = extractJsonBool(metaJson, "assistance")
                        || "assistance".equalsIgnoreCase(extractJsonText(metaJson, "kind"));
                    WorkRequestSnapshot childSnap = null;
                    AssistanceOutcome outcome = null;
                    if (subjectId.equals(parentId) && childId != null) {
                        childSnap = queryWorkRequest(conn, childId);
                        if (assistance) {
                            outcome = queryLatestOutcome(conn, childId, cutoff);
                        }
                    }
                    out.add(new IncidentEdgeRecord(
                        edgeId != null ? edgeId.toString() : null,
                        parentId != null ? parentId.toString() : null,
                        childId != null ? childId.toString() : null,
                        edgeType,
                        vfTs != null ? vfTs.toInstant() : null,
                        normalizeInfinity(vuTs),
                        createdTs != null ? createdTs.toInstant() : null,
                        assistance,
                        childSnap,
                        outcome
                    ));
                }
            }
        }
        return out;
    }

    private WorkRequestSnapshot queryWorkRequest(Connection conn, UUID id) throws SQLException {
        String sql = "SELECT id, business_status, context, recorded_on_dt, updated_at FROM resolution.work_request WHERE id = ? LIMIT 1";
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setObject(1, id);
            try (ResultSet rs = ps.executeQuery()) {
                if (!rs.next()) {
                    return new WorkRequestSnapshot(id.toString(), null, null, false, true, false, false, null);
                }
                String rev = extractJsonText(rs.getString("context"), "revision");
                if (rev == null) {
                    Timestamp upd = rs.getTimestamp("updated_at");
                    rev = upd != null ? upd.toInstant().toString() : "rev-0";
                }
                Timestamp recTs = rs.getTimestamp("recorded_on_dt");
                return new WorkRequestSnapshot(id.toString(), rs.getString("business_status"), rev, true, true, false, false,
                    recTs != null ? recTs.toInstant() : null);
            }
        }
    }

    private AssistanceOutcome queryLatestOutcome(Connection conn, UUID childId, Instant cutoff) throws SQLException {
        String sql = "SELECT role, evidence FROM resolution.work_request_outcome WHERE request_id = ? AND created_at <= ? ORDER BY created_at DESC LIMIT 1";
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setObject(1, childId);
            ps.setTimestamp(2, Timestamp.from(cutoff));
            try (ResultSet rs = ps.executeQuery()) {
                if (!rs.next()) {
                    return null;
                }
                String ev = rs.getString("evidence");
                return new AssistanceOutcome(
                    rs.getString("role"),
                    extractJsonText(ev, "disposition"),
                    extractJsonText(ev, "decision"),
                    extractJsonText(ev, "authorized_decision_receipt_id"),
                    extractJsonText(ev, "matching_refinement_revision")
                );
            }
        }
    }

    private static GovernedDispatchReceipt refused(
        CommitOutcome outcome, int status, GovernedDispatchRequest req, String fp,
        DispatchPolicyConfig policy, String prevStatus, String newStatus,
        String rev, String expDigest, List<String> reasons
    ) {
        return new GovernedDispatchReceipt(
            outcome, status, null, req.idempotencyKey(), fp, req.workRequestId(),
            prevStatus, newStatus, rev, policy.policyVersion(), policy.policyDigest(),
            expDigest, false, List.copyOf(reasons), null
        );
    }

    private Instant normalizeInfinity(Timestamp ts) {
        if (ts == null) return null;
        Instant inst = ts.toInstant();
        return inst.isAfter(PG_INFINITY_THRESHOLD) ? null : inst;
    }

    private String toJson(Object obj) {
        try {
            return mapper.writeValueAsString(obj);
        } catch (Exception e) {
            throw new IllegalStateException("JSON serialization failed", e);
        }
    }

    private String extractJsonText(String json, String key) {
        if (json == null || json.isBlank()) return null;
        try {
            JsonNode n = mapper.readTree(json);
            return textOrNull(n, key);
        } catch (Exception e) {
            return null;
        }
    }

    private boolean extractJsonBool(String json, String key) {
        if (json == null || json.isBlank()) return false;
        try {
            JsonNode n = mapper.readTree(json).get(key);
            return n != null && n.asBoolean(false);
        } catch (Exception e) {
            return false;
        }
    }

    private static String textOrNull(JsonNode n, String key) {
        JsonNode v = n != null ? n.get(key) : null;
        return (v != null && !v.isNull()) ? v.asText() : null;
    }
}
