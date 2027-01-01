package org.nexus.correspondence.core;

import java.time.Instant;
import java.util.*;

/** NC-04 local disclosure authority. Refusal intentionally does not reveal whether a capability exists. */
public final class CapabilityRegistry {
    public record Capability(String name, String version, List<String> fields, int maxPage,
                             boolean verified, String audience, boolean disclosable) {
        public Capability(String name, String version, List<String> fields, int maxPage,
                          boolean verified, String audience) {
            this(name, version, fields, maxPage, verified, audience, true);
        }
    }

    // Operation, namespace and evidence time are authorization inputs, not publishable fields.
    private record Publication(Capability capability, String operation, String namespace, Instant verifiedAt) {}

    public record Binding(String peer, String audience, Set<String> allowed, Set<String> revisions,
                          boolean revoked, Instant validFrom, Instant validUntil, Instant evidenceAt,
                          long freshnessMs, int classificationCeiling, Map<String,List<String>> approvedFields,
                          Set<String> allowedOperations, Set<String> artifactNamespaces) {
        // Compatibility for callers registering explicit local contracts in code.
        public Binding(String peer, String audience, Set<String> allowed, Set<String> revisions,
                       boolean revoked, Instant validFrom, Instant validUntil, Instant evidenceAt,
                       long freshnessMs, int ceiling, Map<String,List<String>> approvedFields) {
            this(peer, audience, allowed, revisions, revoked, validFrom, validUntil, evidenceAt,
                    freshnessMs, ceiling, approvedFields, allowed, Set.of("local"));
        }

        public Binding(String peer, String audience, Set<String> allowed, Set<String> revisions, boolean revoked) {
            this(peer, audience, allowed, revisions, revoked, Instant.MIN, Instant.MAX,
                    Instant.now(), Long.MAX_VALUE, 3, Map.of());
        }
    }

    private final Map<String, Publication> caps = new LinkedHashMap<>();
    private final Map<String, Binding> bindings = new HashMap<>();

    public void publish(Capability capability) {
        publish(capability, capability.name(), "local", Instant.now());
    }

    public synchronized void publish(Capability capability, String operation, String namespace, Instant verifiedAt) {
        caps.put(capability.name() + "/" + capability.version(),
                new Publication(capability, operation, namespace, verifiedAt));
    }

    public synchronized void bind(Binding binding) { bindings.put(binding.peer(), binding); }
    public synchronized void revoke(String peer) { bindings.remove(peer); }

    public synchronized List<Capability> discover(String peer, String audience, String revision) {
        var binding = bindings.get(peer);
        var now = Instant.now();
        if (binding == null || binding.revoked() || !Objects.equals(binding.audience(), audience)
                || !binding.revisions().contains(revision) || now.isBefore(binding.validFrom())
                || !now.isBefore(binding.validUntil())
                || !fresh(binding.evidenceAt(), binding.freshnessMs(), now)) {
            throw new CorrespondenceService.Rejected("DISCLOSURE_REFUSED");
        }
        var result = new ArrayList<Capability>();
        for (var entry : caps.values()) {
            Capability cap = entry.capability();
            if (!cap.disclosable() || !cap.version().equals(revision) || !cap.verified()
                    || !binding.allowed().contains(cap.name())
                    || !binding.allowedOperations().contains(entry.operation())
                    || !binding.artifactNamespaces().contains(entry.namespace())
                    || !fresh(entry.verifiedAt(), binding.freshnessMs(), now)
                    || classification(cap.audience()) > binding.classificationCeiling()) continue;
            var approved = binding.approvedFields().getOrDefault(cap.name(),
                    binding.approvedFields().isEmpty() ? cap.fields() : List.of());
            var fields = cap.fields().stream().filter(approved::contains).toList();
            if (!fields.isEmpty()) {
                result.add(new Capability(cap.name(), cap.version(), fields, cap.maxPage(),
                        cap.verified(), cap.audience(), cap.disclosable()));
            }
        }
        return List.copyOf(result);
    }

    private static boolean fresh(Instant at, long age, Instant now) {
        return at != null && !at.isAfter(now) && age >= 0 && !at.isBefore(now.minusMillis(age));
    }

    public static int classification(String value) {
        return switch (value) {
            case "public" -> 0;
            case "internal" -> 1;
            case "restricted" -> 2;
            case "confidential" -> 3;
            default -> throw new IllegalArgumentException("unknown correspondence classification");
        };
    }
}
