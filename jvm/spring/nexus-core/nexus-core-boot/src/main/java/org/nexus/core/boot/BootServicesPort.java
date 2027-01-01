package org.nexus.core.boot;

import java.util.List;
import java.util.Map;
import java.util.Optional;

/**
 * Storage port for JVM boot-ritual Timeclock (tackle.agent_timeclock),
 * Role Memory procedures (tackle.memory + tackle.role_memory), and
 * Assembly forums/users (assembly.*).
 */
public interface BootServicesPort {

    // Timeclock
    Map<String, Object> clockIn(String role, String model, String sessionId);

    Optional<Map<String, Object>> clockOut(String role, String model, String sessionId);

    Optional<Map<String, Object>> heartbeat(String role, String model, String sessionId);

    List<Map<String, Object>> listActiveTimeclock();

    // Role Memory / Procedures (direct PG, zero Redis dependency)
    List<Map<String, Object>> getProceduresForRole(String role);

    Optional<Map<String, Object>> getProcedureBySlug(String slug);

    // Assembly Forums & Users
    List<Map<String, Object>> listForums();

    List<Map<String, Object>> listThreads(String forumSlug, int page, int pageSize);

    Optional<Map<String, Object>> getThread(String threadId);

    Map<String, Object> createThread(
            String forumSlug,
            String postedById,
            String title,
            String body,
            String sourceUrl,
            String role,
            String model);

    Map<String, Object> addComment(
            String threadId,
            String postedById,
            String body,
            String parentId,
            String role,
            String model,
            Integer statusRating);

    List<Map<String, Object>> listUsers();
}
