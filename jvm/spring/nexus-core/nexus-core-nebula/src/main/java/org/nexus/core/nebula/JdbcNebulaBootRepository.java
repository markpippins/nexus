package org.nexus.core.nebula;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Repository;

import java.sql.Array;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Timestamp;
import java.time.Instant;
import java.time.format.DateTimeFormatter;
import java.time.temporal.ChronoUnit;
import java.util.*;

/**
 * Schema-qualified PostgreSQL JdbcTemplate implementation for Nebula boot-ritual tables.
 * Uses zero new migrations and explicit schema qualifiers (search_path is `execution`).
 */
@Repository
public class JdbcNebulaBootRepository implements NebulaBootPort {

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private final JdbcTemplate jdbc;

    public JdbcNebulaBootRepository(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    private static String isoMillis(Timestamp ts) {
        if (ts == null) return null;
        return DateTimeFormatter.ISO_INSTANT.format(ts.toInstant().truncatedTo(ChronoUnit.MILLIS));
    }

    private static List<String> toStringList(Array arr) throws SQLException {
        if (arr == null) return List.of();
        Object raw = arr.getArray();
        if (raw instanceof Object[] objs) {
            List<String> out = new ArrayList<>(objs.length);
            for (Object o : objs) {
                if (o != null) out.add(String.valueOf(o));
            }
            return out;
        }
        return List.of();
    }

    private static Map<String, Object> mapLease(ResultSet rs) throws SQLException {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("id", String.valueOf(rs.getObject("id")));
        m.put("role", rs.getString("role"));
        m.put("channel", rs.getString("channel"));
        m.put("model", rs.getString("model"));
        m.put("status", rs.getString("status"));
        m.put("budgetUnits", rs.getObject("budget_units"));
        m.put("consumedUnits", rs.getObject("consumed_units"));
        m.put("acquiredAt", isoMillis(rs.getTimestamp("acquired_at")));
        m.put("expiresAt", isoMillis(rs.getTimestamp("expires_at")));
        m.put("releasedAt", isoMillis(rs.getTimestamp("released_at")));
        m.put("releaseReason", rs.getString("release_reason"));
        m.put("scope", rs.getString("scope"));
        m.put("holderSessionId", rs.getString("holder_session_id"));
        return m;
    }

    private static Map<String, Object> mapAgentRecord(ResultSet rs) throws SQLException {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("id", String.valueOf(rs.getObject("id")));
        m.put("recordType", rs.getString("record_type"));
        m.put("role", rs.getString("role"));
        m.put("title", rs.getString("title"));
        m.put("content", rs.getString("content"));
        m.put("tags", toStringList(rs.getArray("tags")));
        m.put("model", rs.getString("model"));
        m.put("createdAt", isoMillis(rs.getTimestamp("created_at")));
        String metaStr = rs.getString("metadata");
        if (metaStr != null && !metaStr.isBlank()) {
            try {
                m.put("metadata", MAPPER.readValue(metaStr, Map.class));
            } catch (Exception ignored) {
                m.put("metadata", Map.of());
            }
        } else {
            m.put("metadata", Map.of());
        }
        return m;
    }

    @Override
    public List<Map<String, Object>> listRoleLeases(String role, String status, String scope, int limit) {
        StringBuilder sql = new StringBuilder(
                "SELECT id, role, channel, model, status, budget_units, consumed_units, " +
                "acquired_at, expires_at, released_at, release_reason, scope, holder_session_id " +
                "FROM tackle.role_leases WHERE 1=1");
        List<Object> args = new ArrayList<>();
        if (role != null && !role.isBlank()) {
            sql.append(" AND role = ?");
            args.add(role);
        }
        if (status != null && !status.isBlank()) {
            sql.append(" AND status = ?");
            args.add(status);
            if ("ACTIVE".equalsIgnoreCase(status)) {
                sql.append(" AND expires_at > now()");
            }
        }
        if (scope != null && !scope.isBlank()) {
            sql.append(" AND COALESCE(scope, 'default') = ?");
            args.add(scope);
        }
        sql.append(" ORDER BY acquired_at DESC LIMIT ?");
        args.add(Math.max(1, Math.min(limit, 100)));
        return jdbc.query(sql.toString(), (rs, i) -> mapLease(rs), args.toArray());
    }

    @Override
    public Map<String, Object> issueRoleLease(
            String role,
            String channel,
            String model,
            int ttlSeconds,
            int budgetUnits,
            String scope,
            String holderSessionId) {
        String normScope = (scope == null || scope.isBlank()) ? "default" : scope.trim();
        String normChannel = (channel == null || channel.isBlank()) ? "interactive" : channel.trim();
        int boundedTtl = Math.max(60, Math.min(ttlSeconds, 86400));
        int boundedBudget = Math.max(1, Math.min(budgetUnits, 1000));
        Instant now = Instant.now().truncatedTo(ChronoUnit.MILLIS);
        Instant expires = now.plusSeconds(boundedTtl);

        // Supersede any existing active lease for the same (role, scope)
        jdbc.update(
                "UPDATE tackle.role_leases SET status = 'RELEASED', released_at = now(), " +
                "release_reason = 'superseded', updated_at = now() " +
                "WHERE role = ? AND COALESCE(scope, 'default') = ? AND status = 'ACTIVE'",
                role, normScope);

        UUID id = UUID.randomUUID();
        return jdbc.queryForObject(
                "INSERT INTO tackle.role_leases " +
                "(id, role, channel, model, window_start, window_end, budget_units, consumed_units, " +
                "status, acquired_at, expires_at, scope, holder_session_id, created_at, updated_at) " +
                "VALUES (?::uuid, ?, ?, ?, ?, ?, ?, 0, 'ACTIVE', ?, ?, ?, ?, now(), now()) " +
                "RETURNING id, role, channel, model, status, budget_units, consumed_units, " +
                "acquired_at, expires_at, released_at, release_reason, scope, holder_session_id",
                (rs, i) -> mapLease(rs),
                id.toString(),
                role,
                normChannel,
                model,
                Timestamp.from(now),
                Timestamp.from(expires),
                boundedBudget,
                Timestamp.from(now),
                Timestamp.from(expires),
                normScope,
                holderSessionId);
    }

    @Override
    public Optional<Map<String, Object>> renewRoleLease(String leaseId, int ttlSeconds, Integer budgetUnits) {
        int boundedTtl = Math.max(60, Math.min(ttlSeconds, 86400));
        Instant expires = Instant.now().truncatedTo(ChronoUnit.MILLIS).plusSeconds(boundedTtl);
        List<Map<String, Object>> rows = jdbc.query(
                "UPDATE tackle.role_leases SET expires_at = ?, window_end = ?, " +
                "budget_units = COALESCE(?, budget_units), updated_at = now() " +
                "WHERE id = ?::uuid AND status = 'ACTIVE' " +
                "RETURNING id, role, channel, model, status, budget_units, consumed_units, " +
                "acquired_at, expires_at, released_at, release_reason, scope, holder_session_id",
                (rs, i) -> mapLease(rs),
                Timestamp.from(expires),
                Timestamp.from(expires),
                budgetUnits,
                leaseId);
        return rows.stream().findFirst();
    }

    @Override
    public Optional<Map<String, Object>> revokeRoleLease(String leaseId, String reason) {
        List<Map<String, Object>> rows = jdbc.query(
                "UPDATE tackle.role_leases SET status = 'RELEASED', released_at = now(), " +
                "release_reason = COALESCE(?, 'revoked'), updated_at = now() " +
                "WHERE id = ?::uuid " +
                "RETURNING id, role, channel, model, status, budget_units, consumed_units, " +
                "acquired_at, expires_at, released_at, release_reason, scope, holder_session_id",
                (rs, i) -> mapLease(rs),
                reason,
                leaseId);
        return rows.stream().findFirst();
    }

    @Override
    public Optional<Map<String, Object>> getInboxPointer(String role, String scope) {
        String normScope = (scope == null || scope.isBlank()) ? "default" : scope.trim();
        List<Map<String, Object>> rows = jdbc.query(
                "SELECT role, scope, pointer, updated_at FROM nebula.role_inbox_pointers " +
                "WHERE role = ? AND scope = ?",
                (rs, i) -> {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("role", rs.getString("role"));
                    m.put("scope", rs.getString("scope"));
                    m.put("pointer", isoMillis(rs.getTimestamp("pointer")));
                    m.put("updatedAt", isoMillis(rs.getTimestamp("updated_at")));
                    m.put("durable", true);
                    return m;
                },
                role, normScope);
        return rows.stream().findFirst();
    }

    @Override
    public Map<String, Object> setInboxPointer(String role, String timestampIso, String scope) {
        String normScope = (scope == null || scope.isBlank()) ? "default" : scope.trim();
        Instant ts = Instant.parse(timestampIso).truncatedTo(ChronoUnit.MILLIS);
        return jdbc.queryForObject(
                "INSERT INTO nebula.role_inbox_pointers (role, scope, pointer, updated_at) " +
                "VALUES (?, ?, ?, now()) " +
                "ON CONFLICT (role, scope) DO UPDATE SET pointer = EXCLUDED.pointer, updated_at = now() " +
                "RETURNING role, scope, pointer, updated_at",
                (rs, i) -> {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("role", rs.getString("role"));
                    m.put("scope", rs.getString("scope"));
                    m.put("pointer", isoMillis(rs.getTimestamp("pointer")));
                    m.put("updatedAt", isoMillis(rs.getTimestamp("updated_at")));
                    m.put("durable", true);
                    return m;
                },
                role, normScope, Timestamp.from(ts));
    }

    @Override
    public List<Map<String, Object>> listInboxPointers(String scope) {
        if (scope != null && !scope.isBlank()) {
            return jdbc.query(
                    "SELECT role, scope, pointer, updated_at FROM nebula.role_inbox_pointers WHERE scope = ? ORDER BY role",
                    (rs, i) -> {
                        Map<String, Object> m = new LinkedHashMap<>();
                        m.put("role", rs.getString("role"));
                        m.put("scope", rs.getString("scope"));
                        m.put("pointer", isoMillis(rs.getTimestamp("pointer")));
                        m.put("updatedAt", isoMillis(rs.getTimestamp("updated_at")));
                        return m;
                    },
                    scope.trim());
        }
        return jdbc.query(
                "SELECT role, scope, pointer, updated_at FROM nebula.role_inbox_pointers ORDER BY role, scope",
                (rs, i) -> {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("role", rs.getString("role"));
                    m.put("scope", rs.getString("scope"));
                    m.put("pointer", isoMillis(rs.getTimestamp("pointer")));
                    m.put("updatedAt", isoMillis(rs.getTimestamp("updated_at")));
                    return m;
                });
    }

    @Override
    public List<Map<String, Object>> listAgentRecords(String role, String tag, String createdAfterIso, int limit) {
        StringBuilder sql = new StringBuilder(
                "SELECT id, record_type, role, title, content, tags, model, metadata, created_at " +
                "FROM nebula.agent_records WHERE 1=1");
        List<Object> args = new ArrayList<>();
        if (role != null && !role.isBlank()) {
            sql.append(" AND role = ?");
            args.add(role);
        }
        if (tag != null && !tag.isBlank()) {
            sql.append(" AND ? = ANY(tags)");
            args.add(tag);
        }
        if (createdAfterIso != null && !createdAfterIso.isBlank()) {
            sql.append(" AND created_at >= ?");
            args.add(Timestamp.from(Instant.parse(createdAfterIso)));
        }
        sql.append(" ORDER BY created_at DESC LIMIT ?");
        args.add(Math.max(1, Math.min(limit, 201)));
        return jdbc.query(sql.toString(), (rs, i) -> mapAgentRecord(rs), args.toArray());
    }

    @Override
    public Optional<Map<String, Object>> getAgentRecord(String id) {
        List<Map<String, Object>> rows = jdbc.query(
                "SELECT id, record_type, role, title, content, tags, model, metadata, created_at " +
                "FROM nebula.agent_records WHERE id = ?::uuid",
                (rs, i) -> mapAgentRecord(rs),
                id);
        return rows.stream().findFirst();
    }

    @Override
    public Map<String, Object> createAgentRecord(
            String role,
            String recordType,
            String title,
            String content,
            List<String> tags,
            String model,
            Map<String, Object> metadata, boolean rolePrivate) {
        UUID id = UUID.randomUUID();
        String[] tagArr = (tags == null ? List.<String>of() : tags).toArray(new String[0]);
        String metaJson;
        try {
            metaJson = MAPPER.writeValueAsString(metadata == null ? Map.of() : metadata);
        } catch (Exception ex) {
            metaJson = "{}";
        }
        return jdbc.queryForObject(
                "INSERT INTO nebula.agent_records " +
                "(id, record_type, role, title, content, tags, model, metadata, level, visibility_scope, created_at) " +
                "VALUES (?::uuid, ?, ?, ?, ?, ?, ?, ?::jsonb, ?, ?, now()) " +
                "RETURNING id, record_type, role, title, content, tags, model, metadata, created_at",
                (rs, i) -> mapAgentRecord(rs),
                id.toString(),
                recordType,
                role,
                title,
                content,
                tagArr,
                model,
                metaJson,
                rolePrivate ? 2 : 1,
                rolePrivate ? role : "all");
    }

    @Override
    public Optional<Map<String, Object>> patchAgentRecord(String id, String title, String content, List<String> tags) {
        String[] tagArr = tags == null ? null : tags.toArray(new String[0]);
        List<Map<String, Object>> rows = jdbc.query(
                "UPDATE nebula.agent_records SET " +
                "title = COALESCE(?, title), content = COALESCE(?, content), tags = COALESCE(?, tags) " +
                "WHERE id = ?::uuid " +
                "RETURNING id, record_type, role, title, content, tags, model, metadata, created_at",
                (rs, i) -> mapAgentRecord(rs),
                title,
                content,
                tagArr,
                id);
        return rows.stream().findFirst();
    }
}
