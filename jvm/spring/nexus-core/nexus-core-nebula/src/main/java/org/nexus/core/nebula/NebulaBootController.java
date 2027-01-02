package org.nexus.core.nebula;

import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.*;

import java.time.Instant;
import java.util.*;

/**
 * JVM boot-ritual parity controller for Nebula role leases, inbox pointers,
 * composite inbox, and agent records.
 */
@RestController
@RequestMapping("/api")
public class NebulaBootController {

    private static final Set<String> ALLOWED_RECORD_TYPES = Set.of(
            "report", "analysis", "assessment", "inspection", "prompt",
            "response", "engineering_log", "architecture_note", "decision");

    private final NebulaBootPort store;

    public NebulaBootController(NebulaBootPort store) {
        this.store = store;
    }

    // ── Role Leases ───────────────────────────────────────────────

    @GetMapping("/role-leases")
    public Map<String, Object> listRoleLeases(
            @RequestParam(required = false) String role,
            @RequestParam(required = false) String status,
            @RequestParam(required = false) String scope,
            @RequestParam(defaultValue = "20") int limit) {
        List<Map<String, Object>> items = store.listRoleLeases(role, status, scope, limit);
        return Map.of("count", items.size(), "items", items);
    }

    @GetMapping("/role-leases/{role}/status")
    public Map<String, Object> roleLeaseStatus(
            @PathVariable String role,
            @RequestParam(defaultValue = "ACTIVE") String status,
            @RequestParam(required = false) String scope) {
        List<Map<String, Object>> items = store.listRoleLeases(role, status, scope, 10);
        Map<String, Object> resp = new LinkedHashMap<>();
        resp.put("role", role);
        resp.put("scope", (scope == null || scope.isBlank()) ? "default" : scope);
        resp.put("active", !items.isEmpty());
        resp.put("lease", items.isEmpty() ? null : items.get(0));
        resp.put("items", items);
        return resp;
    }

    @PostMapping("/role-leases/issue")
    public ResponseEntity<Map<String, Object>> issueRoleLease(@RequestBody Map<String, Object> body) {
        String role = str(body.get("role"));
        if (role == null || role.isBlank()) {
            return ResponseEntity.badRequest().body(Map.of("error", "role is required"));
        }
        String channel = str(body.get("channel"));
        String model = str(body.get("model"));
        int ttlSeconds = intVal(body.get("ttlSeconds"), 3600);
        int budgetUnits = intVal(body.get("budgetUnits"), 5);
        String scope = str(body.get("scope"));
        String holderSessionId = str(body.get("holderSessionId"));
        if (holderSessionId == null) {
            holderSessionId = str(body.get("holder_session_id"));
        }
        Map<String, Object> created = store.issueRoleLease(role, channel, model, ttlSeconds, budgetUnits, scope, holderSessionId);
        return ResponseEntity.status(HttpStatus.CREATED).body(created);
    }

