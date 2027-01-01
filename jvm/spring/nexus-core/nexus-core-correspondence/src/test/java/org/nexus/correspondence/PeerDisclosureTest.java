package org.nexus.correspondence;

import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.nexus.correspondence.api.CorrespondenceConfiguration;
import org.nexus.correspondence.core.CanonicalJson;
import org.nexus.correspondence.core.CapabilityRegistry;
import org.nexus.correspondence.core.CorrespondenceService;

import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

class PeerDisclosureTest {
    @TempDir Path directory;
    private final Instant now = Instant.now();

    private ObjectNode policy() throws Exception {
        return (ObjectNode) CanonicalJson.MAPPER.readTree("""
                {"peers":[{"peerInstanceId":"peer","audience":"lab","revoked":false,
                  "allowedOperations":["read_spec","read_decision"],"artifactNamespaces":["gestalt","correspondence"],
                  "approvedFields":{"specification.read":["key"],"decision.read":["ruling"]},
                  "classificationCeiling":"restricted","supportedRevisions":["1.0"],
                  "validFrom":"%s","validUntil":"%s","evidenceFreshnessMaxAgeMs":86400000}],
                 "capabilities":[{"contractName":"specification.read","operation":"read_spec","version":"1.0",
                  "availableFields":["key","privateNote"],"classification":"internal","artifactNamespace":"gestalt",
                  "locallyVerified":true,"disclosable":true,"verifiedAt":"%s"},
                 {"contractName":"decision.read","operation":"read_decision","version":"1.0",
                  "availableFields":["ruling"],"classification":"restricted","artifactNamespace":"correspondence",
                  "locallyVerified":true,"disclosable":true,"verifiedAt":"%s"}]}
                """.formatted(now.minusSeconds(120),now.plusSeconds(120),now,now));
    }

    private CapabilityRegistry load(ObjectNode config) throws Exception {
        var path = directory.resolve("peers.json");
        Files.writeString(path, config.toString());
        return new CorrespondenceConfiguration().capabilityRegistry(path.toString());
    }

    private List<String> contracts(ObjectNode config) throws Exception {
        return load(config).discover("peer","lab","1.0").stream().map(CapabilityRegistry.Capability::name).toList();
    }

    @Test void allowlistsAreIndependentOfApprovedFields() throws Exception {
        var config = policy();
        assertEquals(List.of("specification.read","decision.read"),contracts(config));
        assertEquals(List.of("key"),load(config).discover("peer","lab","1.0").getFirst().fields());
        var cap = (ObjectNode) config.at("/capabilities/0");
        cap.put("artifactNamespace","private");
        assertEquals(List.of("decision.read"),contracts(config));
        cap.put("artifactNamespace","gestalt").put("operation","modify_spec");
        assertEquals(List.of("decision.read"),contracts(config));
        cap.put("operation","read_spec").put("classification","confidential");
        assertEquals(List.of("decision.read"),contracts(config));
        cap.put("classification","unknown");
        assertThrows(IllegalStateException.class, () -> load(config));
    }

    @Test void missingPolicyOrStaleEvidenceCannotWidenAccess() throws Exception {
        for (String key : List.of("allowedOperations","artifactNamespaces","approvedFields")) {
            var config = policy();
            ((ObjectNode) config.at("/peers/0")).remove(key);
            assertTrue(contracts(config).isEmpty(),key);
        }
        var config = policy();
        var cap = (ObjectNode) config.at("/capabilities/0");
        cap.put("verifiedAt",now.minusSeconds(90000).toString());
        assertEquals(List.of("decision.read"),contracts(config));
        cap.remove("verifiedAt");
        assertEquals(List.of("decision.read"),contracts(config));
        ((ObjectNode) config.at("/peers/0")).put("classificationCeiling","internal");
        assertTrue(contracts(config).isEmpty());
    }

    @Test void bindingTimeAudienceRevisionAndRevocationAreEnforced() throws Exception {
        var config = policy();
        var peer = (ObjectNode) config.at("/peers/0");
        var registry = load(config);
        assertThrows(CorrespondenceService.Rejected.class, () -> registry.discover("peer","other","1.0"));
        assertThrows(CorrespondenceService.Rejected.class, () -> registry.discover("peer","lab","2.0"));
        peer.put("revoked",true);
        assertThrows(CorrespondenceService.Rejected.class, () -> contracts(config));
        peer.put("revoked",false).put("validUntil",now.toString());
        assertThrows(CorrespondenceService.Rejected.class, () -> contracts(config));
        peer.put("validUntil",now.plusSeconds(120).toString()).put("validFrom",now.plusSeconds(60).toString());
        assertThrows(CorrespondenceService.Rejected.class, () -> contracts(config));
    }
}
