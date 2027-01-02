package org.nexus.core.harness.contract;

import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.UUID;

/**
 * Immutable, versioned portable job submission request (JH-01).
 * Public receipts exclude raw caller overrides, credentials, and URLs.
 */
public record HarnessJobRequest(
        String contractVersion,
        String jobId,
        String idempotencyKey,
        String issuer,
        String requester,
        String role,
        String scope,
        String leaseId,
        ExecutionMode mode,
        String contextRef,
        String inputDigest,
        String expectedResultSchema,
        JobBudget budget,
        Map<String, String> overrides
) {
    public HarnessJobRequest {
        if (contractVersion == null || contractVersion.isBlank()) {
            throw new IllegalArgumentException("contractVersion is required");
        }
        if (issuer == null || issuer.isBlank()) {
            throw new IllegalArgumentException("issuer is required");
        }
        if (requester == null || requester.isBlank()) {
            throw new IllegalArgumentException("requester is required");
        }
        if (role == null || role.isBlank()) {
            throw new IllegalArgumentException("role is required");
        }
        if (scope == null || scope.isBlank()) {
            throw new IllegalArgumentException("scope is required");
        }
        if (leaseId == null || leaseId.isBlank()) {
            throw new IllegalArgumentException("leaseId is required");
        }
        if (mode == null) {
            throw new IllegalArgumentException("mode is required");
        }
        if (inputDigest == null || inputDigest.isBlank()) {
            throw new IllegalArgumentException("inputDigest is required");
        }
        if (budget == null) {
            throw new IllegalArgumentException("budget is required");
        }
        jobId = (jobId == null || jobId.isBlank()) ? UUID.randomUUID().toString() : jobId.trim();
        idempotencyKey = (idempotencyKey == null || idempotencyKey.isBlank())
                ? jobId
                : idempotencyKey.trim();
        contractVersion = contractVersion.trim();
        issuer = issuer.trim();
        requester = requester.trim();
        role = role.trim();
        scope = scope.trim();
        leaseId = leaseId.trim();
        inputDigest = inputDigest.trim();
        overrides = overrides == null
                ? Map.of()
                : Collections.unmodifiableMap(new LinkedHashMap<>(overrides));
    }
}
