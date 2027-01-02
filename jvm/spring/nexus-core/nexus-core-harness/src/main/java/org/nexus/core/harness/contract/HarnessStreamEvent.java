package org.nexus.core.harness.contract;

import java.time.Instant;
import java.util.Objects;

/**
 * Monotonically sequenced lifecycle event for cursor replay (JH-01).
 */
public record HarnessStreamEvent(
        String contractVersion,
        String jobId,
        long sequence,
        String eventType,
        HarnessJobState state,
        String detail,
        Instant occurredAt
) {
    public HarnessStreamEvent {
        Objects.requireNonNull(contractVersion, "contractVersion is required");
        Objects.requireNonNull(jobId, "jobId is required");
        Objects.requireNonNull(eventType, "eventType is required");
        Objects.requireNonNull(state, "state is required");
        Objects.requireNonNull(occurredAt, "occurredAt is required");
        if (sequence < 1) {
            throw new IllegalArgumentException("sequence must be >= 1");
        }
        detail = detail == null ? "" : detail;
    }
}
