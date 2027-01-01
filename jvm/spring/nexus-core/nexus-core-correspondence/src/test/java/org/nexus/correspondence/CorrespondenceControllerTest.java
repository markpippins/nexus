package org.nexus.correspondence;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.nexus.correspondence.adapter.CorrespondenceController;
import org.nexus.correspondence.api.CorrespondenceConfiguration;
import org.nexus.correspondence.core.CapabilityRegistry;
import org.nexus.correspondence.core.CorrespondenceService;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.nio.file.Files;
import java.nio.file.Path;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

class CorrespondenceControllerTest {
    private final MockMvc mvc = MockMvcBuilders.standaloneSetup(new CorrespondenceController(new CorrespondenceService())).build();

    @Test void exposesDiscoveryAndInquiryCompilation() throws Exception {
        mvc.perform(get("/api/correspondence/discovery").header("x-correspondence-origin", "unknown").param("audience", "operator"))
                .andExpect(status().isForbidden()).andExpect(jsonPath("$.code").value("DISCLOSURE_REFUSED"));
        mvc.perform(post("/api/correspondence/inquiries/compile").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"input\":\"/nexus specification --peer titanium --key GS-05\"}"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.contract").value("specification.read"))
                .andExpect(jsonPath("$.maxBytes").value(262144));
    }

    @Test void mapsCollisionToBoundedConflictError() throws Exception {
        String first = "{\"envelopeVersion\":\"v1\",\"originId\":\"iridium\",\"messageId\":\"m1\",\"targetInstance\":\"titanium\",\"sentAt\":\"2026-12-31T00:00:00Z\",\"kind\":\"observation_report\",\"body\":{\"x\":1}}";
        String changed = first.replace("\"x\":1", "\"x\":2");
        mvc.perform(post("/api/correspondence/reports").header("x-correspondence-origin", "iridium").contentType(MediaType.APPLICATION_JSON).content(first)).andExpect(status().isOk());
        mvc.perform(post("/api/correspondence/reports").header("x-correspondence-origin", "iridium").contentType(MediaType.APPLICATION_JSON).content(changed))
                .andExpect(status().isConflict()).andExpect(jsonPath("$.code").value("COLLISION_QUARANTINED"));
    }

    @Test void loadsPeersConfigForDiscoveryAndFailsClosedWhenMissing(@TempDir Path tmpDir) throws Exception {
        CapabilityRegistry empty = new CapabilityRegistry();
        assertEquals(0, CorrespondenceConfiguration.loadPeersConfig(null, empty));
        assertEquals(0, CorrespondenceConfiguration.loadPeersConfig(tmpDir.resolve("missing.json").toString(), empty));

        Path cfg = tmpDir.resolve("peers.json");
        var now = java.time.Instant.now();
        Files.writeString(cfg, """
            {
              "peers": [{
                "peerInstanceId": "nexus-iridium",
                "audience": "nexus-titanium",
                "allowedOperations": ["read_spec"],
                "artifactNamespaces": ["gestalt"],
                "approvedFields": { "specification.read": ["key", "title"] },
                "classificationCeiling": "internal",
                "supportedRevisions": ["1.0"],
                "validFrom": "%s",
                "validUntil": "%s",
                "revoked": false,
                "evidenceFreshnessMaxAgeMs": 86400000
              }],
              "capabilities": [{
                "contractName": "specification.read",
                "version": "1.0",
                "operation": "read_spec",
                "artifactNamespace": "gestalt",
                "verifiedAt": "%s",
                "availableFields": ["key", "title", "internalNotes"],
                "maxPageSize": 25,
                "locallyVerified": true,
                "classification": "internal",
                "disclosable": true
              }]
            }
            """.formatted(now.minusSeconds(3600), now.plusSeconds(3600), now));
        CapabilityRegistry reg = new CorrespondenceConfiguration().capabilityRegistry(cfg.toString());
        MockMvc configuredMvc = MockMvcBuilders.standaloneSetup(new CorrespondenceController(new CorrespondenceService(), reg)).build();
        configuredMvc.perform(get("/api/correspondence/discovery")
                        .header("x-correspondence-origin", "nexus-iridium")
                        .param("audience", "nexus-titanium")
                        .param("revisions", "1.0"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$[0].name").value("specification.read"))
                .andExpect(jsonPath("$[0].fields.length()").value(2));
        configuredMvc.perform(get("/api/correspondence/discovery")
                        .header("x-correspondence-origin", "unknown")
                        .param("audience", "nexus-titanium")
                        .param("revisions", "1.0"))
                .andExpect(status().isForbidden());
    }
}
