package org.nexus.core.nebula;

import java.util.List;
import java.util.Map;
import java.util.Optional;

/**
 * Storage port for JVM boot-ritual Nebula operations (tackle.role_leases,
 * nebula.role_inbox_pointers, nebula.agent_records).
 */
public interface NebulaBootPort {

    List<Map<String, Object>> listRoleLeases(String role, String status, String scope, int limit);

    Map<String, Object> issueRoleLease(
            String role,
            String channel,
            String model,
            int ttlSeconds,
            int budgetUnits,
            String scope,
            String holderSessionId);

    Optional<Map<String, Object>> renewRoleLease(String leaseId, int ttlSeconds, Integer budgetUnits);

    Optional<Map<String, Object>> revokeRoleLease(String leaseId, String reason);

    Optional<Map<String, Object>> getInboxPointer(String role, String scope);

    Map<String, Object> setInboxPointer(String role, String timestampIso, String scope);

    List<Map<String, Object>> listInboxPointers(String scope);

    List<Map<String, Object>> listAgentRecords(String role, String tag, String createdAfterIso, int limit);

    Optional<Map<String, Object>> getAgentRecord(String id);

    Map<String, Object> createAgentRecord(
            String role,
            String recordType,
            String title,
            String content,
            List<String> tags,
            String model,
            Map<String, Object> metadata, boolean rolePrivate);

    Optional<Map<String, Object>> patchAgentRecord(
            String id,
            String title,
            String content,
            List<String> tags);
}
