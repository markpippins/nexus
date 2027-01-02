package org.nexus.correspondence.api;

import com.fasterxml.jackson.core.type.TypeReference;
import org.nexus.correspondence.core.CanonicalJson;
import org.nexus.correspondence.core.CapabilityRegistry;
import org.nexus.correspondence.core.CorrespondenceService;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.*;

@Configuration
public class CorrespondenceConfiguration {
  @Bean
  public CorrespondenceService correspondenceService(
      @Value("${nexus.correspondence.store-path:${user.home}/.nexus/correspondence/state.json}") String storePath) {
    return new CorrespondenceService("titanium", 256 * 1024, Path.of(storePath));
  }

  /**
   * Load NC-04 peer bindings, publishable capabilities, and visiting-role opportunities from
   * NEXUS_CORRESPONDENCE_PEERS_CONFIG / nexus.correspondence.peers-config.
   * Fails closed (empty registry, zero opportunities) when unset or missing.
   */
  @Bean
  public CapabilityRegistry capabilityRegistry(
      @Value("${nexus.correspondence.peers-config:${NEXUS_CORRESPONDENCE_PEERS_CONFIG:}}") String peersConfigPath) {
    CapabilityRegistry reg = new CapabilityRegistry();
    loadPeersConfig(peersConfigPath, reg);
    return reg;
  }

  @SuppressWarnings("unchecked")
  public static int loadPeersConfig(String peersConfigPath, CapabilityRegistry reg) {
    if (peersConfigPath == null || peersConfigPath.isBlank()) {
      return 0;
    }
    Path p = Path.of(peersConfigPath);
    if (!Files.exists(p)) {
      return 0;
    }
    try {
      Map<String, Object> root = CanonicalJson.MAPPER.readValue(Files.readString(p), new TypeReference<>() {});
      int count = 0;
      List<Map<String, Object>> peers = (List<Map<String, Object>>) root.getOrDefault("peers", List.of());
      for (Map<String, Object> peer : peers) {
        String id = Objects.toString(peer.get("peerInstanceId"), "");
        String audience = Objects.toString(peer.get("audience"), "");
        Map<String, List<String>> approved = new LinkedHashMap<>();
        Object rawApproved = peer.get("approvedFields");
        if (rawApproved instanceof Map<?, ?> m) {
          for (var e : m.entrySet()) {
            approved.put(String.valueOf(e.getKey()), ((List<?>) e.getValue()).stream().map(String::valueOf).toList());
          }
        }
        Set<String> allowedContracts = new LinkedHashSet<>(approved.keySet());
        Set<String> revisions = new LinkedHashSet<>();
        for (Object r : (List<?>) peer.getOrDefault("supportedRevisions", List.of("1.0"))) {
          revisions.add(String.valueOf(r));
        }
        boolean revoked = Boolean.TRUE.equals(peer.get("revoked"));
        Instant validFrom = peer.get("validFrom") != null ? Instant.parse(String.valueOf(peer.get("validFrom"))) : Instant.MIN;
        Instant validUntil = peer.get("validUntil") != null ? Instant.parse(String.valueOf(peer.get("validUntil"))) : Instant.MAX;
        long freshnessMs = peer.get("evidenceFreshnessMaxAgeMs") instanceof Number n ? n.longValue() : Long.MAX_VALUE;
        int ceiling = switch (Objects.toString(peer.get("classificationCeiling"), "confidential")) {
          case "public" -> 0;
          case "internal" -> 1;
          case "restricted" -> 2;
          default -> 3;
        };
        String policyVersion = Objects.toString(peer.get("policyVersion"), "pol-1");
        Set<String> allowedRoles = peer.get("allowedRoles") instanceof List<?> list
            ? new LinkedHashSet<>(list.stream().map(String::valueOf).toList())
            : null;
        Set<String> allowedScopes = peer.get("allowedScopes") instanceof List<?> list
            ? new LinkedHashSet<>(list.stream().map(String::valueOf).toList())
            : null;
        List<CapabilityRegistry.RoleOpportunity> peerOpportunities = new ArrayList<>();
        if (peer.get("opportunities") instanceof List<?> rawPeerOpps) {
          for (Object o : rawPeerOpps) {
            if (o instanceof Map<?, ?> oppMap) {
              peerOpportunities.add(parseOpportunity((Map<String, Object>) oppMap));
            }
          }
        }
        String exportPolicy = peer.get("exportPolicy") != null ? String.valueOf(peer.get("exportPolicy")) : "deny";
        String authScheme = peer.get("authScheme") != null ? String.valueOf(peer.get("authScheme")) : null;
        String keyId = peer.get("keyId") != null ? String.valueOf(peer.get("keyId")) : null;
        String publicKeyPem = peer.get("publicKeyPem") != null ? String.valueOf(peer.get("publicKeyPem")) : null;
        String secretEnvRef = peer.get("secretEnvRef") != null ? String.valueOf(peer.get("secretEnvRef")) : null;
        reg.bind(new CapabilityRegistry.Binding(
            id, audience, allowedContracts, revisions, revoked, validFrom, validUntil, Instant.now(),
            freshnessMs, ceiling, approved, policyVersion, allowedRoles, allowedScopes, peerOpportunities,
            exportPolicy, authScheme, keyId, publicKeyPem, secretEnvRef));
        count++;
      }
      List<Map<String, Object>> caps = (List<Map<String, Object>>) root.getOrDefault("capabilities", List.of());
      for (Map<String, Object> cap : caps) {
        String name = Objects.toString(cap.get("contractName"), "");
        String version = Objects.toString(cap.get("version"), "1.0");
        List<String> fields = ((List<?>) cap.getOrDefault("availableFields", List.of())).stream().map(String::valueOf).toList();
        int maxPage = cap.get("maxPageSize") instanceof Number n ? n.intValue() : 25;
        boolean verified = Boolean.TRUE.equals(cap.get("locallyVerified"));
        String classification = Objects.toString(cap.get("classification"), "internal");
        boolean disclosable = !Boolean.FALSE.equals(cap.get("disclosable"));
        reg.publish(new CapabilityRegistry.Capability(name, version, fields, maxPage, verified, classification, disclosable));
        count++;
      }
      List<Map<String, Object>> opps = (List<Map<String, Object>>) root.getOrDefault("opportunities", List.of());
      for (Map<String, Object> opp : opps) {
        reg.publishOpportunity(parseOpportunity(opp));
        count++;
      }
      return count;
    } catch (Exception ex) {
      throw new IllegalStateException("Failed to load correspondence peers config: " + peersConfigPath, ex);
    }
  }

