package org.nexus.core.harness.mobility;

import java.time.Instant;
import java.util.Objects;

/**
 * Immutable record of an agent's pre-admission acknowledgment of a destination's
 * doctrine digest (AM-03).
 */
public record DoctrineAcknowledgment(
        String agentId,
        String doctrineDigest,
        Instant acknowledgedAt,
        String targetInstanceId
) {
    public DoctrineAcknowledgment {
        requireNonBlank(agentId, "agentId");
        requireNonBlank(doctrineDigest, "doctrineDigest");
        Objects.requireNonNull(acknowledgedAt, "acknowledgedAt is required");
        requireNonBlank(targetInstanceId, "targetInstanceId");
    }

    private static void requireNonBlank(String value, String fieldName) {
        if (value == null || value.isBlank()) {
            throw new IllegalArgumentException(fieldName + " must not be blank");
        }
    }
}
