package org.nexus.core.harness.mobility;

import java.time.Instant;
import java.util.Objects;

/**
 * Isolated operation request evaluated by {@link AppointmentOperationGuard} (AM-05).
 *
 * <p>{@code appointment} and {@code acknowledgment} are nullable so missing-evidence
 * scenarios can be evaluated and cleanly withheld rather than throwing before receipt
 * emission.</p>
 */
public record AppointmentOperationRequest(
        String operationId,
        ActingAgentIdentity agent,
        LocalAppointment appointment,
        DoctrineAcknowledgment acknowledgment,
        String requiredRole,
        String requiredScope,
        long requestedBudgetUnits,
        Instant now
) {
    public AppointmentOperationRequest {
        requireNonBlank(operationId, "operationId");
        Objects.requireNonNull(agent, "agent is required");
        requireNonBlank(requiredRole, "requiredRole");
        requireNonBlank(requiredScope, "requiredScope");
        if (requestedBudgetUnits < 0L) {
            throw new IllegalArgumentException("requestedBudgetUnits must be non-negative");
        }
        Objects.requireNonNull(now, "now is required");
    }

    private static void requireNonBlank(String value, String fieldName) {
        if (value == null || value.isBlank()) {
            throw new IllegalArgumentException(fieldName + " must not be blank");
        }
    }
}
