package org.nexus.solscript.commit;

import org.nexus.solscript.commit.GovernedDispatchModels.DispatchPolicyConfig;
import org.springframework.stereotype.Service;

import java.util.Objects;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Runtime-updatable versioned policy metadata store for GS-07.
 * Allows changing dispatch policy without rebuilding the JVM binary.
 */
@Service
public class GovernedDispatchPolicyStore {

    public static final DispatchPolicyConfig DEFAULT_POLICY = new DispatchPolicyConfig(
        "gs07-policy-v1",
        true,
        false,
        true
    );

    private final AtomicReference<DispatchPolicyConfig> current = new AtomicReference<>(DEFAULT_POLICY);

    public DispatchPolicyConfig current() {
        return current.get();
    }

    public DispatchPolicyConfig update(DispatchPolicyConfig next) {
        Objects.requireNonNull(next, "policy must not be null");
        if (next.policyVersion() == null || next.policyVersion().isBlank()) {
            throw new IllegalArgumentException("policyVersion is required");
        }
        current.set(next);
        return next;
    }

    public void resetDefault() {
        current.set(DEFAULT_POLICY);
    }
}
