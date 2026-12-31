package org.nexus.solscript.dispatch;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.AssistanceOutcome;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.IncidentEdgeRecord;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SnapshotFrame;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.WorkRequestSnapshot;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.stereotype.Repository;

import javax.sql.DataSource;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.UUID;

/**
 * Single-snapshot REPEATABLE READ read-only PostgreSQL reader for GS-05.
 * Never converts a SQL/read error into an empty dependency set.
 */
@Repository
public class PgDispatchEligibilityRepository {

    private static final Instant PG_INFINITY_THRESHOLD = Instant.parse("294276-01-01T00:00:00Z");

    private final ObjectProvider<DataSource> dataSourceProvider;
    private final ObjectMapper objectMapper;

    public PgDispatchEligibilityRepository(
        ObjectProvider<DataSource> dataSourceProvider,
        ObjectProvider<ObjectMapper> objectMapperProvider
    ) {
        this.dataSourceProvider = dataSourceProvider;
        this.objectMapper = objectMapperProvider.getIfAvailable(ObjectMapper::new);
    }

    public SnapshotFrame readSnapshot(String workRequestId, Instant validAt, Instant recordedCutoff) {
        DataSource dataSource = dataSourceProvider.getIfAvailable();
        if (dataSource == null) {
            return new SnapshotFrame(
                workRequestId, null, validAt, recordedCutoff,
                null, "NONE", false, -1, List.of(), "DATASOURCE_UNAVAILABLE"
            );
        }
        UUID subjectUuid;
        try {
            subjectUuid = UUID.fromString(workRequestId);
        } catch (IllegalArgumentException e) {
            return new SnapshotFrame(
                workRequestId, null, validAt, recordedCutoff,
                null, "REPEATABLE_READ", false, -1, List.of(), "INVALID_UUID"
            );
        }

        try (Connection conn = dataSource.getConnection()) {
            boolean prevAutoCommit = conn.getAutoCommit();
            int prevIso = conn.getTransactionIsolation();
            boolean prevReadOnly = conn.isReadOnly();
            try {
                conn.setAutoCommit(false);
                conn.setReadOnly(true);
                conn.setTransactionIsolation(Connection.TRANSACTION_REPEATABLE_READ);

                String snapshotId = querySnapshotId(conn);
                WorkRequestSnapshot subject = queryWorkRequest(conn, subjectUuid, validAt, recordedCutoff);
                int expectedCount = queryIncidentEdgeCount(conn, subjectUuid);
                List<IncidentEdgeRecord> edges = queryIncidentEdges(conn, subjectUuid, validAt, recordedCutoff);

                conn.commit();
                return new SnapshotFrame(
                    workRequestId,
                    subject,
                    validAt,
                    recordedCutoff,
                    snapshotId,
                    "REPEATABLE_READ",
                    true,
                    expectedCount,
                    edges,
                    null
                );
            } catch (SQLException e) {
                try {
                    conn.rollback();
                } catch (SQLException ignored) {
                    // Preserve original error
                }
                return new SnapshotFrame(
                    workRequestId, null, validAt, recordedCutoff,
                    null, "REPEATABLE_READ", false, -1, List.of(), e.getSQLState() + ":" + e.getMessage()
                );
            } finally {
                try {
                    conn.setReadOnly(prevReadOnly);
                    conn.setTransactionIsolation(prevIso);
                    conn.setAutoCommit(prevAutoCommit);
                } catch (SQLException ignored) {
                    // Connection pool will reset/evict if needed
                }
            }
        } catch (SQLException e) {
            return new SnapshotFrame(
                workRequestId, null, validAt, recordedCutoff,
                null, "REPEATABLE_READ", false, -1, List.of(), "CONNECTION_ERROR:" + e.getMessage()
            );
        }
    }

    private String querySnapshotId(Connection conn) throws SQLException {
        try (PreparedStatement ps = conn.prepareStatement("SELECT pg_current_snapshot()::text");
             ResultSet rs = ps.executeQuery()) {
            return rs.next() ? rs.getString(1) : null;
        }
    }

