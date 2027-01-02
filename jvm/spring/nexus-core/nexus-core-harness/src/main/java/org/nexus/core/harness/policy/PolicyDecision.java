package org.nexus.core.harness.policy;

import java.util.List;
import java.util.Objects;

/**
 * Deterministic, redacted outcome of local Tackle policy resolution (JH-02).
 * Never contains raw caller URLs, headers, or credential values.
 */
public record PolicyDecision(
        boolean allowed,
        String reasonCode,
        String explanation,
        TackleModelBinding selectedBinding,
        List<String> excludedReasons,
        String policyRevision
) {
    public PolicyDecision {
        Objects.requireNonNull(reasonCode, "reasonCode is required");
        Objects.requireNonNull(explanation, "explanation is required");
        excludedReasons = excludedReasons == null ? List.of() : List.copyOf(excludedReasons);
    }

    public static PolicyDecision allow(
            TackleModelBinding binding,
            List<String> excludedReasons,
            String policyRevision
    ) {
        Objects.requireNonNull(binding, "selectedBinding is required when allowed");
        return new PolicyDecision(
                true,
                "OK",
                "Resolved verified binding " + binding.bindingId()
                        + " (" + binding.providerClass() + ") for role " + binding.role(),
                binding,
                excludedReasons,
                policyRevision
        );
    }

    public static PolicyDecision deny(
            String reasonCode,
            String explanation,
            List<String> excludedReasons,
            String policyRevision
    ) {
        return new PolicyDecision(false, reasonCode, explanation, null, excludedReasons, policyRevision);
    }
}
