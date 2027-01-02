package org.nexus.core.harness.policy;

import org.nexus.core.harness.contract.ExecutionMode;
import org.nexus.core.harness.contract.ProviderClass;

import java.util.Objects;

/**
 * Local Tackle role-to-model binding candidate evaluated under JH-02 policy.
 */
public record TackleModelBinding(
        String bindingId,
        String role,
        String scope,
        String providerId,
        String modelId,
        ProviderClass providerClass,
        ExecutionMode supportedMode,
        boolean active,
        boolean deprecated,
        boolean verified,
        int priority,
        long costCeilingMicros,
        String policyRevision
) {
    public TackleModelBinding {
        Objects.requireNonNull(bindingId, "bindingId is required");
        Objects.requireNonNull(role, "role is required");
        Objects.requireNonNull(scope, "scope is required");
        Objects.requireNonNull(providerId, "providerId is required");
        Objects.requireNonNull(modelId, "modelId is required");
        Objects.requireNonNull(providerClass, "providerClass is required");
        Objects.requireNonNull(supportedMode, "supportedMode is required");
        Objects.requireNonNull(policyRevision, "policyRevision is required");
        if (costCeilingMicros < 0) {
            throw new IllegalArgumentException("costCeilingMicros must be non-negative");
        }
    }
}
