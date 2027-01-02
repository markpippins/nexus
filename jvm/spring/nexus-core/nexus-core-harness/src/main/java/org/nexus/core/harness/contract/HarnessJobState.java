package org.nexus.core.harness.contract;

/**
 * Lifecycle states of a governed harness job (JH-01 / JH-03).
 * Terminal states are immutable and may never transition back to ACCEPTED or RUNNING.
 */
public enum HarnessJobState {
    ACCEPTED(false),
    RUNNING(false),
    COMPLETED(true),
    FAILED(true),
    CANCELLED(true),
    TIMED_OUT(true),
    DENIED(true),
    INDETERMINATE(true);

    private final boolean terminal;

    HarnessJobState(boolean terminal) {
        this.terminal = terminal;
    }

    public boolean isTerminal() {
        return terminal;
    }

    public boolean isActive() {
        return !terminal;
    }

    public boolean canTransitionTo(HarnessJobState next) {
        if (next == null || this.terminal) {
            return false;
        }
        if (this == ACCEPTED) {
            return next == RUNNING
                    || next == COMPLETED
                    || next == FAILED
                    || next == CANCELLED
                    || next == TIMED_OUT
                    || next == INDETERMINATE;
        }
        // RUNNING
        return next == COMPLETED
                || next == FAILED
                || next == CANCELLED
                || next == TIMED_OUT
                || next == INDETERMINATE;
    }
}