  private static CapabilityRegistry.RoleOpportunity parseOpportunity(Map<String, Object> opp) {
    String opportunityId = Objects.toString(opp.get("opportunityId"), "");
    String role = Objects.toString(opp.get("role"), "");
    String scope = Objects.toString(opp.get("scope"), "");
    String channel = Objects.toString(opp.get("channel"), "workrequest");
    String requiredDoctrineDigest = Objects.toString(opp.get("requiredDoctrineDigest"), "");
    int maxTtlSeconds = opp.get("maxTtlSeconds") instanceof Number n ? n.intValue() : 3600;
    int maxBudgetUnits = opp.get("maxBudgetUnits") instanceof Number n ? n.intValue() : 100;
    String classification = Objects.toString(opp.get("classification"), "internal");
    boolean verified = Boolean.TRUE.equals(opp.get("locallyVerified"));
    Instant verifiedAt = opp.get("verifiedAt") != null ? Instant.parse(String.valueOf(opp.get("verifiedAt"))) : Instant.now();
    boolean disclosable = !Boolean.FALSE.equals(opp.get("disclosable"));
    Set<String> authorizedPeers = opp.get("authorizedPeers") instanceof List<?> list
        ? new LinkedHashSet<>(list.stream().map(String::valueOf).toList())
        : null;
    return new CapabilityRegistry.RoleOpportunity(
        opportunityId, role, scope, channel, requiredDoctrineDigest,
        maxTtlSeconds, maxBudgetUnits, classification, verified, verifiedAt, disclosable, authorizedPeers);
  }
}
