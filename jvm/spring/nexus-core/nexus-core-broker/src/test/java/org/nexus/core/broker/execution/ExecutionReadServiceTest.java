package org.nexus.core.broker.execution;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.postgresql.util.PGobject;
import org.springframework.jdbc.core.JdbcTemplate;
import tools.jackson.databind.json.JsonMapper;

/**
 * SQL-shape tests for the execution list search. The search columns must
 * match the TypeScript execution service, and UUID columns must be cast to
 * text so PostgreSQL can apply ILIKE to them.
 */
class ExecutionReadServiceTest {

    private static final String SEARCH = "needle";
    private static final String PATTERN = "%needle%";

    private record SearchCase(
            String table,
            String filterColumn,
            String filterValue,
            String orderColumn,
            String expectedClause,
            int searchPlaceholders) {}

    private static final List<SearchCase> CASES = List.of(
            new SearchCase(
                    "requests",
                    "status",
                    "READY",
                    "created_at",
                    "(business_key ILIKE ? OR title ILIKE ? OR objective ILIKE ?"
                            + " OR id::text ILIKE ? OR inputs::text ILIKE ?)",
                    5),
            new SearchCase(
                    "leases",
                    "status",
                    "ACTIVE",
                    "created_at",
                    "(executor_id ILIKE ? OR request_id::text ILIKE ? OR id::text ILIKE ?)",
                    3),
            new SearchCase(
                    "attempts",
                    "status",
                    "RUNNING",
                    "created_at",
                    "(executor_id ILIKE ? OR error ILIKE ? OR request_id::text ILIKE ?"
                            + " OR lease_id::text ILIKE ? OR id::text ILIKE ?)",
                    5),
            new SearchCase(
                    "receipts",
                    "type",
                    "EXECUTION_COMPLETE",
                    "issued_at",
                    "(agent_role ILIKE ? OR summary ILIKE ? OR request_id::text ILIKE ?"
                            + " OR attempt_id::text ILIKE ? OR id::text ILIKE ?)",
                    5));

    private static final class CapturingJdbcTemplate extends JdbcTemplate {
        private String sql;
        private Object[] args;

        @Override
        public List<Map<String, Object>> queryForList(String sql, Object... args) {
            this.sql = sql;
            this.args = args;
            return List.of();
        }
    }

    private static CapturingJdbcTemplate captureList(SearchCase c) {
        CapturingJdbcTemplate jdbc = new CapturingJdbcTemplate();
        ExecutionReadService service = new ExecutionReadService(jdbc);
        service.list(c.table(), c.filterColumn(), c.filterValue(), SEARCH, 20, 5);
        return jdbc;
    }

    @Test
    void searchColumnsMatchTheTypeScriptExecutionService() {
        for (SearchCase c : CASES) {
            CapturingJdbcTemplate jdbc = captureList(c);
            String expectedSql = "SELECT *, COUNT(*) OVER() AS full_count FROM " + c.table()
                    + " WHERE " + c.filterColumn() + " = ? AND " + c.expectedClause()
                    + " ORDER BY " + c.orderColumn() + " DESC LIMIT ? OFFSET ?";

            assertThat(jdbc.sql).as("SQL for %s", c.table()).isEqualTo(expectedSql);
        }
    }

    @Test
    void uuidSearchColumnsAreCastToText() {
        Map<String, List<String>> uuidColumns = Map.of(
                "requests", List.of("id"),
                "leases", List.of("id", "request_id"),
                "attempts", List.of("id", "request_id", "lease_id"),
                "receipts", List.of("id", "request_id", "attempt_id"));

        for (SearchCase c : CASES) {
            CapturingJdbcTemplate jdbc = captureList(c);
            for (String column : uuidColumns.get(c.table())) {
                assertThat(jdbc.sql)
                        .as("%s.%s must be cast to text", c.table(), column)
                        .contains(column + "::text ILIKE ?")
                        .doesNotContain(" " + column + " ILIKE ?");
            }
        }
    }

    @Test
    void searchArgumentsRepeatThePatternForEachColumn() {
        for (SearchCase c : CASES) {
            CapturingJdbcTemplate jdbc = captureList(c);
            Object[] expected = new Object[c.searchPlaceholders() + 3];
            expected[0] = c.filterValue();
            for (int i = 0; i < c.searchPlaceholders(); i++) {
                expected[i + 1] = PATTERN;
            }
            expected[expected.length - 2] = 20;
            expected[expected.length - 1] = 5;

            assertThat(jdbc.args).as("args for %s", c.table()).containsExactly(expected);
        }
    }

    @Test
    void jsonColumnsSerializeAsPlainJsonObjects() throws Exception {
        PGobject inputs = jsonb("jsonb", "{\"role\":\"sysadmin\",\"nested\":{\"ok\":true},\"tags\":[\"a\",\"b\"]}");
        PGobject trace = jsonb("json", "{}");
        Map<String, Object> row = new LinkedHashMap<>();
        row.put("id", UUID.fromString("57cdefe4-5cb3-427f-bae5-106e445d8e60"));
        row.put("inputs", inputs);
        row.put("op_trace", trace);
        row.put("full_count", 1L);
        JdbcTemplate jdbc = new JdbcTemplate() {
            @Override
            public List<Map<String, Object>> queryForList(String sql, Object... args) {
                return List.of(row);
            }
        };

        Map<String, Object> result = new ExecutionReadService(jdbc)
                .list("requests", "status", "", "needle", 20, 0);

        @SuppressWarnings("unchecked")
        Map<String, Object> item = ((List<Map<String, Object>>) result.get("items")).get(0);
        assertThat(item.get("inputs")).isInstanceOf(Map.class).isEqualTo(Map.of(
                "role", "sysadmin",
                "nested", Map.of("ok", true),
                "tags", List.of("a", "b")));
        assertThat(item.get("op_trace")).isInstanceOf(Map.class).isEqualTo(Map.of());

        String serialized = JsonMapper.builder().build().writeValueAsString(result);
        assertThat(serialized)
                .contains("\"inputs\":{\"role\":\"sysadmin\"")
                .doesNotContain("_children")
                .doesNotContain("_nodeFactory");
    }

    private static PGobject jsonb(String type, String value) throws Exception {
        PGobject object = new PGobject();
        object.setType(type);
        object.setValue(value);
        return object;
    }
}
