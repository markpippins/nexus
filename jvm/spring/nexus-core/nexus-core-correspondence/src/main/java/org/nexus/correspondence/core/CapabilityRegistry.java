package org.nexus.correspondence.core;

import org.nexus.correspondence.model.CorrespondenceModels.PeerDiscoveryResponse;
import org.nexus.correspondence.model.CorrespondenceModels.PublishedContractSummary;
import org.nexus.correspondence.model.CorrespondenceModels.RoleOpportunitySummary;
import org.nexus.correspondence.model.CorrespondenceModels.VisitingAdmissionRequest;
import org.nexus.correspondence.model.CorrespondenceModels.VisitingAdmissionVerdict;

import java.time.Instant;
import java.util.*;

/** NC-04 local disclosure & visiting-lease admission authority. Refusal intentionally does not reveal whether a capability exists. */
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

  public record RoleOpportunity(
      String opportunityId,
      String role,
      String scope,
      String channel,
      String requiredDoctrineDigest,
      int maxTtlSeconds,
      int maxBudgetUnits,
      String classification,
      boolean verified,
      Instant verifiedAt,
      boolean disclosable,
      Set<String> authorizedPeers
  ) {
    public RoleOpportunity(
        String opportunityId, String role, String scope, String channel,
        String requiredDoctrineDigest, int maxTtlSeconds, int maxBudgetUnits,
        String classification, boolean verified, boolean disclosable, Set<String> authorizedPeers) {
      this(opportunityId, role, scope, channel, requiredDoctrineDigest, maxTtlSeconds, maxBudgetUnits,
          classification, verified, Instant.now(), disclosable, authorizedPeers);
    }
  }

  public record Binding(
      String peer,
      String audience,
      Set<String> allowed,
      Set<String> revisions,
      boolean revoked,
      Instant validFrom,
      Instant validUntil,
      Instant evidenceAt,
      long freshnessMs,
      int classificationCeiling,
      Map<String, List<String>> approvedFields,
      Set<String> allowedOperations,
      Set<String> artifactNamespaces,
      String policyVersion,
      Set<String> allowedRoles,
      Set<String> allowedScopes,
      List<RoleOpportunity> opportunities,
      String exportPolicy,
      String authScheme,
      String keyId,
      String publicKeyPem,
      String secretEnvRef
  ) {
    public Binding(String peer, String audience, Set<String> allowed, Set<String> revisions, boolean revoked) {
      this(peer, audience, allowed, revisions, revoked, Instant.MIN, Instant.MAX, Instant.now(), Long.MAX_VALUE, 3,
          Map.of(), allowed, Set.of("local"), "pol-1", null, null, List.of(), "deny", null, null, null, null);
    }

    public Binding(String peer, String audience, Set<String> allowed, Set<String> revisions, boolean revoked,
                   Instant validFrom, Instant validUntil, Instant evidenceAt, long freshnessMs,
                   int classificationCeiling, Map<String, List<String>> approvedFields) {
      this(peer, audience, allowed, revisions, revoked, validFrom, validUntil, evidenceAt, freshnessMs,
          classificationCeiling, approvedFields, allowed, Set.of("local"), "pol-1", null, null, List.of(),
          "deny", null, null, null, null);
    }

    public Binding(String peer, String audience, Set<String> allowed, Set<String> revisions, boolean revoked,
                   Instant validFrom, Instant validUntil, Instant evidenceAt, long freshnessMs,
                   int classificationCeiling, Map<String, List<String>> approvedFields,
                   Set<String> allowedOperations, Set<String> artifactNamespaces) {
      this(peer, audience, allowed, revisions, revoked, validFrom, validUntil, evidenceAt, freshnessMs,
          classificationCeiling, approvedFields, allowedOperations, artifactNamespaces, "pol-1", null, null, List.of(),
          "deny", null, null, null, null);
    }

    public Binding(String peer, String audience, Set<String> allowed, Set<String> revisions, boolean revoked,
                   Instant validFrom, Instant validUntil, Instant evidenceAt, long freshnessMs,
                   int classificationCeiling, Map<String, List<String>> approvedFields,
                   String policyVersion, Set<String> allowedRoles, Set<String> allowedScopes,
                   List<RoleOpportunity> opportunities) {
      this(peer, audience, allowed, revisions, revoked, validFrom, validUntil, evidenceAt, freshnessMs,
          classificationCeiling, approvedFields, allowed, Set.of("local"),
          policyVersion, allowedRoles, allowedScopes, opportunities, "deny", null, null, null, null);
    }

    public Binding(String peer, String audience, Set<String> allowed, Set<String> revisions, boolean revoked,
                   Instant validFrom, Instant validUntil, Instant evidenceAt, long freshnessMs,
                   int classificationCeiling, Map<String, List<String>> approvedFields,
                   String policyVersion, Set<String> allowedRoles, Set<String> allowedScopes,
                   List<RoleOpportunity> opportunities, String exportPolicy, String authScheme,
                   String keyId, String publicKeyPem, String secretEnvRef) {
      this(peer, audience, allowed, revisions, revoked, validFrom, validUntil, evidenceAt, freshnessMs,
          classificationCeiling, approvedFields, allowed, Set.of("local"),
          policyVersion, allowedRoles, allowedScopes, opportunities,
          exportPolicy, authScheme, keyId, publicKeyPem, secretEnvRef);
    }
  }

  private final Map<String, Publication> caps = new LinkedHashMap<>();
  private final Map<String, Binding> bindings = new HashMap<>();
  private final Map<String, RoleOpportunity> opportunities = new LinkedHashMap<>();

  public void publish(Capability capability) {
    publish(capability, capability.name(), "local", Instant.now());
  }

  public synchronized void publish(Capability capability, String operation, String namespace, Instant verifiedAt) {
    caps.put(capability.name() + "/" + capability.version(),
        new Publication(capability, operation, namespace, verifiedAt));
  }

  public synchronized void publishOpportunity(RoleOpportunity opp) {
    opportunities.put(opp.opportunityId(), opp);
  }

  public synchronized void bind(Binding binding) {
    bindings.put(binding.peer(), binding);
  }

  public synchronized Optional<Binding> findBinding(String peer) {
    if (peer == null || peer.isBlank()) {
      return Optional.empty();
    }
    return Optional.ofNullable(bindings.get(peer));
  }

  public synchronized void revoke(String peer) {
    var b = bindings.get(peer);
    if (b != null) {
      bindings.put(peer, new Binding(b.peer(), b.audience(), b.allowed(), b.revisions(), true,
          b.validFrom(), b.validUntil(), b.evidenceAt(), b.freshnessMs(), b.classificationCeiling(),
          b.approvedFields(), b.allowedOperations(), b.artifactNamespaces(),
          b.policyVersion(), b.allowedRoles(), b.allowedScopes(), b.opportunities(),
          b.exportPolicy(), b.authScheme(), b.keyId(), b.publicKeyPem(), b.secretEnvRef()));
    }
  }

  public synchronized void updatePolicyVersion(String peer, String policyVersion) {
    var b = bindings.get(peer);
    if (b != null) {
      bindings.put(peer, new Binding(b.peer(), b.audience(), b.allowed(), b.revisions(), b.revoked(),
          b.validFrom(), b.validUntil(), b.evidenceAt(), b.freshnessMs(), b.classificationCeiling(),
          b.approvedFields(), b.allowedOperations(), b.artifactNamespaces(),
          policyVersion, b.allowedRoles(), b.allowedScopes(), b.opportunities(),
          b.exportPolicy(), b.authScheme(), b.keyId(), b.publicKeyPem(), b.secretEnvRef()));
    }
  }

  public synchronized List<Capability> discover(String peer, String audience, String revision) {
    var now = Instant.now();
    var binding = authorizeBinding(peer, audience, now);
    if (!binding.revisions().contains(revision)) {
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

  public PeerDiscoveryResponse discoverResponse(String peer, String audience, String revisionsCsv) {
    return discoverResponse(peer, audience, revisionsCsv, null);
  }

  /**
   * Dual-gate NC-04 peer discovery: authorizes before preparation and re-checks binding & policyVersion
   * at response release. Advertises filtered contracts and visiting-role opportunities (fail-closed).
   */
  public synchronized PeerDiscoveryResponse discoverResponse(
      String peer, String audience, String revisionsCsv, Runnable beforeReleaseHook) {
    Instant now = Instant.now();
    Binding pre = authorizeBinding(peer, audience, now);
    String prePolicyVersion = pre.policyVersion();

    List<String> requested = (revisionsCsv == null || revisionsCsv.isBlank())
        ? List.of("1.0")
        : Arrays.stream(revisionsCsv.split(",")).map(String::trim).filter(s -> !s.isEmpty()).toList();
    String negotiatedRevision = requested.stream().filter(pre.revisions()::contains).findFirst()
        .orElseThrow(() -> new CorrespondenceService.Rejected("INCOMPATIBLE_VERSION"));

    List<PublishedContractSummary> contracts = caps.values().stream()
        .filter(entry -> {
          Capability c = entry.capability();
          return c.disclosable() && c.version().equals(negotiatedRevision)
              && pre.allowed().contains(c.name())
              && pre.allowedOperations().contains(entry.operation())
              && pre.artifactNamespaces().contains(entry.namespace())
              && classification(c.audience()) <= pre.classificationCeiling();
        })
        .map(entry -> {
          Capability c = entry.capability();
          List<String> approved = pre.approvedFields().getOrDefault(c.name(),
              pre.approvedFields().isEmpty() ? c.fields() : List.of());
          List<String> filteredFields = c.fields().stream().filter(approved::contains).toList();
          String verificationState = (c.verified() && fresh(entry.verifiedAt(), pre.freshnessMs(), now))
              ? "locally_verified" : "unverified_claim";
          return new PublishedContractSummary(c.name(), c.version(), filteredFields, c.maxPage(), verificationState);
        })
        .filter(c -> !c.approvedFields().isEmpty())
        .sorted(Comparator.comparing(PublishedContractSummary::contractName))
        .toList();

    List<RoleOpportunitySummary> advertisedOpportunities = filterOpportunitiesForBinding(pre, now);

    if (beforeReleaseHook != null) {
      beforeReleaseHook.run();
    }

    Binding release = authorizeBinding(peer, audience, now);
    if (!Objects.equals(release.policyVersion(), prePolicyVersion)) {
      throw new CorrespondenceService.Rejected("DISCLOSURE_REFUSED");
    }

    return new PeerDiscoveryResponse(
        release.peer(),
        release.audience(),
        release.policyVersion(),
        negotiatedRevision,
        contracts,
        advertisedOpportunities,
        false,
        false,
        false
    );
  }

  public VisitingAdmissionVerdict evaluateVisitingAdmission(String authenticatedPeer, VisitingAdmissionRequest request) {
    return evaluateVisitingAdmission(authenticatedPeer, request, null);
  }

  /**
   * NC-04 deterministic, non-commissioning visiting-lease admission evaluation.
   * Throws Rejected("INVALID_ORIGIN") for missing header (401), Rejected("DISCLOSURE_REFUSED") for
   * unenrolled/revoked/expired peer, origin mismatch, or policy change (403), and
   * Rejected("INVALID_ADMISSION_REQUEST") for malformed payloads (400).
   */
  public synchronized VisitingAdmissionVerdict evaluateVisitingAdmission(
      String authenticatedPeer, VisitingAdmissionRequest request, Runnable beforeReleaseHook) {
    if (authenticatedPeer == null || authenticatedPeer.isBlank()) {
      throw new CorrespondenceService.Rejected("INVALID_ORIGIN");
    }
    Instant now = Instant.now();
    Binding binding = bindings.get(authenticatedPeer);
    if (binding == null || binding.revoked() || now.isBefore(binding.validFrom()) || !now.isBefore(binding.validUntil())) {
      throw new CorrespondenceService.Rejected("DISCLOSURE_REFUSED");
    }
    if (request == null) {
      throw new CorrespondenceService.Rejected("INVALID_ADMISSION_REQUEST");
    }
    if (!Objects.equals(request.originInstanceId(), authenticatedPeer)) {
      throw new CorrespondenceService.Rejected("DISCLOSURE_REFUSED");
    }
    if (isBlank(request.homeLeaseRef()) || isBlank(request.role()) || isBlank(request.requestedScope())
        || isBlank(request.channel()) || isBlank(request.presentedDoctrineDigest())
        || request.ttlSeconds() <= 0 || request.budgetUnits() <= 0) {
      throw new CorrespondenceService.Rejected("INVALID_ADMISSION_REQUEST");
    }

    String prePolicyVersion = binding.policyVersion();

    if ("default".equals(request.requestedScope())) {
      return new VisitingAdmissionVerdict("denied", "DEFAULT_SCOPE_FORBIDDEN", false, 0, null);
    }

    List<RoleOpportunitySummary> advertised = filterOpportunitiesForBinding(binding, now);
    Optional<RoleOpportunitySummary> matchedOpt = advertised.stream()
        .filter(o -> Objects.equals(o.role(), request.role())
            && Objects.equals(o.scope(), request.requestedScope())
            && Objects.equals(o.channel(), request.channel()))
        .findFirst();

    if (matchedOpt.isEmpty()) {
      return new VisitingAdmissionVerdict("denied", "OPPORTUNITY_NOT_ADVERTISED", false, 0, null);
    }
    RoleOpportunitySummary matched = matchedOpt.get();

    if (request.ttlSeconds() > matched.maxTtlSeconds()) {
      return new VisitingAdmissionVerdict("denied", "TTL_EXCEEDS_CEILING", false, 0, matched.opportunityId());
    }
    if (request.budgetUnits() > matched.maxBudgetUnits()) {
      return new VisitingAdmissionVerdict("denied", "BUDGET_EXCEEDS_CEILING", false, 0, matched.opportunityId());
    }
    if (!Objects.equals(request.presentedDoctrineDigest(), matched.requiredDoctrineDigest())) {
      return new VisitingAdmissionVerdict("denied", "DOCTRINE_DIGEST_MISMATCH", false, 0, matched.opportunityId());
    }

    if (beforeReleaseHook != null) {
      beforeReleaseHook.run();
    }

    Binding release = bindings.get(authenticatedPeer);
    if (release == null || release.revoked() || now.isBefore(release.validFrom()) || !now.isBefore(release.validUntil())
        || !Objects.equals(release.policyVersion(), prePolicyVersion)) {
      throw new CorrespondenceService.Rejected("DISCLOSURE_REFUSED");
    }

    return new VisitingAdmissionVerdict("admitted", "ADMITTED", false, 0, matched.opportunityId());
  }

  private Binding authorizeBinding(String peer, String audience, Instant now) {
    if (peer == null || peer.isBlank()) {
      throw new CorrespondenceService.Rejected("INVALID_ORIGIN");
    }
    var b = bindings.get(peer);
    if (b == null || b.revoked() || !Objects.equals(b.audience(), audience)
        || now.isBefore(b.validFrom()) || !now.isBefore(b.validUntil())
        || !fresh(b.evidenceAt(), b.freshnessMs(), now)) {
      throw new CorrespondenceService.Rejected("DISCLOSURE_REFUSED");
    }
    return b;
  }

  private static boolean fresh(Instant at, long age, Instant now) {
    if (at == null || at.isAfter(now) || age < 0) {
      return false;
    }
    if (age == Long.MAX_VALUE) {
      return true;
    }
    return !at.isBefore(now.minusMillis(age));
  }

  private List<RoleOpportunitySummary> filterOpportunitiesForBinding(Binding binding, Instant now) {
    record Candidate(RoleOpportunity opp, boolean peerScoped) {}
    List<Candidate> candidates = new ArrayList<>();
    Set<String> seenIds = new HashSet<>();
    if (binding.opportunities() != null) {
      for (RoleOpportunity opp : binding.opportunities()) {
        if (seenIds.add(opp.opportunityId())) {
          candidates.add(new Candidate(opp, true));
        }
      }
    }
    for (RoleOpportunity opp : opportunities.values()) {
      if (seenIds.add(opp.opportunityId())) {
        candidates.add(new Candidate(opp, false));
      }
    }

    List<RoleOpportunitySummary> result = new ArrayList<>();
    for (Candidate c : candidates) {
      RoleOpportunity opp = c.opp();
      if (!opp.disclosable()) continue;
      if (isBlank(opp.scope()) || "default".equals(opp.scope())) continue;
      if (classification(opp.classification()) > binding.classificationCeiling()) continue;

      if (opp.authorizedPeers() != null && !opp.authorizedPeers().contains(binding.peer())) {
        continue;
      }
      if (!c.peerScoped()) {
        boolean explicitlyAuthorized = opp.authorizedPeers() != null && opp.authorizedPeers().contains(binding.peer());
        boolean hasRoleGrant = binding.allowedRoles() != null && !binding.allowedRoles().isEmpty();
        if (!explicitlyAuthorized && !hasRoleGrant) {
          continue;
        }
      }
      if (binding.allowedRoles() != null && !binding.allowedRoles().contains(opp.role())) {
        continue;
      }
      if (binding.allowedScopes() != null && !binding.allowedScopes().contains(opp.scope())) {
        continue;
      }

      boolean isFresh = opp.verified() && fresh(opp.verifiedAt(), binding.freshnessMs(), now);
      result.add(new RoleOpportunitySummary(
          opp.opportunityId(),
          opp.role(),
          opp.scope(),
          opp.channel(),
          opp.requiredDoctrineDigest(),
          opp.maxTtlSeconds(),
          opp.maxBudgetUnits(),
          opp.classification(),
          isFresh ? "locally_verified" : "unverified_claim"
      ));
    }
    result.sort(Comparator.comparing(RoleOpportunitySummary::opportunityId));
    return result;
  }

  private static boolean isBlank(String s) {
    return s == null || s.isBlank();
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
