package org.nexus.core.broker.execution;

import static org.assertj.core.api.Assertions.assertThat;

import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.core.JdbcTemplate;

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
}