    private WorkRequestSnapshot queryWorkRequest(
        Connection conn,
        UUID id,
        Instant validAt,
        Instant recordedCutoff
    ) throws SQLException {
        String sql = """
            SELECT id, business_status, context, constraints, recorded_on_dt, updated_at
            FROM resolution.work_request
            WHERE id = ?
              AND valid_from <= ?
              AND (valid_until IS NULL OR valid_until > ?)
              AND recorded_on_dt <= ?
              AND (recorded_until_dt IS NULL OR recorded_until_dt > ?)
            ORDER BY recorded_on_dt DESC
            LIMIT 1
            """;
        Timestamp tsValid = Timestamp.from(validAt);
        Timestamp tsCutoff = Timestamp.from(recordedCutoff);
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setObject(1, id);
            ps.setTimestamp(2, tsValid);
            ps.setTimestamp(3, tsValid);
            ps.setTimestamp(4, tsCutoff);
            ps.setTimestamp(5, tsCutoff);
            try (ResultSet rs = ps.executeQuery()) {
                if (!rs.next()) {
                    return new WorkRequestSnapshot(id.toString(), null, null, false, true, false, false, null);
                }
                String status = rs.getString("business_status");
                String contextJson = rs.getString("context");
                String constraintsJson = rs.getString("constraints");
                Timestamp recTs = rs.getTimestamp("recorded_on_dt");
                String revision = extractJsonText(contextJson, "revision");
                if (revision == null) {
                    Timestamp upd = rs.getTimestamp("updated_at");
                    revision = upd != null ? upd.toInstant().toString() : "rev-0";
                }
                boolean waitingForHelp = extractJsonBool(contextJson, "waiting_for_help")
                    || extractJsonBool(constraintsJson, "waiting_for_help");
                boolean budgetHold = extractJsonBool(contextJson, "budget_hold")
                    || extractJsonBool(constraintsJson, "budget_hold");
                return new WorkRequestSnapshot(
                    id.toString(),
                    status,
                    revision,
                    true,
                    true,
                    waitingForHelp,
                    budgetHold,
                    recTs != null ? recTs.toInstant() : null
                );
            }
        }
    }

    private int queryIncidentEdgeCount(Connection conn, UUID subjectId) throws SQLException {
        String sql = """
            SELECT count(*)::int
            FROM resolution.work_request_edge
            WHERE parent_work_request_id = ? OR child_work_request_id = ?
            """;
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setObject(1, subjectId);
            ps.setObject(2, subjectId);
            try (ResultSet rs = ps.executeQuery()) {
                return rs.next() ? rs.getInt(1) : 0;
            }
        }
    }

    private List<IncidentEdgeRecord> queryIncidentEdges(
        Connection conn,
        UUID subjectId,
        Instant validAt,
        Instant recordedCutoff
    ) throws SQLException {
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

                    Instant validFrom = vfTs != null ? vfTs.toInstant() : null;
                    Instant validUntil = normalizeInfinity(vuTs);
                    Instant recordedOn = createdTs != null ? createdTs.toInstant() : null;
                    boolean assistanceEdge = extractJsonBool(metaJson, "assistance")
                        || "assistance".equalsIgnoreCase(extractJsonText(metaJson, "kind"));

                    WorkRequestSnapshot childSnap = null;
                    AssistanceOutcome outcome = null;
                    if (subjectId.equals(parentId) && childId != null) {
                        childSnap = queryWorkRequest(conn, childId, validAt, recordedCutoff);
                        if (assistanceEdge) {
                            outcome = queryLatestOutcome(conn, childId, recordedCutoff);
                        }
                    }

                    out.add(new IncidentEdgeRecord(
                        edgeId != null ? edgeId.toString() : null,
                        parentId != null ? parentId.toString() : null,
                        childId != null ? childId.toString() : null,
                        edgeType,
                        validFrom,
                        validUntil,
                        recordedOn,
                        assistanceEdge,
                        childSnap,
                        outcome
                    ));
                }
            }
        }
        return out;
    }

    private AssistanceOutcome queryLatestOutcome(Connection conn, UUID childId, Instant recordedCutoff)
        throws SQLException {
        String sql = """
            SELECT role, evidence
            FROM resolution.work_request_outcome
            WHERE request_id = ?
              AND created_at <= ?
            ORDER BY created_at DESC
            LIMIT 1
            """;
        try (PreparedStatement ps = conn.prepareStatement(sql)) {
            ps.setObject(1, childId);
            ps.setTimestamp(2, Timestamp.from(recordedCutoff));
            try (ResultSet rs = ps.executeQuery()) {
                if (!rs.next()) {
                    return null;
                }
                String role = rs.getString("role");
                String ev = rs.getString("evidence");
                return new AssistanceOutcome(
                    role,
                    extractJsonText(ev, "disposition"),
                    extractJsonText(ev, "decision"),
                    extractJsonText(ev, "authorized_decision_receipt_id"),
                    extractJsonText(ev, "matching_refinement_revision")
                );
            }
        }
    }

    private Instant normalizeInfinity(Timestamp ts) {
        if (ts == null) {
            return null;
        }
        Instant inst = ts.toInstant();
        // PostgreSQL 'infinity' maps to PGStatement.DATE_POSITIVE_INFINITY (year 294276+)
        return inst.isAfter(PG_INFINITY_THRESHOLD) ? null : inst;
    }

    private String extractJsonText(String json, String key) {
        if (json == null || json.isBlank()) {
            return null;
        }
        try {
            JsonNode node = objectMapper.readTree(json);
            JsonNode val = node.get(key);
            return (val != null && !val.isNull()) ? val.asText() : null;
        } catch (Exception e) {
            return null;
        }
    }

    private boolean extractJsonBool(String json, String key) {
        if (json == null || json.isBlank()) {
            return false;
        }
        try {
            JsonNode node = objectMapper.readTree(json);
            JsonNode val = node.get(key);
            return val != null && val.asBoolean(false);
        } catch (Exception e) {
            return false;
        }
    }
}
