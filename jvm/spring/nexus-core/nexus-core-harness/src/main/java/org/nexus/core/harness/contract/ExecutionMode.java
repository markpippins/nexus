package org.nexus.core.harness.contract;

/**
 * Execution mode requested by a governed harness job (JH-01).
 * PTY capability is separately declared and never implicitly substituted.
 */
public enum ExecutionMode {
    DIRECT_MODEL(false),
    SUPERVISED_CLI(true),
    MEDIATED_AGENT(false);

    private final boolean ptyCapable;

    ExecutionMode(boolean ptyCapable) {
        this.ptyCapable = ptyCapable;
    }

    public boolean isPtyCapable() {
        return ptyCapable;
    }
}