    @PostMapping("/role-leases/{id}/renew")
    public ResponseEntity<Map<String, Object>> renewRoleLease(
            @PathVariable String id,
            @RequestBody(required = false) Map<String, Object> body) {
        Map<String, Object> b = body == null ? Map.of() : body;
        int ttlSeconds = intVal(b.get("ttlSeconds"), 3600);
        Integer budgetUnits = b.get("budgetUnits") instanceof Number n ? n.intValue() : null;
        return store.renewRoleLease(id, ttlSeconds, budgetUnits)
                .map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of("error", "active lease not found")));
    }

    @PostMapping("/role-leases/{id}/revoke")
    public ResponseEntity<Map<String, Object>> revokeRoleLease(
            @PathVariable String id,
            @RequestBody(required = false) Map<String, Object> body) {
        String reason = body == null ? null : str(body.get("reason"));
        return store.revokeRoleLease(id, reason)
                .map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of("error", "lease not found")));
    }

    // ── Inbox Pointers & Composite Inbox ──────────────────────────

    @GetMapping("/inbox-pointer/{role}")
    public Map<String, Object> getInboxPointer(
            @PathVariable String role,
            @RequestParam(required = false) String scope) {
        return store.getInboxPointer(role, scope)
                .orElseGet(() -> {
                    Map<String, Object> m = new LinkedHashMap<>();
                    m.put("role", role);
                    m.put("scope", (scope == null || scope.isBlank()) ? "default" : scope);
                    m.put("pointer", null);
                    m.put("durable", true);
                    return m;
                });
    }

    @PutMapping("/inbox-pointer/{role}")
    public ResponseEntity<Map<String, Object>> setInboxPointer(
            @PathVariable String role,
            @RequestParam(required = false) String scope,
            @RequestBody Map<String, Object> body) {
        String ts = str(body.get("timestamp"));
        if (ts == null || ts.isBlank()) {
            return ResponseEntity.badRequest().body(Map.of("error", "timestamp (ISO-8601) is required"));
        }
        try {
            Instant.parse(ts);
        } catch (Exception ex) {
            return ResponseEntity.badRequest().body(Map.of("error", "invalid ISO-8601 timestamp"));
        }
        String effectiveScope = str(body.get("scope")) != null ? str(body.get("scope")) : scope;
        return ResponseEntity.ok(store.setInboxPointer(role, ts, effectiveScope));
    }

    @GetMapping("/inbox-pointers")
    public Map<String, Object> listInboxPointers(@RequestParam(required = false) String scope) {
        List<Map<String, Object>> items = store.listInboxPointers(scope);
        return Map.of("count", items.size(), "items", items);
    }

    @GetMapping("/inbox/{role}")
    public Map<String, Object> getCompositeInbox(
            @PathVariable String role,
            @RequestParam(required = false) String scope,
            @RequestParam(defaultValue = "50") int limit,
            @RequestParam(defaultValue = "false") boolean advance) {
        int bounded = Math.max(1, Math.min(limit, 200));
        Optional<Map<String, Object>> ptrOpt = store.getInboxPointer(role, scope);
        String pointer = ptrOpt.map(m -> str(m.get("pointer"))).orElse(null);

        List<Map<String, Object>> fetched = store.listAgentRecords(null, "to:" + role, pointer, bounded + 1);
        boolean truncated = fetched.size() > bounded;
        List<Map<String, Object>> items = truncated ? fetched.subList(0, bounded) : fetched;

        boolean advanced = false;
        String newPointer = pointer;
        if (advance && !truncated && !items.isEmpty()) {
            String newest = str(items.get(0).get("createdAt"));
            if (newest != null) {
                Map<String, Object> saved = store.setInboxPointer(role, newest, scope);
                newPointer = str(saved.get("pointer"));
                advanced = true;
            }
        }

        Map<String, Object> resp = new LinkedHashMap<>();
        resp.put("role", role);
        resp.put("scope", (scope == null || scope.isBlank()) ? "default" : scope);
        resp.put("pointer", newPointer);
        resp.put("count", items.size());
        resp.put("truncated", truncated);
        resp.put("advanced", advanced);
        resp.put("items", items);
        return resp;
    }

    // ── Agent Records ─────────────────────────────────────────────

    @GetMapping("/agent-records")
    public Map<String, Object> listAgentRecords(
            @RequestParam(required = false) String role,
            @RequestParam(required = false) String tag,
            @RequestParam(required = false) String createdAfter,
            @RequestParam(defaultValue = "50") int limit) {
        List<Map<String, Object>> items = store.listAgentRecords(role, tag, createdAfter, limit);
        return Map.of("count", items.size(), "items", items);
    }

    @GetMapping("/agent-records/{id}")
    public ResponseEntity<Map<String, Object>> getAgentRecord(@PathVariable String id) {
        return store.getAgentRecord(id)
                .map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of("error", "agent record not found")));
    }

    @SuppressWarnings("unchecked")
    @PostMapping("/agent-records")
    public ResponseEntity<Map<String, Object>> createAgentRecord(@RequestBody Map<String, Object> body) {
        return createRecord(body, false);
    }

    // A separate route prevents older servers from silently writing a shared
    // record when clients require the level-2 role scope.
    @PostMapping("/agent-records/role-private")
    public ResponseEntity<Map<String, Object>> createRoleRecord(@RequestBody Map<String, Object> body) {
        return createRecord(body, true);
    }

    private ResponseEntity<Map<String, Object>> createRecord(Map<String, Object> body, boolean rolePrivate) {
        String role = str(body.get("role"));
        String recordType = str(body.get("recordType"));
        String title = str(body.get("title"));
        String content = str(body.get("content"));
        if (role == null || role.isBlank() || title == null || title.isBlank() || content == null || content.isBlank()) {
            return ResponseEntity.badRequest().body(Map.of("error", "role, title, and content are required"));
        }
        if (rolePrivate && (!role.matches("[a-z][a-z0-9-]*") || "all".equals(role))) {
            return ResponseEntity.badRequest().body(Map.of("error", "specific role required"));
        }
        String rt = (recordType == null || recordType.isBlank()) ? "report" : recordType;
        if (!ALLOWED_RECORD_TYPES.contains(rt)) {
            return ResponseEntity.badRequest().body(Map.of("error", "invalid recordType: " + rt));
        }
        List<String> tags = body.get("tags") instanceof List<?> l
                ? l.stream().map(String::valueOf).toList()
                : List.of();
        Map<String, Object> metadata = body.get("metadata") instanceof Map<?, ?> m
                ? (Map<String, Object>) m
                : Map.of();
        Map<String, Object> created = store.createAgentRecord(role, rt, title, content, tags, str(body.get("model")), metadata, rolePrivate);
        return ResponseEntity.status(HttpStatus.CREATED).body(created);
    }

    @PatchMapping("/agent-records/{id}")
    public ResponseEntity<Map<String, Object>> patchAgentRecord(
            @PathVariable String id,
            @RequestBody Map<String, Object> body) {
        List<String> tags = body.get("tags") instanceof List<?> l
                ? l.stream().map(String::valueOf).toList()
                : null;
        return store.patchAgentRecord(id, str(body.get("title")), str(body.get("content")), tags)
                .map(ResponseEntity::ok)
                .orElseGet(() -> ResponseEntity.status(HttpStatus.NOT_FOUND).body(Map.of("error", "agent record not found")));
    }

    private static String str(Object o) {
        return o == null ? null : String.valueOf(o);
    }

    private static int intVal(Object o, int fallback) {
        return o instanceof Number n ? n.intValue() : fallback;
    }
}
