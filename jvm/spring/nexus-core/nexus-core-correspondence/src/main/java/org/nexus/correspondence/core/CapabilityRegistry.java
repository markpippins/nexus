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
  public record Capability(String name, String version, List<String> fields, int maxPage, boolean verified, String audience, boolean disclosable) {
    public Capability(String name, String version, List<String> fields, int maxPage, boolean verified, String audience) {
      this(name, version, fields, maxPage, verified, audience, true);
    }
  }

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
          Map.of(), "pol-1", null, null, List.of(), "deny", null, null, null, null);
    }

    public Binding(String peer, String audience, Set<String> allowed, Set<String> revisions, boolean revoked,
                   Instant validFrom, Instant validUntil, Instant evidenceAt, long freshnessMs,
                   int classificationCeiling, Map<String, List<String>> approvedFields) {
      this(peer, audience, allowed, revisions, revoked, validFrom, validUntil, evidenceAt, freshnessMs,
          classificationCeiling, approvedFields, "pol-1", null, null, List.of(), "deny", null, null, null, null);
    }

    public Binding(String peer, String audience, Set<String> allowed, Set<String> revisions, boolean revoked,
                   Instant validFrom, Instant validUntil, Instant evidenceAt, long freshnessMs,
                   int classificationCeiling, Map<String, List<String>> approvedFields, String policyVersion,
                   Set<String> allowedRoles, Set<String> allowedScopes, List<RoleOpportunity> opportunities) {
      this(peer, audience, allowed, revisions, revoked, validFrom, validUntil, evidenceAt, freshnessMs,
          classificationCeiling, approvedFields, policyVersion, allowedRoles, allowedScopes, opportunities,
          "deny", null, null, null, null);
    }
  }

  private final Map<String, Capability> caps = new HashMap<>();
  private final Map<String, Binding> bindings = new HashMap<>();
  private final Map<String, RoleOpportunity> opportunities = new LinkedHashMap<>();

  public void publish(Capability c) {
    caps.put(c.name() + "/" + c.version(), c);
  }

  public void publishOpportunity(RoleOpportunity opp) {
    opportunities.put(opp.opportunityId(), opp);
  }

  public void bind(Binding b) {
    bindings.put(b.peer(), b);
  }

  public Optional<Binding> findBinding(String peer) {
    if (peer == null || peer.isBlank()) {
      return Optional.empty();
    }
    return Optional.ofNullable(bindings.get(peer));
  }

  public void revoke(String p) {
    var b = bindings.get(p);
    if (b != null) {
      bindings.put(p, new Binding(b.peer(), b.audience(), b.allowed(), b.revisions(), true,
          b.validFrom(), b.validUntil(), b.evidenceAt(), b.freshnessMs(), b.classificationCeiling(),
          b.approvedFields(), b.policyVersion(), b.allowedRoles(), b.allowedScopes(), b.opportunities(),
          b.exportPolicy(), b.authScheme(), b.keyId(), b.publicKeyPem(), b.secretEnvRef()));
    }
  }

  public void updatePolicyVersion(String p, String policyVersion) {
    var b = bindings.get(p);
    if (b != null) {
      bindings.put(p, new Binding(b.peer(), b.audience(), b.allowed(), b.revisions(), b.revoked(),
          b.validFrom(), b.validUntil(), b.evidenceAt(), b.freshnessMs(), b.classificationCeiling(),
          b.approvedFields(), policyVersion, b.allowedRoles(), b.allowedScopes(), b.opportunities(),
          b.exportPolicy(), b.authScheme(), b.keyId(), b.publicKeyPem(), b.secretEnvRef()));
    }
  }

  /** Legacy discovery returning filtered Capabilities (retained for corpus test backwards compatibility). */
  public List<Capability> discover(String peer, String audience, String revision) {
    var b = authorizeBinding(peer, audience, Instant.now());
    if (!b.revisions().contains(revision)) {
      throw new CorrespondenceService.Rejected("DISCLOSURE_REFUSED");
    }
    return caps.values().stream()
        .filter(c -> c.disclosable() && c.version().equals(revision) && b.allowed().contains(c.name()) && c.verified()
            && classification(c.audience()) <= b.classificationCeiling())
        .map(c -> {
          var approved = b.approvedFields().getOrDefault(c.name(), b.approvedFields().isEmpty() ? c.fields() : List.of());
          return new Capability(c.name(), c.version(), c.fields().stream().filter(approved::contains).toList(),
              c.maxPage(), c.verified(), c.audience(), c.disclosable());
        })
        .filter(c -> !c.fields().isEmpty())
        .toList();
  }

  public PeerDiscoveryResponse discoverResponse(String peer, String audience, String revisionsCsv) {
    return discoverResponse(peer, audience, revisionsCsv, null);
  }

  /**
   * Dual-gate NC-04 peer discovery: authorizes before preparation and re-checks binding & policyVersion
   * at response release. Advertises filtered contracts and visiting-role opportunities (fail-closed).
   */
  public PeerDiscoveryResponse discoverResponse(String peer, String audience, String revisionsCsv, Runnable beforeReleaseHook) {
    Instant now = Instant.now();
    Binding pre = authorizeBinding(peer, audience, now);
    String prePolicyVersion = pre.policyVersion();

    List<String> requested = (revisionsCsv == null || revisionsCsv.isBlank())
        ? List.of("1.0")
        : Arrays.stream(revisionsCsv.split(",")).map(String::trim).filter(s -> !s.isEmpty()).toList();
    String negotiatedRevision = requested.stream().filter(pre.revisions()::contains).findFirst()
        .orElseThrow(() -> new CorrespondenceService.Rejected("INCOMPATIBLE_VERSION"));

    List<PublishedContractSummary> contracts = caps.values().stream()
        .filter(c -> c.disclosable() && c.version().equals(negotiatedRevision) && pre.allowed().contains(c.name())
            && classification(c.audience()) <= pre.classificationCeiling())
        .map(c -> {
          List<String> approved = pre.approvedFields().getOrDefault(c.name(), pre.approvedFields().isEmpty() ? c.fields() : List.of());
          List<String> filteredFields = c.fields().stream().filter(approved::contains).toList();
          String verificationState = c.verified() ? "locally_verified" : "unverified_claim";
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
  public VisitingAdmissionVerdict evaluateVisitingAdmission(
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
        || isEvidenceExpired(b, now)) {
      throw new CorrespondenceService.Rejected("DISCLOSURE_REFUSED");
    }
    return b;
  }

  private static boolean isEvidenceExpired(Binding b, Instant now) {
    if (b.freshnessMs() == Long.MAX_VALUE) {
      return false;
    }
    return now.isAfter(b.evidenceAt().plusMillis(b.freshnessMs()));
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

      boolean fresh = opp.verified() && opp.verifiedAt() != null
          && (binding.freshnessMs() == Long.MAX_VALUE || !now.isAfter(opp.verifiedAt().plusMillis(binding.freshnessMs())));
      result.add(new RoleOpportunitySummary(
          opp.opportunityId(),
          opp.role(),
          opp.scope(),
          opp.channel(),
          opp.requiredDoctrineDigest(),
          opp.maxTtlSeconds(),
          opp.maxBudgetUnits(),
          opp.classification(),
          fresh ? "locally_verified" : "unverified_claim"
      ));
    }
    result.sort(Comparator.comparing(RoleOpportunitySummary::opportunityId));
    return result;
  }

  private static boolean isBlank(String s) {
    return s == null || s.isBlank();
  }

  private static int classification(String a) {
    return switch (a) {
      case "public" -> 0;
      case "internal" -> 1;
      case "restricted" -> 2;
      default -> 3;
    };
  }
}
