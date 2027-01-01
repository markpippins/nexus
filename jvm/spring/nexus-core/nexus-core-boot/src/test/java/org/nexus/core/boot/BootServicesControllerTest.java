package org.nexus.core.boot;

import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.util.*;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class BootServicesControllerTest {

    private static final class InMemoryBootServicesPort implements BootServicesPort {
        final List<Map<String, Object>> sessions = new ArrayList<>();
        final List<Map<String, Object>> threads = new ArrayList<>();

        @Override
        public Map<String, Object> clockIn(String role, String model, String sessionId) {
            sessions.forEach(s -> {
                if (role.equals(s.get("role")) && Objects.equals(model, s.get("model")) && "active".equals(s.get("status"))) {
                    s.put("status", "clocked_out");
                }
            });
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("id", "tc-" + (sessions.size() + 1));
            m.put("role", role);
            m.put("model", model);
            m.put("session_id", sessionId == null ? m.get("id") : sessionId);
            m.put("status", "active");
            sessions.add(0, m);
            return m;
        }

        @Override
        public Optional<Map<String, Object>> clockOut(String role, String model, String sessionId) {
            return sessions.stream()
                    .filter(s -> role.equals(s.get("role")) && "active".equals(s.get("status")))
                    .filter(s -> model == null || model.equals(s.get("model")))
                    .findFirst()
                    .map(s -> {
                        s.put("status", "clocked_out");
                        return s;
                    });
        }

        @Override
        public Optional<Map<String, Object>> heartbeat(String role, String model, String sessionId) {
            return sessions.stream()
                    .filter(s -> role.equals(s.get("role")) && "active".equals(s.get("status")))
                    .findFirst();
        }

        @Override
        public List<Map<String, Object>> listActiveTimeclock() {
            return sessions.stream().filter(s -> "active".equals(s.get("status"))).toList();
        }

        @Override
        public List<Map<String, Object>> getProceduresForRole(String role) {
            if ("planner".equals(role)) {
                return List.of(Map.of("slug", "pr-protocol", "title", "PR Protocol"));
            }
            return List.of();
        }

        @Override
        public Optional<Map<String, Object>> getProcedureBySlug(String slug) {
            if ("pr-protocol".equals(slug)) {
                return Optional.of(Map.of("slug", "pr-protocol", "title", "PR Protocol", "bodyMd", "# PR"));
            }
            return Optional.empty();
        }

        @Override
        public List<Map<String, Object>> listForums() {
            return List.of(Map.of("slug", "discussions", "name", "Discussions"));
        }

        @Override
        public List<Map<String, Object>> listThreads(String forumSlug, int page, int pageSize) {
            return threads.stream().filter(t -> forumSlug.equals(t.get("forumSlug"))).limit(pageSize).toList();
        }

        @Override
        public Optional<Map<String, Object>> getThread(String threadId) {
            return threads.stream().filter(t -> threadId.equals(t.get("id"))).findFirst();
        }

        @Override
        public Map<String, Object> createThread(String forumSlug, String postedById, String title, String body, String sourceUrl, String role, String model) {
            Map<String, Object> t = new LinkedHashMap<>();
            t.put("id", "thr-" + (threads.size() + 1));
            t.put("forumSlug", forumSlug);
            t.put("title", title);
            t.put("body", body);
            t.put("role", role);
            t.put("model", model);
            threads.add(0, t);
            return t;
        }

        @Override
        public Map<String, Object> addComment(String threadId, String postedById, String body, String parentId, String role, String model, Integer statusRating) {
            Map<String, Object> c = new LinkedHashMap<>();
            c.put("id", "cmt-1");
            c.put("threadId", threadId);
            c.put("statusRating", statusRating);
            return c;
        }

        @Override
        public List<Map<String, Object>> listUsers() {
            return List.of(Map.of("id", "user-planner", "name", "planner"));
        }
    }

    @Test
    void timeclockSupersedeAndProceduresAndForums() throws Exception {
        MockMvc mvc = MockMvcBuilders.standaloneSetup(new BootServicesController(new InMemoryBootServicesPort())).build();

        mvc.perform(get("/api/timeclock/healthz")).andExpect(status().isOk());
        mvc.perform(post("/api/timeclock/clock-in").contentType(MediaType.APPLICATION_JSON).content("{}"))
                .andExpect(status().isBadRequest());
        mvc.perform(post("/api/timeclock/clock-in").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"role\":\"planner\",\"model\":\"gemini-neon\"}"))
                .andExpect(status().isCreated())
                .andExpect(jsonPath("$.status").value("active"));
        mvc.perform(post("/api/timeclock/heartbeat").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"role\":\"planner\",\"model\":\"gemini-neon\"}"))
                .andExpect(status().isOk());
        mvc.perform(post("/api/timeclock/clock-out").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"role\":\"planner\",\"model\":\"gemini-neon\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("clocked_out"));

        mvc.perform(get("/api/memory/procedures/planner"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.count").value(1))
                .andExpect(jsonPath("$.procedures[0].slug").value("pr-protocol"));
        mvc.perform(get("/api/memory/procedure/missing")).andExpect(status().isNotFound());

        mvc.perform(get("/api/forums")).andExpect(status().isOk()).andExpect(jsonPath("$[0].slug").value("discussions"));
        mvc.perform(get("/api/users")).andExpect(status().isOk()).andExpect(jsonPath("$[0].name").value("planner"));
        mvc.perform(post("/api/forums/discussions/threads").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"title\":\"Boot Parity\",\"body\":\"Ready\",\"postedById\":\"user-planner\",\"role\":\"planner\",\"model\":\"gemini-neon\"}"))
                .andExpect(status().isCreated())
                .andExpect(jsonPath("$.id").value("thr-1"));
        mvc.perform(post("/api/forums/threads/thr-1/comments").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"body\":\"Verified\",\"postedById\":\"user-planner\",\"role\":\"planner\",\"statusRating\":4}"))
                .andExpect(status().isCreated())
                .andExpect(jsonPath("$.statusRating").value(4));
    }
}
