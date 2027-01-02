package org.nexus.core.harness.mobility;

import java.time.Instant;
import java.util.Objects;

/**
 * Immutable destination-issued appointment binding an acting agent to a local role,
 * scope, doctrine digest, and budget ceiling (AM-01, AM-05).
 *
 * <p>An appointment is valid only when issued by the destination installation itself
 * ({@code issuerInstanceId.equals(destinationInstanceId)} and matching the evaluating
 * local installation). Visiting agents ({@code homeInstanceId != destinationInstanceId})
 * are forbidden from holding {@code scope = "default"}.</p>
 */
public record LocalAppointment(
        String appointmentId,
        String agentId,
        String issuerInstanceId,
        String destinationInstanceId,
        String role,
        String scope,
        String doctrineDigest,
        long maxBudgetUnits,
        Instant issuedAt,
        Instant expiresAt,
        boolean revoked,
        String revocationReason
) {
    public static final String DEFAULT_SCOPE = "default";

    public LocalAppointment {
        requireNonBlank(appointmentId, "appointmentId");
        requireNonBlank(agentId, "agentId");
        requireNonBlank(issuerInstanceId, "issuerInstanceId");
        requireNonBlank(destinationInstanceId, "destinationInstanceId");
        requireNonBlank(role, "role");
        requireNonBlank(scope, "scope");
        requireNonBlank(doctrineDigest, "doctrineDigest");
        Objects.requireNonNull(issuedAt, "issuedAt is required");
        Objects.requireNonNull(expiresAt, "expiresAt is required");
        if (maxBudgetUnits < 0L) {
            throw new IllegalArgumentException("maxBudgetUnits must be non-negative");
        }
        if (expiresAt.isBefore(issuedAt)) {
            throw new IllegalArgumentException("expiresAt must not be before issuedAt");
        }
    }

    /**
     * Returns {@code true} when this appointment targets the ambient {@code "default"} scope.
     */
    public boolean isDefaultScope() {
        return DEFAULT_SCOPE.equalsIgnoreCase(scope.trim());
    }

    /**
     * Returns {@code true} when a visiting agent attempts to use {@code scope = "default"}.
     */
    public boolean isForbiddenDefaultScopeFor(ActingAgentIdentity agent) {
        Objects.requireNonNull(agent, "agent is required");
        return agent.isVisiting(destinationInstanceId) && isDefaultScope();
    }

    /**
     * Half-open validity interval {@code [issuedAt, expiresAt)} per AM-01/AM-05 frame rules.
     */
    public boolean isActiveAt(Instant now) {
        Objects.requireNonNull(now, "now is required");
        return !now.isBefore(issuedAt) && now.isBefore(expiresAt);
    }

    /**
     * Returns a copy with only {@code issuerInstanceId} replaced (useful for issuer-flip verification).
     */
    public LocalAppointment withIssuer(String nextIssuerInstanceId) {
        return new LocalAppointment(
                appointmentId,
                agentId,
                nextIssuerInstanceId,
                destinationInstanceId,
                role,
                scope,
                doctrineDigest,
                maxBudgetUnits,
                issuedAt,
                expiresAt,
                revoked,
                revocationReason
        );
    }

    /**
     * Returns a revoked copy carrying the supplied reason.
     */
    public LocalAppointment revoke(String reason) {
        return new LocalAppointment(
                appointmentId,
                agentId,
                issuerInstanceId,
                destinationInstanceId,
                role,
                scope,
                doctrineDigest,
                maxBudgetUnits,
                issuedAt,
                expiresAt,
                true,
                reason
        );
    }

    private static void requireNonBlank(String value, String fieldName) {
        if (value == null || value.isBlank()) {
            throw new IllegalArgumentException(fieldName + " must not be blank");
        }
    }
}
