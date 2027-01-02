package org.nexus.core.harness.mobility;

/**
 * Deterministic outcome of pre-admission doctrine verification (AM-03).
 */
public record DoctrineCheckResult(
        boolean verified,
        String code,
        String reason
) {
    public DoctrineCheckResult {
        if (code == null || code.isBlank()) {
            throw new IllegalArgumentException("code must not be blank");
        }
        if (reason == null || reason.isBlank()) {
            throw new IllegalArgumentException("reason must not be blank");
        }
    }

    public static DoctrineCheckResult verified(String reason) {
        return new DoctrineCheckResult(true, PreAdmissionDoctrineGuard.CODE_VERIFIED, reason);
    }

    public static DoctrineCheckResult refused(String code, String reason) {
        return new DoctrineCheckResult(false, code, reason);
    }
}
