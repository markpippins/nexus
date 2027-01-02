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
                .andExpect(jsonPath("$.schemaVersion").value("1.0"))
                .andExpect(jsonPath("$.expectedRespondent").value("titanium"))
                .andExpect(jsonPath("$.intendedAudience").value("titanium"))
                .andExpect(jsonPath("$.projection[0]").value("key"))
                .andExpect(jsonPath("$.projection[1]").value("revision"))
                .andExpect(jsonPath("$.projection[2]").value("sha256"))
                .andExpect(jsonPath("$.projection[3]").value("title"))
                .andExpect(jsonPath("$.policyVersion").value("policy-v1"))
                .andExpect(jsonPath("$.maxBytes").value(65536))
                .andExpect(jsonPath("$.maxPages").value(5))
                .andExpect(jsonPath("$.maxHops").value(1))
                .andExpect(jsonPath("$.inquiryId").value("inq-0975efa4a6446230"))
                .andExpect(jsonPath("$.requestDigest").value("0975efa4a64462305af8c0b8590793035cbe21250d25d2df815d60333bcb7b7e"));
    }

    @Test void compilesDecisionAndHonorsHttpCompileOptions() throws Exception {
        mvc.perform(post("/api/correspondence/inquiries/compile").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"input\":\"/nexus decision --peer titanium --key GS-05\",\"nowIso\":\"2027-01-01T18:00:00Z\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.contract").value("decision.read"))
                .andExpect(jsonPath("$.projection[0]").value("id"))
                .andExpect(jsonPath("$.projection[1]").value("title"))
                .andExpect(jsonPath("$.expiresAt").value("2027-01-01T18:05:00.000Z"))
                .andExpect(jsonPath("$.requestDigest").value("d98d05081bfed8df31ca01062ab0b2032902b18b0ae0297453e258905811fd81"));

        mvc.perform(post("/api/correspondence/inquiries/compile").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"input\":\"/nexus spec -p titanium --key GS-05 --revision 1.0 --as-of 2026-12-31T00:00:00Z --max-pages 7 --max-hops 2\",\"audience\":\"audit\",\"policyVersion\":\"policy-v2\",\"nowIso\":\"2027-01-01T18:00:00Z\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.intendedAudience").value("audit"))
                .andExpect(jsonPath("$.policyVersion").value("policy-v2"))
                .andExpect(jsonPath("$.timeFrame.asOf").value("2026-12-31T00:00:00Z"))
                .andExpect(jsonPath("$.maxPages").value(7))
                .andExpect(jsonPath("$.maxHops").value(2))
                .andExpect(jsonPath("$.requestDigest").value("1ca5b8604eb6e764963dce53eb069356ee2a02e5fe3d7a665882e3b5c38bce01"));
    }

    @Test void boundedCompileRejectionsAndBodyPeerIsNotUsed() throws Exception {
        mvc.perform(post("/api/correspondence/inquiries/compile").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"input\":\"/nexus specification --key GS-05\",\"peer\":\"titanium\"}"))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.code").value("MISSING_PEER"));
        mvc.perform(post("/api/correspondence/inquiries/compile").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"input\":\"/nexus specification --peer titanium --peer iridium --key GS-05\"}"))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.code").value("DUPLICATE_ARGUMENT"));
        mvc.perform(post("/api/correspondence/inquiries/compile").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"input\":\"/nexus command_execute --peer titanium --key GS-05\"}"))
                .andExpect(status().isForbidden())
                .andExpect(jsonPath("$.code").value("MUTATION_OR_EXEC_FORBIDDEN"));
        mvc.perform(post("/api/correspondence/inquiries/compile").contentType(MediaType.APPLICATION_JSON)
                        .content("{\"input\":\"/nexus specification --peer titanium --key GS-05\",\"nowIso\":\"not-a-timestamp\"}"))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.code").value("INVALID_TIMESTAMP"));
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
                "policyVersion": "pol-1",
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
            """.formatted(now.minusSeconds(3600), now.plusSeconds(3600), now));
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
