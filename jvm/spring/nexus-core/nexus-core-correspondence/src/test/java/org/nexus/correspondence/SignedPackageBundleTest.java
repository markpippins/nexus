package org.nexus.correspondence;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.nexus.correspondence.adapter.CorrespondenceController;
import org.nexus.correspondence.adapter.FileCorrespondenceAdapter;
import org.nexus.correspondence.core.CanonicalJson;
import org.nexus.correspondence.core.CapabilityRegistry;
import org.nexus.correspondence.core.CorrespondenceService;
import org.nexus.correspondence.core.PeerSignatureVerifier;
import org.nexus.correspondence.model.CorrespondenceModels.PackageReceipt;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.SecureRandom;
import java.time.Instant;
import java.util.*;

import static org.junit.jupiter.api.Assertions.*;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class SignedPackageBundleTest {
    private static final String GS05_DECISION_ID = "62478d1e-2d49-4a70-98d1-88409d477216";
    private static final String AS_OF_CUTOFF = "2026-12-31T12:00:00.000Z";
    private static final String SIGNED_AT = "2026-12-31T12:05:00.000Z";

    private static ObjectNode buildGs05PackageNode(String sourceInstance, String packageId, String asOfCutoff) {
        Map<String, Object> decisionPayload = new LinkedHashMap<>();
        decisionPayload.put("adrNumber", "ADR-062");
        decisionPayload.put("authorId", "architect");
        decisionPayload.put("createdAt", "2026-12-10T00:00:00.000Z");
        decisionPayload.put("stableId", GS05_DECISION_ID);
        decisionPayload.put("status", "ACCEPTED");
        decisionPayload.put("summary", Map.of("ruling", "dependent_parent_to_prerequisite_child", "temporalConvention", "half_open_utc"));
        decisionPayload.put("title", "GS-05 blocked_by edge orientation and half-open UTC cutoffs");
        String decisionSha = CanonicalJson.sha256(decisionPayload);

        Map<String, Object> specPayload = new LinkedHashMap<>();
        specPayload.put("content", Map.of("blockedByDirection", "dependent_parent_to_prerequisite_child", "ruleId", "GS-05", "temporalConvention", "half_open_utc"));
        specPayload.put("governingDecisionIds", List.of(GS05_DECISION_ID));
        specPayload.put("key", "GS-05");
        specPayload.put("revision", 1);
        specPayload.put("title", "Gestalt Execution-Gate Prerequisite Semantics");
        String specSha = CanonicalJson.sha256(specPayload);

        Map<String, Object> decManifest = new LinkedHashMap<>();
        decManifest.put("canonicalizationVersion", "c14n-v1");
        decManifest.put("kind", "governing_decision");
        decManifest.put("payload", decisionPayload);
        decManifest.put("required", true);
        decManifest.put("revision", 1);
        decManifest.put("sha256", decisionSha);
        decManifest.put("sourceInstance", sourceInstance);
        decManifest.put("stableId", GS05_DECISION_ID);

        Map<String, Object> specManifest = new LinkedHashMap<>();
        specManifest.put("canonicalizationVersion", "c14n-v1");
        specManifest.put("dependsOn", List.of(GS05_DECISION_ID));
        specManifest.put("kind", "specification");
        specManifest.put("payload", specPayload);
        specManifest.put("required", true);
        specManifest.put("revision", 1);
        specManifest.put("sha256", specSha);
        specManifest.put("sourceInstance", sourceInstance);
        specManifest.put("stableId", "GS-05");

        // Compute sourceDigest matching CorrespondenceService.packageDigest & TS computeSpecPackageDigest
        List<Map<String, Object>> digestItems = new ArrayList<>();
        for (Map<String, Object> it : List.of(decManifest, specManifest)) {
            Map<String, Object> d = new LinkedHashMap<>();
            d.put("canonicalizationVersion", it.get("canonicalizationVersion"));
            d.put("dependsOn", it.get("dependsOn"));
            d.put("kind", it.get("kind"));
            d.put("required", it.get("required"));
            d.put("revision", it.get("revision"));
            d.put("sha256", it.get("sha256"));
            d.put("sourceInstance", it.get("sourceInstance"));
            d.put("stableId", it.get("stableId"));
            d.put("withheld", null);
            digestItems.add(d);
        }
        digestItems.sort(Comparator.comparing(m -> String.valueOf(m.get("stableId"))));
        String sourceDigest = CanonicalJson.sha256(Map.of("asOfCutoff", asOfCutoff, "items", digestItems));

        Map<String, Object> pkg = new LinkedHashMap<>();
        pkg.put("asOfCutoff", asOfCutoff);
        pkg.put("canonicalizationVersion", "c14n-v1");
        pkg.put("items", List.of(decManifest, specManifest));
        pkg.put("packageId", packageId);
        pkg.put("sourceDigest", sourceDigest);
        pkg.put("sourceInstance", sourceInstance);
        return (ObjectNode) CanonicalJson.tree(pkg);
    }

    private static String buildSignedBundleJson(
            ObjectNode pkgNode,
            String algorithm,
            String keyId,
            String originId,
            String signedAt,
            KeyPair ed25519Pair,
            String hmacKey
    ) {
        String signingText = PeerSignatureVerifier.canonicalBundleSigningText("1.0", pkgNode, algorithm, keyId, originId, signedAt);
        String sigB64 = "ed25519".equals(algorithm)
                ? PeerSignatureVerifier.signEd25519(signingText, ed25519Pair.getPrivate())
                : PeerSignatureVerifier.signHmacSha256(signingText, hmacKey);

        ObjectNode sigNode = CanonicalJson.MAPPER.createObjectNode();
        sigNode.put("algorithm", algorithm);
        sigNode.put("keyId", keyId);
        sigNode.put("originId", originId);
        sigNode.put("signatureB64", sigB64);
        sigNode.put("signedAt", signedAt);

        String bundleSha256 = PeerSignatureVerifier.computeBundleSha256("1.0", pkgNode, sigNode);

        ObjectNode bundleNode = CanonicalJson.MAPPER.createObjectNode();
        bundleNode.put("bundleSha256", bundleSha256);
        bundleNode.put("bundleVersion", "1.0");
        bundleNode.set("package", pkgNode);
        bundleNode.set("signature", sigNode);
        return CanonicalJson.text(bundleNode);
    }

    private static CapabilityRegistry.Binding peerBinding(
            String peerId, String exportPolicy, String authScheme, String keyId, String publicKeyPem, String secretEnvRef) {
        return new CapabilityRegistry.Binding(
                peerId, "https://peer.example.test/correspondence",
                Set.of("specification.read"), Set.of("1.0"), false,
                Instant.parse("2026-01-01T00:00:00Z"), Instant.parse("2028-01-01T00:00:00Z"),
                Instant.now(), Long.MAX_VALUE, 2,
                Map.of("specification.read", List.of("key", "title")), "pol-nc06-v1",
                null, null, List.of(), exportPolicy, authScheme, keyId, publicKeyPem, secretEnvRef);
    }

    @Test
    void ingestsEd25519SignedGs05BundleAndSeparatesReceiptFromExplicitAdoption(@TempDir Path tmpDir) throws Exception {
        KeyPair kp = KeyPairGenerator.getInstance("Ed25519").generateKeyPair();
        String pubPem = PeerSignatureVerifier.toPublicKeyPem(kp.getPublic());

        CapabilityRegistry registry = new CapabilityRegistry();
        registry.bind(peerBinding("iridium", "allow_offline_package", "ed25519", "iridium-ed25519-k1", pubPem, null));

        ObjectNode pkgNode = buildGs05PackageNode("iridium", "pkg-gs05-ed25519", AS_OF_CUTOFF);
        String bundleJson = buildSignedBundleJson(pkgNode, "ed25519", "iridium-ed25519-k1", "iridium", SIGNED_AT, kp, null);
        Path bundleFile = tmpDir.resolve("gs05-ed25519.nexus-pkg.json");
        Files.writeString(bundleFile, bundleJson);

        CorrespondenceService service = new CorrespondenceService("titanium", 256 * 1024);
        FileCorrespondenceAdapter adapter = new FileCorrespondenceAdapter(service, registry);
        PeerSignatureVerifier verifier = new PeerSignatureVerifier();

        PackageReceipt receipt = adapter.submitSignedPackageBundle(bundleFile, verifier, registry, Instant.parse(SIGNED_AT));
        assertEquals("pkg-gs05-ed25519", receipt.packageId());
        assertEquals("iridium", receipt.sourceInstance());
        assertEquals("understood", receipt.state());
        assertTrue(receipt.rulingAccounted());
        assertEquals("pending", receipt.localAdoptionStatus());
        assertEquals(0, receipt.automaticAdoptions());
        assertEquals(0, receipt.executionEffects());

        // Explicit local adoption is separate from receipt
        PackageReceipt adopted = service.adopt("iridium", "pkg-gs05-ed25519", true);
        assertEquals("accepted", adopted.localAdoptionStatus());
        assertEquals(0, adopted.automaticAdoptions());
        assertEquals(0, adopted.executionEffects());

        // Conflicting version re-delivery for same packageId is quarantined
        ObjectNode conflictingPkg = buildGs05PackageNode("iridium", "pkg-gs05-ed25519", "2026-12-31T13:00:00.000Z");
        Path conflictFile = tmpDir.resolve("gs05-conflict.nexus-pkg.json");
        Files.writeString(conflictFile, buildSignedBundleJson(conflictingPkg, "ed25519", "iridium-ed25519-k1", "iridium", SIGNED_AT, kp, null));
        CorrespondenceService.Rejected conflictEx = assertThrows(
                CorrespondenceService.Rejected.class,
                () -> adapter.submitSignedPackageBundle(conflictFile, verifier, registry, Instant.parse(SIGNED_AT)));
        assertEquals("PACKAGE_CONFLICT_QUARANTINED", conflictEx.getMessage());
    }

    @Test
    void ingestsHmacSha256BundleAndRejectsTamperedWrongProvenanceAndDeniedPolicy(@TempDir Path tmpDir) throws Exception {
        byte[] rnd = new byte[32];
        new SecureRandom().nextBytes(rnd);
        String ephemeralKey = HexFormat.of().formatHex(rnd);
        Map<String, String> env = Map.of("NEXUS_TEST_HMAC_REF", ephemeralKey);
        PeerSignatureVerifier verifier = new PeerSignatureVerifier(env::get);

        CapabilityRegistry registry = new CapabilityRegistry();
        registry.bind(peerBinding("iridium", "allow_offline_package", "hmac-sha256", "iridium-hmac-k1", null, "NEXUS_TEST_HMAC_REF"));
        registry.bind(peerBinding("online-only-peer", "online_only", "hmac-sha256", "k2", null, "NEXUS_TEST_HMAC_REF"));

        ObjectNode pkgNode = buildGs05PackageNode("iridium", "pkg-gs05-hmac", AS_OF_CUTOFF);
        String validJson = buildSignedBundleJson(pkgNode, "hmac-sha256", "iridium-hmac-k1", "iridium", SIGNED_AT, null, ephemeralKey);
        Path validFile = tmpDir.resolve("gs05-hmac.nexus-pkg.json");
        Files.writeString(validFile, validJson);

        CorrespondenceService service = new CorrespondenceService("titanium", 256 * 1024);
        FileCorrespondenceAdapter adapter = new FileCorrespondenceAdapter(service, registry);
        PackageReceipt receipt = adapter.submitSignedPackageBundle(validFile, verifier, registry, Instant.parse(SIGNED_AT));
        assertEquals("understood", receipt.state());
        assertEquals("pending", receipt.localAdoptionStatus());
        assertEquals(0, receipt.automaticAdoptions());
        assertEquals(0, receipt.executionEffects());

        // Tampered payload rejected with BUNDLE_SHA256_MISMATCH
        Path tamperedFile = tmpDir.resolve("gs05-tampered.nexus-pkg.json");
        Files.writeString(tamperedFile, validJson.replace("ADR-062", "ADR-999"));
        CorrespondenceService.Rejected tamperedEx = assertThrows(
                CorrespondenceService.Rejected.class,
                () -> adapter.submitSignedPackageBundle(tamperedFile, verifier, registry, Instant.parse(SIGNED_AT)));
        assertEquals("BUNDLE_SHA256_MISMATCH", tamperedEx.getMessage());

        // Wrong provenance (signature.originId != package.sourceInstance) rejected
        Path wrongProvFile = tmpDir.resolve("gs05-wrong-prov.nexus-pkg.json");
        Files.writeString(wrongProvFile, buildSignedBundleJson(pkgNode, "hmac-sha256", "iridium-hmac-k1", "rogue-origin", SIGNED_AT, null, ephemeralKey));
        CorrespondenceService.Rejected provEx = assertThrows(
                CorrespondenceService.Rejected.class,
                () -> adapter.submitSignedPackageBundle(wrongProvFile, verifier, registry, Instant.parse(SIGNED_AT)));
        assertEquals("UNTRUSTED_PROVENANCE", provEx.getMessage());

        // Peer with exportPolicy=online_only rejected with EXPORT_POLICY_DENIED
        ObjectNode onlinePkg = buildGs05PackageNode("online-only-peer", "pkg-online-denied", AS_OF_CUTOFF);
        Path deniedFile = tmpDir.resolve("gs05-denied.nexus-pkg.json");
        Files.writeString(deniedFile, buildSignedBundleJson(onlinePkg, "hmac-sha256", "k2", "online-only-peer", SIGNED_AT, null, ephemeralKey));
        CorrespondenceService.Rejected policyEx = assertThrows(
                CorrespondenceService.Rejected.class,
                () -> adapter.submitSignedPackageBundle(deniedFile, verifier, registry, Instant.parse(SIGNED_AT)));
        assertEquals("EXPORT_POLICY_DENIED", policyEx.getMessage());
    }

    @Test
    void enforcesHttpSignatureOnControllerWhenPeerAuthSchemeIsConfigured() throws Exception {
        KeyPair kp = KeyPairGenerator.getInstance("Ed25519").generateKeyPair();
        String pubPem = PeerSignatureVerifier.toPublicKeyPem(kp.getPublic());

        CapabilityRegistry registry = new CapabilityRegistry();
        registry.bind(peerBinding("iridium-auth", "allow_offline_package", "ed25519", "k-http-1", pubPem, null));
        registry.publish(new CapabilityRegistry.Capability("specification.read", "1.0", List.of("key", "title"), 25, true, "internal", true));

        MockMvc mvc = MockMvcBuilders.standaloneSetup(
                new CorrespondenceController(new CorrespondenceService(), registry, new PeerSignatureVerifier())).build();

        // Bare unsigned request rejected with 401 SIGNATURE_REQUIRED
        mvc.perform(get("/api/correspondence/discovery")
                        .header("x-correspondence-origin", "iridium-auth")
                        .param("audience", "https://peer.example.test/correspondence")
                        .param("revisions", "1.0"))
                .andExpect(status().isUnauthorized())
                .andExpect(jsonPath("$.code").value("SIGNATURE_REQUIRED"));

        // Valid signed request succeeds with 200
        String ts = Instant.now().toString();
        String signingText = PeerSignatureVerifier.canonicalHttpSigningText(
                "GET", "/api/correspondence/discovery", "iridium-auth", "k-http-1", ts, CanonicalJson.sha256(""));
        String sigB64 = PeerSignatureVerifier.signEd25519(signingText, kp.getPrivate());

        mvc.perform(get("/api/correspondence/discovery")
                        .header("x-correspondence-origin", "iridium-auth")
                        .header("x-correspondence-key-id", "k-http-1")
                        .header("x-correspondence-timestamp", ts)
                        .header("x-correspondence-signature", sigB64)
                        .param("audience", "https://peer.example.test/correspondence")
                        .param("revisions", "1.0")
                        .accept(MediaType.APPLICATION_JSON))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.contracts[0].contractName").value("specification.read"));

        // Tampered signature rejected with 403 INVALID_SIGNATURE
        mvc.perform(get("/api/correspondence/discovery")
                        .header("x-correspondence-origin", "iridium-auth")
                        .header("x-correspondence-key-id", "k-http-1")
                        .header("x-correspondence-timestamp", ts)
                        .header("x-correspondence-signature", Base64.getEncoder().encodeToString("invalid-sig".getBytes()))
                        .param("audience", "https://peer.example.test/correspondence")
                        .param("revisions", "1.0"))
                .andExpect(status().isForbidden())
                .andExpect(jsonPath("$.code").value("INVALID_SIGNATURE"));
    }

    @Test
    void verifiesAndIngestsRealTsExportedGs05BundleAcrossCleanAndSeededStores(@TempDir Path tmpDir) throws Exception {
        byte[] bundleBytes;
        String pubKeyPem;
        try (var bundleStream = getClass().getResourceAsStream("/correspondence/ts-exported-gs05-bundle.nexus-pkg.json");
             var pubKeyStream = getClass().getResourceAsStream("/correspondence/ts-exported-gs05-pubkey.pem")) {
            assertNotNull(bundleStream, "TS-exported golden bundle resource must exist");
            assertNotNull(pubKeyStream, "TS-exported golden public key PEM resource must exist");
            bundleBytes = bundleStream.readAllBytes();
            pubKeyPem = new String(pubKeyStream.readAllBytes(), java.nio.charset.StandardCharsets.UTF_8);
        }

        Path goldenFile = tmpDir.resolve("ts-exported-gs05-bundle.nexus-pkg.json");
        Files.write(goldenFile, bundleBytes);

        JsonNode goldenJson = CanonicalJson.MAPPER.readTree(bundleBytes);
        String expectedPackageId = goldenJson.path("package").path("packageId").asText();
        String expectedSourceDigest = goldenJson.path("package").path("sourceDigest").asText();
        assertEquals("pkg-ts-exported-gs05-rev1", expectedPackageId);

        CapabilityRegistry registry = new CapabilityRegistry();
        registry.bind(peerBinding("iridium", "allow_offline_package", "ed25519", "iridium-ed25519-k1", pubKeyPem, null));
        PeerSignatureVerifier verifier = new PeerSignatureVerifier();

        // 1. Clean independent store
        CorrespondenceService cleanStore = new CorrespondenceService("titanium-clean", 256 * 1024);
        FileCorrespondenceAdapter cleanAdapter = new FileCorrespondenceAdapter(cleanStore, registry);
        PackageReceipt cleanReceipt = cleanAdapter.submitSignedPackageBundle(
                goldenFile, verifier, registry, Instant.parse(SIGNED_AT));

        assertEquals(expectedPackageId, cleanReceipt.packageId());
        assertEquals("iridium", cleanReceipt.sourceInstance());
        assertEquals("understood", cleanReceipt.state());
        assertEquals(expectedSourceDigest, cleanReceipt.packageDigest());
        assertEquals(expectedSourceDigest, cleanReceipt.sourceDigest());
        assertTrue(cleanReceipt.rulingAccounted());
        assertEquals("pending", cleanReceipt.localAdoptionStatus());
        assertEquals(0, cleanReceipt.automaticAdoptions());
        assertEquals(0, cleanReceipt.executionEffects());

        // 2. Seeded independent store (pre-populated with a different package)
        CorrespondenceService seededStore = new CorrespondenceService("titanium-seeded", 256 * 1024);
        ObjectNode priorPkgNode = buildGs05PackageNode("iridium", "pkg-prior-seed-other", "2026-12-20T00:00:00.000Z");
        var priorPkg = CanonicalJson.MAPPER.treeToValue(
                priorPkgNode, org.nexus.correspondence.model.CorrespondenceModels.PackageRequest.class);
        PackageReceipt priorReceipt = seededStore.ingest(priorPkg, "iridium");
        assertEquals("understood", priorReceipt.state());

        FileCorrespondenceAdapter seededAdapter = new FileCorrespondenceAdapter(seededStore, registry);
        PackageReceipt seededReceipt = seededAdapter.submitSignedPackageBundle(
                goldenFile, verifier, registry, Instant.parse(SIGNED_AT));

        assertEquals(cleanReceipt.packageDigest(), seededReceipt.packageDigest());
        assertEquals("understood", seededReceipt.state());
        assertTrue(seededReceipt.rulingAccounted());
        assertEquals("pending", seededReceipt.localAdoptionStatus());
        assertEquals(0, seededReceipt.automaticAdoptions());
        assertEquals(0, seededReceipt.executionEffects());

        // 3. Re-delivery idempotency on seeded store
        PackageReceipt replayedReceipt = seededAdapter.submitSignedPackageBundle(
                goldenFile, verifier, registry, Instant.parse(SIGNED_AT));
        assertEquals(seededReceipt.packageDigest(), replayedReceipt.packageDigest());
        assertEquals(0, seededStore.packageConflictCount());

        // 4. Conflicting-version quarantine (409 / PACKAGE_CONFLICT_QUARANTINED) for same packageId
        ObjectNode conflictingPkgNode = buildGs05PackageNode("iridium", expectedPackageId, "2026-12-31T13:00:00.000Z");
        var conflictingPkg = CanonicalJson.MAPPER.treeToValue(
                conflictingPkgNode, org.nexus.correspondence.model.CorrespondenceModels.PackageRequest.class);
        CorrespondenceService.Rejected conflictEx = assertThrows(
                CorrespondenceService.Rejected.class,
                () -> seededStore.ingest(conflictingPkg, "iridium"));
        assertEquals("PACKAGE_CONFLICT_QUARANTINED", conflictEx.getMessage());
        assertEquals(1, seededStore.packageConflictCount());

        // 5. Tampered golden bundle rejected with BUNDLE_SHA256_MISMATCH
        Path tamperedGolden = tmpDir.resolve("ts-exported-gs05-tampered.nexus-pkg.json");
        String goldenText = new String(bundleBytes, java.nio.charset.StandardCharsets.UTF_8);
        Files.writeString(tamperedGolden, goldenText.replace("ADR-062", "ADR-999"));
        CorrespondenceService.Rejected tamperedEx = assertThrows(
                CorrespondenceService.Rejected.class,
                () -> cleanAdapter.submitSignedPackageBundle(tamperedGolden, verifier, registry, Instant.parse(SIGNED_AT)));
        assertEquals("BUNDLE_SHA256_MISMATCH", tamperedEx.getMessage());

        // 6. Wrong-provenance rejection (signature.originId != package.sourceInstance)
        KeyPair rogueKp = KeyPairGenerator.getInstance("Ed25519").generateKeyPair();
        registry.bind(peerBinding("rogue-peer", "allow_offline_package", "ed25519", "rogue-k1",
                PeerSignatureVerifier.toPublicKeyPem(rogueKp.getPublic()), null));
        Path wrongProvFile = tmpDir.resolve("ts-exported-gs05-wrong-prov.nexus-pkg.json");
        Files.writeString(wrongProvFile, buildSignedBundleJson(
                (ObjectNode) goldenJson.path("package"), "ed25519", "rogue-k1", "rogue-peer", SIGNED_AT, rogueKp, null));
        CorrespondenceService.Rejected wrongProvEx = assertThrows(
                CorrespondenceService.Rejected.class,
                () -> cleanAdapter.submitSignedPackageBundle(wrongProvFile, verifier, registry, Instant.parse(SIGNED_AT)));
        assertEquals("UNTRUSTED_PROVENANCE", wrongProvEx.getMessage());
    }
}
