package org.nexus.core.harness.contract;

import java.time.Instant;
import java.util.Objects;

/**
 * Authoritative immutable job envelope returned on admission, status lookup, or reconciliation (JH-01).
 */
public record HarnessJobEnvelope(
        String contractVersion,
        String jobId,
        String idempotencyKey,
        String issuer,
        String actingInstance,
        String role,
        String scope,
        String leaseId,
        ExecutionMode mode,
        HarnessJobState state,
        String resolvedModelId,
        String resolvedProviderId,
        ProviderClass providerClass,
        String policyRevision,
        String inputDigest,
        JobBudget effectiveBudget,
        Instant createdAt,
        Instant updatedAt,
        Instant deadlineAt,
        int attemptCount,
        String terminalReason,
        boolean reconciled
) {
    public HarnessJobEnvelope {
        Objects.requireNonNull(contractVersion, "contractVersion is required");
        Objects.requireNonNull(jobId, "jobId is required");
        Objects.requireNonNull(idempotencyKey, "idempotencyKey is required");
        Objects.requireNonNull(issuer, "issuer is required");
        Objects.requireNonNull(actingInstance, "actingInstance is required");
        Objects.requireNonNull(role, "role is required");
        Objects.requireNonNull(scope, "scope is required");
        Objects.requireNonNull(leaseId, "leaseId is required");
        Objects.requireNonNull(mode, "mode is required");
        Objects.requireNonNull(state, "state is required");
        Objects.requireNonNull(inputDigest, "inputDigest is required");
        Objects.requireNonNull(effectiveBudget, "effectiveBudget is required");
        Objects.requireNonNull(createdAt, "createdAt is required");
        Objects.requireNonNull(updatedAt, "updatedAt is required");
        Objects.requireNonNull(deadlineAt, "deadlineAt is required");
        if (attemptCount < 0) {
            throw new IllegalArgumentException("attemptCount must be non-negative");
        }
    }

    public HarnessJobEnvelope withState(HarnessJobState nextState, Instant now, String reason) {
        return new HarnessJobEnvelope(
                contractVersion,
                jobId,
                idempotencyKey,
                issuer,
                actingInstance,
                role,
                scope,
                leaseId,
                mode,
                nextState,
                resolvedModelId,
                resolvedProviderId,
                providerClass,
                policyRevision,
                inputDigest,
                effectiveBudget,
                createdAt,
                now,
                deadlineAt,
                attemptCount,
                reason,
                false
        );
    }

    public HarnessJobEnvelope asReconciled() {
        return new HarnessJobEnvelope(
                contractVersion,
                jobId,
                idempotencyKey,
                issuer,
                actingInstance,
                role,
                scope,
                leaseId,
                mode,
                state,
                resolvedModelId,
                resolvedProviderId,
                providerClass,
                policyRevision,
                inputDigest,
                effectiveBudget,
                createdAt,
                updatedAt,
                deadlineAt,
                attemptCount,
                terminalReason,
                true
        );
    }
}
