package org.nexus.core.harness.policy;

import java.util.List;

/**
 * Read-only port to local Tackle configuration and policy metadata (JH-02).
 * Each installation owns its own instance identity, policy revision, and model bindings.
 */
public interface TacklePolicyPort {

    /** Local installation identity (e.g. "iridium" or "titanium"). */
    String localInstanceId();

    /** Current local Tackle policy revision identifier. */
    String currentPolicyRevision();

    /** Candidate bindings registered for the given role and scope. */
    List<TackleModelBinding> findBindings(String role, String scope);

    /** Whether synthetic stub providers are permitted for the given scope. */
    boolean isSyntheticAllowedForScope(String scope);
}
