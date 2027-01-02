package org.nexus.core.nebula;

import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.time.Instant;
import java.util.*;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class NebulaBootControllerTest {

    private static final class InMemoryNebulaBootPort implements NebulaBootPort {
        final List<Map<String, Object>> leases = new ArrayList<>();
        final Map<String, Map<String, Object>> pointers = new LinkedHashMap<>();
        final List<Map<String, Object>> records = new ArrayList<>();

        @Override
        public List<Map<String, Object>> listRoleLeases(String role, String status, String scope, int limit) {
            return leases.stream()
                    .filter(l -> role == null || role.equals(l.get("role")))
                    .filter(l -> status == null || status.equals(l.get("status")))
                    .filter(l -> scope == null || scope.equals(l.get("scope")))
                    .limit(limit)
                    .toList();
        }

        @Override
        public Map<String, Object> issueRoleLease(String role, String channel, String model, int ttlSeconds, int budgetUnits, String scope, String holderSessionId) {
            String sc = (scope == null || scope.isBlank()) ? "default" : scope;
            leases.forEach(l -> {
                if (role.equals(l.get("role")) && sc.equals(l.get("scope")) && "ACTIVE".equals(l.get("status"))) {
                    l.put("status", "RELEASED");
                }
            });
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("id", "lease-" + (leases.size() + 1));
            m.put("role", role);
            m.put("channel", channel == null ? "interactive" : channel);
            m.put("model", model);
            m.put("status", "ACTIVE");
            m.put("budgetUnits", budgetUnits);
            m.put("scope", sc);
            m.put("holderSessionId", holderSessionId);
            leases.add(0, m);
            return m;
        }

        @Override
        public Optional<Map<String, Object>> renewRoleLease(String leaseId, int ttlSeconds, Integer budgetUnits) {
            return leases.stream().filter(l -> leaseId.equals(l.get("id")) && "ACTIVE".equals(l.get("status"))).findFirst().map(l -> {
                if (budgetUnits != null) l.put("budgetUnits", budgetUnits);
                return l;
            });
        }

        @Override
        public Optional<Map<String, Object>> revokeRoleLease(String leaseId, String reason) {
            return leases.stream().filter(l -> leaseId.equals(l.get("id"))).findFirst().map(l -> {
                l.put("status", "RELEASED");
                l.put("releaseReason", reason == null ? "revoked" : reason);
                return l;
            });
        }

        @Override
        public Optional<Map<String, Object>> getInboxPointer(String role, String scope) {
            String sc = (scope == null || scope.isBlank()) ? "default" : scope;
            return Optional.ofNullable(pointers.get(role + ":" + sc));
        }

        @Override
        public Map<String, Object> setInboxPointer(String role, String timestampIso, String scope) {
            String sc = (scope == null || scope.isBlank()) ? "default" : scope;
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("role", role);
            m.put("scope", sc);
            m.put("pointer", timestampIso);
            m.put("durable", true);
            pointers.put(role + ":" + sc, m);
            return m;
        }

        @Override
        public List<Map<String, Object>> listInboxPointers(String scope) {
            return new ArrayList<>(pointers.values());
        }

        @Override
        @SuppressWarnings("unchecked")
        public List<Map<String, Object>> listAgentRecords(String role, String tag, String createdAfterIso, int limit) {
            return records.stream()
                    .filter(r -> role == null || role.equals(r.get("role")))
                    .filter(r -> tag == null || ((List<String>) r.get("tags")).contains(tag))
                    .filter(r -> createdAfterIso == null || Instant.parse(String.valueOf(r.get("createdAt"))).compareTo(Instant.parse(createdAfterIso)) >= 0)
                    .limit(limit)
                    .toList();
        }

        @Override
        public Optional<Map<String, Object>> getAgentRecord(String id) {
            return records.stream().filter(r -> id.equals(r.get("id"))).findFirst();
        }

        @Override
        public Map<String, Object> createAgentRecord(String role, String recordType, String title, String content, List<String> tags, String model, Map<String, Object> metadata, boolean rolePrivate) {
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("id", "rec-" + (records.size() + 1));
            m.put("role", role);
            m.put("recordType", recordType);
            m.put("title", title);
            m.put("content", content);
            m.put("tags", tags);
            m.put("model", model);
            m.put("metadata", metadata);
            m.put("level", rolePrivate ? 2 : 1);
            m.put("visibilityScope", rolePrivate ? role : "all");
            m.put("createdAt", Instant.parse("2027-01-01T12:00:00Z").plusSeconds(records.size()).toString());
            records.add(0, m);
            return m;
        }

        @Override
        public Optional<Map<String, Object>> patchAgentRecord(String id, String title, String content, List<String> tags) {
            return getAgentRecord(id).map(r -> {
                if (title != null) r.put("title", title);
                if (content != null) r.put("content", content);
                if (tags != null) r.put("tags", tags);
                return r;
            });
        }
    }

    @Test
    void roleLeaseLifecycleAndValidation() throws Exception {
        MockMvc mvc = MockMvcBuilders.standaloneSetup(new NebulaBootController(new InMemoryNebulaBootPort())).build();

        mvc.perform(post("/api/role-leases/issue").contentType(MediaType.APPLICATION_JSON).content("{}"))
                .andExpect(status().isBadRequest());

        mvc.perform(post("/api/role-leases/issue").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"role\":\"planner\",\"model\":\"gemini-neon\",\"ttlSeconds\":3600,\"budgetUnits\":10}"))
                .andExpect(status().isCreated())
                .andExpect(jsonPath("$.id").value("lease-1"))
                .andExpect(jsonPath("$.status").value("ACTIVE"));

        mvc.perform(get("/api/role-leases/planner/status"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.active").value(true))
                .andExpect(jsonPath("$.lease.id").value("lease-1"));

        mvc.perform(post("/api/role-leases/lease-1/renew").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"ttlSeconds\":7200,\"budgetUnits\":15}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.budgetUnits").value(15));

        mvc.perform(post("/api/role-leases/lease-1/revoke").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"reason\":\"done\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("RELEASED"));
    }

    @Test
    void roleJournalRequiresSpecificRoleAndKeepsOrdinaryDefaults() throws Exception {
        MockMvc mvc = MockMvcBuilders.standaloneSetup(new NebulaBootController(new InMemoryNebulaBootPort())).build();
        String record = """
                {"role":"planner","title":"tick","content":"bound","recordType":"engineering_log"}
                """;
        mvc.perform(post("/api/agent-records/role-private").contentType(MediaType.APPLICATION_JSON).content(record))
                .andExpect(status().isCreated()).andExpect(jsonPath("$.level").value(2))
                .andExpect(jsonPath("$.visibilityScope").value("planner"));
        mvc.perform(post("/api/agent-records/role-private").contentType(MediaType.APPLICATION_JSON)
                        .content(record.replace("planner", "all")))
                .andExpect(status().isBadRequest());
        mvc.perform(post("/api/agent-records").contentType(MediaType.APPLICATION_JSON).content(record))
                .andExpect(status().isCreated()).andExpect(jsonPath("$.level").value(1))
                .andExpect(jsonPath("$.visibilityScope").value("all"));
    }

    @Test
    void compositeInboxTruncationGuardAndAgentRecordCrud() throws Exception {
        MockMvc mvc = MockMvcBuilders.standaloneSetup(new NebulaBootController(new InMemoryNebulaBootPort())).build();

        mvc.perform(post("/api/agent-records").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"role\":\"engineer\",\"recordType\":\"report\",\"title\":\"Msg 1\",\"content\":\"Body 1\",\"tags\":[\"to:planner\"]}"))
                .andExpect(status().isCreated());
        mvc.perform(post("/api/agent-records").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"role\":\"engineer\",\"recordType\":\"report\",\"title\":\"Msg 2\",\"content\":\"Body 2\",\"tags\":[\"to:planner\"]}"))
                .andExpect(status().isCreated());

        // Truncated window (limit=1 with 2 matching) must NOT advance pointer
        mvc.perform(get("/api/inbox/planner").param("limit", "1").param("advance", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.truncated").value(true))
                .andExpect(jsonPath("$.advanced").value(false));

        // Full window advances pointer cleanly
        mvc.perform(get("/api/inbox/planner").param("limit", "10").param("advance", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.truncated").value(false))
                .andExpect(jsonPath("$.advanced").value(true))
                .andExpect(jsonPath("$.count").value(2));

        mvc.perform(put("/api/inbox-pointer/planner").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"timestamp\":\"not-a-date\"}"))
                .andExpect(status().isBadRequest());

        mvc.perform(patch("/api/agent-records/rec-1").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"title\":\"Updated Msg 1\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.title").value("Updated Msg 1"));
    }

    @Test
    void compositeInboxTruncationGuardAtMaxLimit200() throws Exception {
        InMemoryNebulaBootPort store = new InMemoryNebulaBootPort();
        for (int i = 0; i < 201; i++) {
            store.createAgentRecord("engineer", "report", "Msg " + i, "Body " + i, List.of("to:planner"), "test", Map.of(), false);
        }
        MockMvc mvc = MockMvcBuilders.standaloneSetup(new NebulaBootController(store)).build();

        mvc.perform(get("/api/inbox/planner").param("limit", "200").param("advance", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.count").value(200))
                .andExpect(jsonPath("$.truncated").value(true))
                .andExpect(jsonPath("$.advanced").value(false));
    }
}
