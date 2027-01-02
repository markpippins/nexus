package org.nexus.core.harness.contract;

import java.time.Instant;
import java.util.Objects;

/**
 * Immutable evidence receipt recorded for every admitted, denied, interrupted,
 * timed-out, indeterminate, completed, or reconciled job outcome (JH-01 / JH-03).
 */
public record HarnessEvidenceReceipt(
        String receiptId,
        String contractVersion,
        String jobId,
        String idempotencyKey,
        String issuer,
        String actingInstance,
        String role,
        String scope,
        HarnessJobState outcomeState,
        String reasonCode,
        String reasonDetail,
        ProviderClass providerClass,
        String resolvedModelId,
        String policyRevision,
        String inputDigest,
        int leaseUnitsDebited,
        long elapsedMs,
        Instant recordedAt
) {
    public HarnessEvidenceReceipt {
        Objects.requireNonNull(receiptId, "receiptId is required");
        Objects.requireNonNull(contractVersion, "contractVersion is required");
        Objects.requireNonNull(jobId, "jobId is required");
        Objects.requireNonNull(idempotencyKey, "idempotencyKey is required");
        Objects.requireNonNull(issuer, "issuer is required");
        Objects.requireNonNull(actingInstance, "actingInstance is required");
        Objects.requireNonNull(role, "role is required");
        Objects.requireNonNull(scope, "scope is required");
        Objects.requireNonNull(outcomeState, "outcomeState is required");
        Objects.requireNonNull(reasonCode, "reasonCode is required");
        Objects.requireNonNull(inputDigest, "inputDigest is required");
        Objects.requireNonNull(recordedAt, "recordedAt is required");
        if (leaseUnitsDebited < 0) {
            throw new IllegalArgumentException("leaseUnitsDebited must be non-negative");
        }
        if (elapsedMs < 0) {
            throw new IllegalArgumentException("elapsedMs must be non-negative");
        }
        reasonDetail = reasonDetail == null ? "" : reasonDetail;
    }
}
