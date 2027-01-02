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
        Files.writeString(cfg, """
            {
              "peers": [{
                "peerInstanceId": "nexus-iridium",
                "audience": "nexus-titanium",
                "approvedFields": { "specification.read": ["key", "title"] },
                "classificationCeiling": "internal",
                "supportedRevisions": ["1.0"],
                "validFrom": "2026-01-01T00:00:00Z",
                "validUntil": "2028-01-01T00:00:00Z",
                "revoked": false,
                "policyVersion": "pol-1",
                "evidenceFreshnessMaxAgeMs": 86400000
              }],
              "capabilities": [{
                "contractName": "specification.read",
                "version": "1.0",
                "availableFields": ["key", "title", "internalNotes"],
                "maxPageSize": 25,
                "locallyVerified": true,
                "classification": "internal",
                "disclosable": true
              }],
              "opportunities": [{
                "opportunityId": "opp-unauth",
                "role": "planner",
                "scope": "gestalt",
                "channel": "workrequest",
                "requiredDoctrineDigest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "maxTtlSeconds": 3600,
                "maxBudgetUnits": 200,
                "classification": "internal",
                "locallyVerified": true,
                "disclosable": true
              }]
            }
            """);
        CapabilityRegistry reg = new CorrespondenceConfiguration().capabilityRegistry(cfg.toString());
        MockMvc configuredMvc = MockMvcBuilders.standaloneSetup(new CorrespondenceController(new CorrespondenceService(), reg)).build();
        configuredMvc.perform(get("/api/correspondence/discovery")
                        .header("x-correspondence-origin", "nexus-iridium")
                        .param("audience", "nexus-titanium")
                        .param("revisions", "1.0"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.contracts[0].contractName").value("specification.read"))
                .andExpect(jsonPath("$.contracts[0].approvedFields.length()").value(2))
                .andExpect(jsonPath("$.opportunities.length()").value(0));
        configuredMvc.perform(get("/api/correspondence/discovery")
                        .header("x-correspondence-origin", "unknown")
                        .param("audience", "nexus-titanium")
                        .param("revisions", "1.0"))
                .andExpect(status().isForbidden());
    }

    @Test void filtersOpportunitiesWithholdsOnRevocationAndEvaluatesVisitingAdmissions(@TempDir Path tmpDir) throws Exception {
        String digest = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
        Path cfg = tmpDir.resolve("mobility-peers.json");
        Files.writeString(cfg, """
            {
              "peers": [{
                "peerInstanceId": "nexus-iridium",
                "audience": "nexus-titanium",
                "approvedFields": { "specification.read": ["key"] },
                "classificationCeiling": "internal",
                "supportedRevisions": ["1.0"],
                "validFrom": "2026-01-01T00:00:00Z",
                "validUntil": "2028-01-01T00:00:00Z",
                "revoked": false,
                "policyVersion": "pol-mob-1",
                "evidenceFreshnessMaxAgeMs": 86400000,
                "allowedRoles": ["planner", "dba"],
                "allowedScopes": ["gestalt", "migrations"]
              }],
              "opportunities": [
                {
                  "opportunityId": "opp-planner-gestalt",
                  "role": "planner",
                  "scope": "gestalt",
                  "channel": "workrequest",
                  "requiredDoctrineDigest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                  "maxTtlSeconds": 3600,
                  "maxBudgetUnits": 300,
                  "classification": "internal",
                  "locallyVerified": true,
                  "disclosable": true,
                  "authorizedPeers": ["nexus-iridium"]
                },
                {
                  "opportunityId": "opp-restricted-dba",
                  "role": "dba",
                  "scope": "migrations",
                  "channel": "interactive",
                  "requiredDoctrineDigest": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                  "maxTtlSeconds": 3600,
                  "maxBudgetUnits": 300,
                  "classification": "restricted",
                  "locallyVerified": true,
                  "disclosable": true,
                  "authorizedPeers": ["nexus-iridium"]
                },
                {
                  "opportunityId": "opp-default-forbidden",
                  "role": "planner",
                  "scope": "default",
                  "channel": "workrequest",
                  "requiredDoctrineDigest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                  "maxTtlSeconds": 3600,
                  "maxBudgetUnits": 300,
                  "classification": "public",
                  "locallyVerified": true,
                  "disclosable": true,
                  "authorizedPeers": ["nexus-iridium"]
                }
              ]
            }
            """);

        CapabilityRegistry reg = new CorrespondenceConfiguration().capabilityRegistry(cfg.toString());
        MockMvc configuredMvc = MockMvcBuilders.standaloneSetup(new CorrespondenceController(new CorrespondenceService(), reg)).build();

        // Only internal non-default opportunity is advertised
        configuredMvc.perform(get("/api/correspondence/discovery")
                        .header("x-correspondence-origin", "nexus-iridium")
                        .param("audience", "nexus-titanium")
                        .param("revisions", "1.0"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.opportunities.length()").value(1))
                .andExpect(jsonPath("$.opportunities[0].opportunityId").value("opp-planner-gestalt"))
                .andExpect(jsonPath("$.opportunities[0].requiredDoctrineDigest").value(digest));

        // Valid visiting admission -> 200 non-commissioning verdict
        String validBody = """
            {
              "originInstanceId": "nexus-iridium",
              "homeLeaseRef": "lease-iridium-1",
              "role": "planner",
              "requestedScope": "gestalt",
              "channel": "workrequest",
              "ttlSeconds": 1800,
              "budgetUnits": 150,
              "presentedDoctrineDigest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            }
            """;
        configuredMvc.perform(post("/api/correspondence/admissions/evaluate")
                        .header("x-correspondence-origin", "nexus-iridium")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(validBody))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.verdict").value("admitted"))
                .andExpect(jsonPath("$.reason").value("ADMITTED"))
                .andExpect(jsonPath("$.ambientAccessGranted").value(false))
                .andExpect(jsonPath("$.automaticWorkCommissioned").value(0))
                .andExpect(jsonPath("$.opportunityId").value("opp-planner-gestalt"));

        // scope='default' denied -> 409 DEFAULT_SCOPE_FORBIDDEN
        configuredMvc.perform(post("/api/correspondence/admissions/evaluate")
                        .header("x-correspondence-origin", "nexus-iridium")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(validBody.replace("\"gestalt\"", "\"default\"")))
                .andExpect(status().isConflict())
                .andExpect(jsonPath("$.verdict").value("denied"))
                .andExpect(jsonPath("$.reason").value("DEFAULT_SCOPE_FORBIDDEN"))
                .andExpect(jsonPath("$.ambientAccessGranted").value(false))
                .andExpect(jsonPath("$.automaticWorkCommissioned").value(0));

        // Doctrine digest mismatch denied -> 409 DOCTRINE_DIGEST_MISMATCH
        configuredMvc.perform(post("/api/correspondence/admissions/evaluate")
                        .header("x-correspondence-origin", "nexus-iridium")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(validBody.replace(digest, "f".repeat(64))))
                .andExpect(status().isConflict())
                .andExpect(jsonPath("$.verdict").value("denied"))
                .andExpect(jsonPath("$.reason").value("DOCTRINE_DIGEST_MISMATCH"))
                .andExpect(jsonPath("$.opportunityId").value("opp-planner-gestalt"));

        // Origin mismatch -> 403
        configuredMvc.perform(post("/api/correspondence/admissions/evaluate")
                        .header("x-correspondence-origin", "nexus-iridium")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(validBody.replace("\"nexus-iridium\"", "\"nexus-spoof\"")))
                .andExpect(status().isForbidden())
                .andExpect(jsonPath("$.code").value("DISCLOSURE_REFUSED"));

        // Revocation withholds discovery & admission -> 403
        reg.revoke("nexus-iridium");
        configuredMvc.perform(get("/api/correspondence/discovery")
                        .header("x-correspondence-origin", "nexus-iridium")
                        .param("audience", "nexus-titanium")
                        .param("revisions", "1.0"))
                .andExpect(status().isForbidden());
        configuredMvc.perform(post("/api/correspondence/admissions/evaluate")
                        .header("x-correspondence-origin", "nexus-iridium")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(validBody))
                .andExpect(status().isForbidden());
    }
}
