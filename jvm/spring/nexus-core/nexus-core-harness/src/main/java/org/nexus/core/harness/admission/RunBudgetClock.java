package org.nexus.core.harness.admission;

import java.time.Clock;
import java.time.Instant;
import java.util.Objects;

/**
 * Single-run wall-clock deadline authority for governed harness jobs (JH-03).
 * Clamps requested durations to {@code [1_000 ms, 7_200_000 ms]}.
 */
public class RunBudgetClock {

    public static final long MIN_DURATION_MS = 1_000L;
    public static final long MAX_DURATION_MS = 7_200_000L;

    private final Clock clock;

    public RunBudgetClock(Clock clock) {
        this.clock = Objects.requireNonNull(clock, "clock is required");
    }

    public static RunBudgetClock systemUtc() {
        return new RunBudgetClock(Clock.systemUTC());
    }

    public Instant now() {
        return clock.instant();
    }

    public long clampDurationMs(long requestedMs) {
        if (requestedMs < MIN_DURATION_MS) {
            return MIN_DURATION_MS;
        }
        if (requestedMs > MAX_DURATION_MS) {
            return MAX_DURATION_MS;
        }
        return requestedMs;
    }

    public Instant computeDeadline(Instant startedAt, long requestedMs) {
        Objects.requireNonNull(startedAt, "startedAt is required");
        return startedAt.plusMillis(clampDurationMs(requestedMs));
    }

    public boolean isExpired(Instant deadline) {
        Objects.requireNonNull(deadline, "deadline is required");
        return !now().isBefore(deadline);
    }
}
