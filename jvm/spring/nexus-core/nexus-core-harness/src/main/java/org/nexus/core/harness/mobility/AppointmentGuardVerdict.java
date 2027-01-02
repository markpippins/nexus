package org.nexus.core.harness.mobility;

import java.time.Instant;
import java.util.Objects;

/**
 * Deterministic verdict emitted by {@link AppointmentOperationGuard} (AM-05).
 *
 * <p>Guarantees strict mutual exclusion between {@code effectPermitted} and {@code withheld},
 * and enforces zero foreign network calls and zero foreign debits in isolated evaluation.</p>
 */
public record AppointmentGuardVerdict(
        boolean effectPermitted,
        boolean withheld,
        String code,
        String reason,
        boolean issuerVerified,
        boolean doctrineVerified,
        int foreignCallsMade,
        int foreignDebits,
        String receiptId,
        Instant evaluatedAt
) {
    public AppointmentGuardVerdict {
        if (effectPermitted == withheld) {
            throw new IllegalArgumentException("effectPermitted and withheld must be mutually exclusive");
        }
        if (code == null || code.isBlank()) {
            throw new IllegalArgumentException("code must not be blank");
        }
        if (reason == null || reason.isBlank()) {
            throw new IllegalArgumentException("reason must not be blank");
        }
        if (foreignCallsMade != 0 || foreignDebits != 0) {
            throw new IllegalArgumentException("Isolated guard must make zero foreign calls and zero foreign debits");
        }
        if (receiptId == null || receiptId.isBlank()) {
            throw new IllegalArgumentException("receiptId must not be blank");
        }
        Objects.requireNonNull(evaluatedAt, "evaluatedAt is required");
    }

    public static AppointmentGuardVerdict allowed(String reason, String receiptId, Instant evaluatedAt) {
        return new AppointmentGuardVerdict(
                true,
                false,
                AppointmentOperationGuard.CODE_ALLOWED,
                reason,
                true,
                true,
                0,
                0,
                receiptId,
                evaluatedAt
        );
    }

    public static AppointmentGuardVerdict withheld(
            String code,
            String reason,
            boolean issuerVerified,
            boolean doctrineVerified,
            String receiptId,
            Instant evaluatedAt
    ) {
        return new AppointmentGuardVerdict(
                false,
                true,
                code,
                reason,
                issuerVerified,
                doctrineVerified,
                0,
                0,
                receiptId,
                evaluatedAt
        );
    }
}
