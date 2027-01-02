package org.nexus.correspondence.api;

import com.fasterxml.jackson.core.type.TypeReference;
import org.nexus.correspondence.core.CanonicalJson;
import org.nexus.correspondence.core.CapabilityRegistry;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.core.PostgresCorrespondenceService;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Value;
import javax.sql.DataSource;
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
      @Value("${nexus.correspondence.store-path:${user.home}/.nexus/correspondence/state.json}") String storePath,
      @Value("${nexus.correspondence.store:file}") String mode,
      @Value("${nexus.correspondence.import-path:}") String importPath,
      @Value("${nexus.correspondence.initialize-empty:false}") boolean initializeEmpty,
      ObjectProvider<DataSource> dataSource) {
    if ("postgres".equals(mode)) {
      return new PostgresCorrespondenceService(dataSource.getObject(), Path.of(storePath),
          importPath.isBlank() ? null : Path.of(importPath), initializeEmpty);
    }
    if (!"file".equals(mode) || !importPath.isBlank() || initializeEmpty) {
      throw new IllegalArgumentException("invalid correspondence store configuration");
    }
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

  private static List<String> strings(Object value) {
    if (value == null) return List.of();
    if (!(value instanceof List<?> entries)) throw new IllegalArgumentException("expected a policy list");
    var result = new ArrayList<String>();
    for (Object item : entries) {
      if (!(item instanceof String text) || text.isBlank()) throw new IllegalArgumentException("invalid policy entry");
      result.add(text);
    }
    return List.copyOf(result);
  }

  private static String required(Map<String, Object> item, String key) {
    if (item.get(key) instanceof String text && !text.isBlank()) return text;
    throw new IllegalArgumentException("missing or invalid correspondence property " + key);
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
        String id = required(peer, "peerInstanceId");
        String audience = required(peer, "audience");
        Map<String, List<String>> approved = new LinkedHashMap<>();
        if (peer.get("approvedFields") instanceof Map<?, ?> fields) {
          fields.forEach((contract, names) -> approved.put((String) contract, strings(names)));
        }
        Instant validFrom = Instant.parse(required(peer, "validFrom"));
        Instant validUntil = Instant.parse(required(peer, "validUntil"));
        long freshnessMs = peer.get("evidenceFreshnessMaxAgeMs") instanceof Number n ? n.longValue() : -1;
        int ceiling = CapabilityRegistry.classification(required(peer, "classificationCeiling"));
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
            id, audience, Set.copyOf(approved.keySet()),
            Set.copyOf(strings(peer.get("supportedRevisions"))), !Boolean.FALSE.equals(peer.get("revoked")),
            validFrom, validUntil, Instant.now(), freshnessMs, ceiling, Map.copyOf(approved),
            Set.copyOf(strings(peer.get("allowedOperations"))), Set.copyOf(strings(peer.get("artifactNamespaces"))),
            policyVersion, allowedRoles, allowedScopes, peerOpportunities,
            exportPolicy, authScheme, keyId, publicKeyPem, secretEnvRef));
        count++;
      }
      List<Map<String, Object>> caps = (List<Map<String, Object>>) root.getOrDefault("capabilities", List.of());
      for (Map<String, Object> cap : caps) {
        String name = required(cap, "contractName");
        String version = required(cap, "version");
        List<String> fields = strings(cap.get("availableFields"));
        int maxPage = cap.get("maxPageSize") instanceof Number n ? n.intValue() : 25;
        String classification = required(cap, "classification");
        CapabilityRegistry.classification(classification);
        reg.publish(new CapabilityRegistry.Capability(name, version, fields, maxPage,
                Boolean.TRUE.equals(cap.get("locallyVerified")), classification,
                Boolean.TRUE.equals(cap.get("disclosable"))),
            required(cap,"operation"), required(cap,"artifactNamespace"),
            cap.get("verifiedAt") == null ? null : Instant.parse(required(cap,"verifiedAt")));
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
