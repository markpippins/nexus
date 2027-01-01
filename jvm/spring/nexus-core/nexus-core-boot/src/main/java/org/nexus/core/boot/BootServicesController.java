package org.nexus.core.boot;

import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;

import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * JVM boot-ritual parity controller for Timeclock, direct-PG Role Memory
 * procedure cards, and Assembly forums/users.
 */
@RestController
@RequestMapping("/api")
public class BootServicesController {

    private final BootServicesPort store;

    public BootServicesController(BootServicesPort store) {
        this.store = store;
    }

    // ── Timeclock ─────────────────────────────────────────────────

    @GetMapping("/timeclock/healthz")
    public Map<String, Object> timeclockHealth() {
        return Map.of("status", "ok", "provider", "nexus-core-boot");
    }

    @PostMapping("/timeclock/clock-in")
    public ResponseEntity<Map<String, Object>> clockIn(@RequestBody Map<String, Object> body) {
        String role = str(body.get("role"));
        if (role == null || role.isBlank()) {
            return ResponseEntity.badRequest().body(Map.of("error", "role is required"));
        }
        String model = str(body.get("model"));
        String sessionId = str(body.get("session_id")) != null ? str(body.get("session_id")) : str(body.get("sessionId"));
        return ResponseEntity.status(HttpStatus.CREATED).body(store.clockIn(role, model, sessionId));
    }

    @PostMapping("/timeclock/clock-out")
    public ResponseEntity<Map<String, Object>> clockOut(@RequestBody Map<String, Object> body) {
        String role = str(body.get("role"));
        if (role == null || role.isBlank()) {
            return ResponseEntity.badRequest().body(Map.of("error", "role is required"));
        }
        String model = str(body.get("model"));
        String sessionId = str(body.get("session_id")) != null ? str(body.get("session_id")) : str(body.get("sessionId"));
        return store.clockOut(role, model, sessionId)
                .map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of("error", "no active timeclock session")));
    }

    @PostMapping("/timeclock/heartbeat")
    public ResponseEntity<Map<String, Object>> heartbeat(@RequestBody Map<String, Object> body) {
        String role = str(body.get("role"));
        if (role == null || role.isBlank()) {
            return ResponseEntity.badRequest().body(Map.of("error", "role is required"));
        }
        String model = str(body.get("model"));
        String sessionId = str(body.get("session_id")) != null ? str(body.get("session_id")) : str(body.get("sessionId"));
        return store.heartbeat(role, model, sessionId)
                .map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of("error", "no active timeclock session")));
    }

    @GetMapping("/timeclock/active")
    public Map<String, Object> listActiveTimeclock() {
        List<Map<String, Object>> items = store.listActiveTimeclock();
        return Map.of("count", items.size(), "items", items);
    }

    // ── Role Memory / Procedure Registry (direct PG, no Redis) ────

    @GetMapping("/memory/procedures/{role}")
    public Map<String, Object> getProcedures(@PathVariable String role) {
        List<Map<String, Object>> procedures = store.getProceduresForRole(role);
        Map<String, Object> resp = new LinkedHashMap<>();
        resp.put("role", role);
        resp.put("count", procedures.size());
        resp.put("procedures", procedures);
        return resp;
    }

    @GetMapping("/memory/procedure/{slug}")
    public ResponseEntity<Map<String, Object>> getProcedure(@PathVariable String slug) {
        return store.getProcedureBySlug(slug)
                .map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of("error", "procedure not found")));
    }

    // ── Assembly Forums & Users ───────────────────────────────────

    @GetMapping("/forums")
    public List<Map<String, Object>> listForums() {
        return store.listForums();
    }

    @GetMapping("/forums/{slug}/threads")
    public List<Map<String, Object>> listThreads(
            @PathVariable String slug,
            @RequestParam(defaultValue = "1") int page,
            @RequestParam(defaultValue = "20") int pageSize) {
        return store.listThreads(slug, page, pageSize);
    }

    @GetMapping("/forums/threads/{id}")
    public ResponseEntity<Map<String, Object>> getThread(@PathVariable String id) {
        return store.getThread(id)
                .map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of("error", "thread not found")));
    }

    @PostMapping("/forums/{slug}/threads")
    public ResponseEntity<Map<String, Object>> createThread(
            @PathVariable String slug,
            @RequestBody Map<String, Object> body) {
        String title = str(body.get("title"));
        String text = str(body.get("body"));
        String postedById = str(body.get("postedById"));
        if (title == null || title.isBlank() || text == null || text.isBlank() || postedById == null || postedById.isBlank()) {
            return ResponseEntity.badRequest().body(Map.of("error", "title, body, and postedById are required"));
        }
        String cappedTitle = title.length() > 500 ? title.substring(0, 500) : title;
        Map<String, Object> created = store.createThread(
                slug, postedById, cappedTitle, text, str(body.get("sourceUrl")), str(body.get("role")), str(body.get("model")));
        return ResponseEntity.status(HttpStatus.CREATED).body(created);
    }

    @PostMapping("/forums/threads/{id}/comments")
    public ResponseEntity<Map<String, Object>> addComment(
            @PathVariable String id,
            @RequestBody Map<String, Object> body) {
        String text = str(body.get("body"));
        String postedById = str(body.get("postedById"));
        if (text == null || text.isBlank() || postedById == null || postedById.isBlank()) {
            return ResponseEntity.badRequest().body(Map.of("error", "body and postedById are required"));
        }
        Integer rating = body.get("statusRating") instanceof Number n ? n.intValue() : null;
        Map<String, Object> created = store.addComment(
                id, postedById, text, str(body.get("parentId")), str(body.get("role")), str(body.get("model")), rating);
        return ResponseEntity.status(HttpStatus.CREATED).body(created);
    }

    @GetMapping("/users")
    public List<Map<String, Object>> listUsers() {
        return store.listUsers();
    }

    private static String str(Object o) {
        return o == null ? null : String.valueOf(o);
    }
}
