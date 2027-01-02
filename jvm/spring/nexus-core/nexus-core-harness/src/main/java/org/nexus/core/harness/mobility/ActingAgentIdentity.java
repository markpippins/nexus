package org.nexus.core.harness.mobility;

import java.util.Objects;

/**
 * Immutable identity of an acting agent (AM-01).
 *
 * <p>Identifies the agent, model, runtime, home installation, and session independently
 * of any destination role authority. Holding an {@code ActingAgentIdentity} conveys
 * zero authorization, role grant, or budget on a destination installation.</p>
 */
public record ActingAgentIdentity(
        String agentId,
        String modelId,
        String runtimeKind,
        String homeInstanceId,
        String sessionId
) {
    public ActingAgentIdentity {
        requireNonBlank(agentId, "agentId");
        requireNonBlank(modelId, "modelId");
        requireNonBlank(runtimeKind, "runtimeKind");
        requireNonBlank(homeInstanceId, "homeInstanceId");
        requireNonBlank(sessionId, "sessionId");
    }

    /**
     * Returns {@code true} when this agent's home installation differs from the given
     * destination installation.
     */
    public boolean isVisiting(String destinationInstanceId) {
        Objects.requireNonNull(destinationInstanceId, "destinationInstanceId is required");
        return !homeInstanceId.equals(destinationInstanceId);
    }

    private static void requireNonBlank(String value, String fieldName) {
        if (value == null || value.isBlank()) {
            throw new IllegalArgumentException(fieldName + " must not be blank");
        }
    }
}
