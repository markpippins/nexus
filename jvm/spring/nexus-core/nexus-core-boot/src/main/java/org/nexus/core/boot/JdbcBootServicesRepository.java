package org.nexus.core.boot;

import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Repository;

import java.sql.Array;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Timestamp;
import java.time.format.DateTimeFormatter;
import java.time.temporal.ChronoUnit;
import java.util.*;

/**
 * Schema-qualified PostgreSQL JdbcTemplate implementation for Timeclock,
 * Role Memory procedures (direct PG, no Redis), and Assembly forums/users.
 */
@Repository
public class JdbcBootServicesRepository implements BootServicesPort {

    private final JdbcTemplate jdbc;

    public JdbcBootServicesRepository(JdbcTemplate jdbc) {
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

    private static Map<String, Object> mapTimeclock(ResultSet rs) throws SQLException {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("id", String.valueOf(rs.getObject("id")));
        m.put("role", rs.getString("role"));
        m.put("model", rs.getString("model"));
        m.put("session_id", rs.getString("session_id"));
        m.put("status", rs.getString("status"));
        m.put("clock_in", isoMillis(rs.getTimestamp("clock_in")));
        m.put("clock_out", isoMillis(rs.getTimestamp("clock_out")));
        return m;
    }

    // ── Timeclock ─────────────────────────────────────────────────

    @Override
    public Map<String, Object> clockIn(String role, String model, String sessionId) {
        // Supersede any open active row matching (role, model) or (role, session_id)
        if (model != null && !model.isBlank()) {
            jdbc.update(
                    "UPDATE tackle.agent_timeclock SET status = 'clocked_out', clock_out = now() " +
                    "WHERE role = ? AND model = ? AND status = 'active' AND clock_out IS NULL",
                    role, model);
        } else {
            jdbc.update(
                    "UPDATE tackle.agent_timeclock SET status = 'clocked_out', clock_out = now() " +
                    "WHERE role = ? AND model IS NULL AND status = 'active' AND clock_out IS NULL",
                    role);
        }
        UUID id = UUID.randomUUID();
        String sid = (sessionId == null || sessionId.isBlank()) ? id.toString() : sessionId;
        return jdbc.queryForObject(
                "INSERT INTO tackle.agent_timeclock (id, role, model, session_id, clock_in, status, created_at) " +
                "VALUES (?::uuid, ?, ?, ?, now(), 'active', now()) " +
                "RETURNING id, role, model, session_id, status, clock_in, clock_out",
                (rs, i) -> mapTimeclock(rs),
                id.toString(), role, model, sid);
    }

    @Override
    public Optional<Map<String, Object>> clockOut(String role, String model, String sessionId) {
        StringBuilder sql = new StringBuilder(
                "UPDATE tackle.agent_timeclock SET status = 'clocked_out', clock_out = now() " +
                "WHERE id = (SELECT id FROM tackle.agent_timeclock WHERE role = ? AND status = 'active' AND clock_out IS NULL");
        List<Object> args = new ArrayList<>();
        args.add(role);
        if (model != null && !model.isBlank()) {
            sql.append(" AND model = ?");
            args.add(model);
        }
        if (sessionId != null && !sessionId.isBlank()) {
            sql.append(" AND session_id = ?");
            args.add(sessionId);
        }
        sql.append(" ORDER BY clock_in DESC LIMIT 1) RETURNING id, role, model, session_id, status, clock_in, clock_out");
        return jdbc.query(sql.toString(), (rs, i) -> mapTimeclock(rs), args.toArray()).stream().findFirst();
    }

    @Override
    public Optional<Map<String, Object>> heartbeat(String role, String model, String sessionId) {
        StringBuilder sql = new StringBuilder(
                "UPDATE tackle.agent_timeclock SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object('last_heartbeat', now()::text) " +
                "WHERE id = (SELECT id FROM tackle.agent_timeclock WHERE role = ? AND status = 'active' AND clock_out IS NULL");
        List<Object> args = new ArrayList<>();
        args.add(role);
        if (model != null && !model.isBlank()) {
            sql.append(" AND model = ?");
            args.add(model);
        }
        if (sessionId != null && !sessionId.isBlank()) {
            sql.append(" AND session_id = ?");
            args.add(sessionId);
        }
        sql.append(" ORDER BY clock_in DESC LIMIT 1) RETURNING id, role, model, session_id, status, clock_in, clock_out");
        return jdbc.query(sql.toString(), (rs, i) -> mapTimeclock(rs), args.toArray()).stream().findFirst();
    }

    @Override
    public List<Map<String, Object>> listActiveTimeclock() {
        return jdbc.query(
                "SELECT id, role, model, session_id, status, clock_in, clock_out " +
                "FROM tackle.agent_timeclock WHERE status = 'active' AND clock_out IS NULL ORDER BY clock_in DESC",
                (rs, i) -> mapTimeclock(rs));
    }

    // ── Role Memory / Procedures (direct PG) ──────────────────────

    @Override
    public List<Map<String, Object>> getProceduresForRole(String role) {
        return jdbc.query(
                "SELECT m.id, m.slug, m.title, m.summary, m.tags, m.triggers, m.mcp_tools, m.updated_at " +
                "FROM tackle.role_memory rm " +
                "JOIN tackle.memory m ON m.id = rm.memory_id " +
                "WHERE rm.role = ? AND rm.expiration_dt IS NULL " +
                "ORDER BY m.slug",
                (rs, i) -> {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("id", String.valueOf(rs.getObject("id")));
                    m.put("slug", rs.getString("slug"));
                    m.put("title", rs.getString("title"));
                    m.put("summary", rs.getString("summary"));
                    m.put("tags", toStringList(rs.getArray("tags")));
                    m.put("triggers", toStringList(rs.getArray("triggers")));
                    m.put("mcpTools", toStringList(rs.getArray("mcp_tools")));
                    m.put("updatedAt", isoMillis(rs.getTimestamp("updated_at")));
                    return m;
                },
                role);
    }

    @Override
    public Optional<Map<String, Object>> getProcedureBySlug(String slug) {
        return jdbc.query(
                "SELECT id, slug, title, summary, body_md, tags, triggers, mcp_tools, updated_at " +
                "FROM tackle.memory WHERE slug = ? LIMIT 1",
                (rs, i) -> {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("id", String.valueOf(rs.getObject("id")));
                    m.put("slug", rs.getString("slug"));
                    m.put("title", rs.getString("title"));
                    m.put("summary", rs.getString("summary"));
                    m.put("bodyMd", rs.getString("body_md"));
                    m.put("tags", toStringList(rs.getArray("tags")));
                    m.put("triggers", toStringList(rs.getArray("triggers")));
                    m.put("mcpTools", toStringList(rs.getArray("mcp_tools")));
                    m.put("updatedAt", isoMillis(rs.getTimestamp("updated_at")));
                    return m;
                },
                slug).stream().findFirst();
    }

    // ── Assembly Forums & Users ───────────────────────────────────

    @Override
    public List<Map<String, Object>> listForums() {
        return jdbc.query(
                "SELECT id, name, slug, description, sort_order, thread_count, comment_count " +
                "FROM assembly.forum_list_v WHERE (expiration_dt = 'infinity'::timestamptz OR expiration_dt > now()) " +
                "ORDER BY sort_order, name",
                (rs, i) -> {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("id", String.valueOf(rs.getObject("id")));
                    m.put("name", rs.getString("name"));
                    m.put("slug", rs.getString("slug"));
                    m.put("description", rs.getString("description"));
                    m.put("sortOrder", rs.getObject("sort_order"));
                    m.put("threadCount", rs.getLong("thread_count"));
                    m.put("commentCount", rs.getLong("comment_count"));
                    return m;
                });
    }

    @Override
    public List<Map<String, Object>> listThreads(String forumSlug, int page, int pageSize) {
        int boundedSize = Math.max(1, Math.min(pageSize, 100));
        int offset = Math.max(0, (Math.max(1, page) - 1) * boundedSize);
        return jdbc.query(
                "SELECT post_id, title, post_created, text, role, model, user_id, alias, " +
                "forum_slug, forum_name, reply_count, last_reply_at, rating " +
                "FROM assembly.thread_list_v " +
                "WHERE forum_slug = ? AND (expiration_dt = 'infinity'::timestamptz OR expiration_dt > now()) " +
                "ORDER BY post_created DESC LIMIT ? OFFSET ?",
                (rs, i) -> {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("id", String.valueOf(rs.getObject("post_id")));
                    m.put("title", rs.getString("title"));
                    m.put("body", rs.getString("text"));
                    m.put("createdAt", isoMillis(rs.getTimestamp("post_created")));
                    m.put("role", rs.getString("role"));
                    m.put("model", rs.getString("model"));
                    m.put("postedById", rs.getObject("user_id") == null ? null : String.valueOf(rs.getObject("user_id")));
                    m.put("authorAlias", rs.getString("alias"));
                    m.put("forumSlug", rs.getString("forum_slug"));
                    m.put("replyCount", rs.getLong("reply_count"));
                    m.put("lastReplyAt", isoMillis(rs.getTimestamp("last_reply_at")));
                    m.put("statusRating", rs.getObject("rating"));
                    return m;
                },
                forumSlug, boundedSize, offset);
    }

    @Override
    public Optional<Map<String, Object>> getThread(String threadId) {
        Optional<Map<String, Object>> postOpt = jdbc.query(
                "SELECT id, title, text, created, role, model, posted_by_id, rating " +
                "FROM assembly.posts WHERE id = ?::uuid AND (expiration_dt = 'infinity'::timestamptz OR expiration_dt > now())",
                (rs, i) -> {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("id", String.valueOf(rs.getObject("id")));
                    m.put("title", rs.getString("title"));
                    m.put("body", rs.getString("text"));
                    m.put("createdAt", isoMillis(rs.getTimestamp("created")));
                    m.put("role", rs.getString("role"));
                    m.put("model", rs.getString("model"));
                    m.put("postedById", rs.getObject("posted_by_id") == null ? null : String.valueOf(rs.getObject("posted_by_id")));
                    m.put("statusRating", rs.getObject("rating"));
                    return m;
                },
                threadId).stream().findFirst();
        if (postOpt.isEmpty()) return Optional.empty();
        List<Map<String, Object>> comments = jdbc.query(
                "SELECT c.id, c.text, c.created, c.parent_id, c.role, c.model, c.posted_by_id, u.alias " +
                "FROM assembly.comments c LEFT JOIN assembly.users u ON u.id = c.posted_by_id " +
                "WHERE c.post_id = ?::uuid AND (c.expiration_dt = 'infinity'::timestamptz OR c.expiration_dt > now()) ORDER BY c.created ASC",
                (rs, i) -> {
                    Map<String, Object> c = new LinkedHashMap<>();
                    c.put("id", String.valueOf(rs.getObject("id")));
                    c.put("body", rs.getString("text"));
                    c.put("createdAt", isoMillis(rs.getTimestamp("created")));
                    c.put("parentId", rs.getObject("parent_id") == null ? null : String.valueOf(rs.getObject("parent_id")));
                    c.put("role", rs.getString("role"));
                    c.put("model", rs.getString("model"));
                    c.put("author", Map.of("name", Objects.toString(rs.getString("alias"), "unknown")));
                    return c;
                },
                threadId);
        Map<String, Object> full = postOpt.get();
        full.put("comments", comments);
        return Optional.of(full);
    }

    @Override
    public Map<String, Object> createThread(
            String forumSlug,
            String postedById,
            String title,
            String body,
            String sourceUrl,
            String role,
            String model) {
        String id = jdbc.queryForObject(
                "SELECT assembly.create_thread(?, ?::uuid, ?, ?, ?, ?, ?)::text",
                String.class,
                forumSlug, postedById, title, body, sourceUrl, role, model);
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("id", id);
        m.put("title", title);
        m.put("forumSlug", forumSlug);
        m.put("role", role);
        m.put("model", model);
        return m;
    }

    @Override
    public Map<String, Object> addComment(
            String threadId,
            String postedById,
            String body,
            String parentId,
            String role,
            String model,
            Integer statusRating) {
        String id = jdbc.queryForObject(
                "SELECT assembly.add_comment(?::uuid, ?::uuid, ?, ?::uuid, ?, ?)::text",
                String.class,
                threadId, postedById, body, parentId, role, model);
        if (statusRating != null) {
            jdbc.update("UPDATE assembly.posts SET rating = ? WHERE id = ?::uuid", statusRating, threadId);
        }
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("id", id);
        m.put("threadId", threadId);
        m.put("role", role);
        m.put("model", model);
        if (statusRating != null) {
            m.put("statusRating", statusRating);
        }
        return m;
    }

    @Override
    public List<Map<String, Object>> listUsers() {
        return jdbc.query(
                "SELECT id, alias, identifier, admin FROM assembly.users WHERE retired_at IS NULL ORDER BY alias",
                (rs, i) -> {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("id", String.valueOf(rs.getObject("id")));
                    m.put("name", rs.getString("alias"));
                    m.put("alias", rs.getString("alias"));
                    m.put("identifier", rs.getString("identifier"));
                    m.put("admin", rs.getBoolean("admin"));
                    return m;
                });
    }
}
