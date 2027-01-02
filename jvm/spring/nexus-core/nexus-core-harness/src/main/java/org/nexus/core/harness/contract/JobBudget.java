package org.nexus.core.harness.contract;

/**
 * Bounded execution budget for a single harness job attempt (JH-01 / JH-03).
 * Keeps lease units distinct from wall-clock duration, provider tokens, and cost ceilings.
 */
public record JobBudget(
        long maxDurationMs,
        int maxTokens,
        long maxCostMicros,
        int maxLeaseUnits
) {
    public JobBudget {
        if (maxDurationMs <= 0) {
            throw new IllegalArgumentException("maxDurationMs must be positive");
        }
        if (maxTokens <= 0) {
            throw new IllegalArgumentException("maxTokens must be positive");
        }
        if (maxCostMicros < 0) {
            throw new IllegalArgumentException("maxCostMicros must be non-negative");
        }
        if (maxLeaseUnits <= 0) {
            throw new IllegalArgumentException("maxLeaseUnits must be positive");
        }
    }

    public JobBudget withMaxDurationMs(long clampedDurationMs) {
        return new JobBudget(clampedDurationMs, maxTokens, maxCostMicros, maxLeaseUnits);
    }
}
