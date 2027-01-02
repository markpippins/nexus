package org.nexus.core.harness.policy;

import java.util.ArrayList;
import java.util.List;
import java.util.Objects;
import java.util.Set;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Thread-safe in-memory implementation of {@link TacklePolicyPort} for local configuration
 * and offline verification (JH-02).
 */
public class InMemoryTacklePolicyStore implements TacklePolicyPort {

    private final String instanceId;
    private final AtomicReference<String> policyRevision;
    private final CopyOnWriteArrayList<TackleModelBinding> bindings = new CopyOnWriteArrayList<>();
    private final Set<String> syntheticAllowedScopes = ConcurrentHashMap.newKeySet();

    public InMemoryTacklePolicyStore(String instanceId, String initialPolicyRevision) {
        this.instanceId = Objects.requireNonNull(instanceId, "instanceId is required").trim();
        this.policyRevision = new AtomicReference<>(
                Objects.requireNonNull(initialPolicyRevision, "initialPolicyRevision is required").trim());
    }

    public void addBinding(TackleModelBinding binding) {
        Objects.requireNonNull(binding, "binding is required");
        bindings.add(binding);
    }

    public void allowSyntheticScope(String scope) {
        if (scope != null && !scope.isBlank()) {
            syntheticAllowedScopes.add(scope.trim());
        }
    }

    public void rotatePolicyRevision(String nextRevision) {
        policyRevision.set(Objects.requireNonNull(nextRevision, "nextRevision is required").trim());
    }

    @Override
    public String localInstanceId() {
        return instanceId;
    }

    @Override
    public String currentPolicyRevision() {
        return policyRevision.get();
    }

    @Override
    public List<TackleModelBinding> findBindings(String role, String scope) {
        List<TackleModelBinding> matches = new ArrayList<>();
        for (TackleModelBinding b : bindings) {
            if (b.role().equals(role) && b.scope().equals(scope)) {
                matches.add(b);
            }
        }
        return List.copyOf(matches);
    }

    @Override
    public boolean isSyntheticAllowedForScope(String scope) {
        return scope != null && syntheticAllowedScopes.contains(scope.trim());
    }
}
