package org.nexus.correspondence.core;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.nexus.correspondence.model.CorrespondenceModels.PackageRequest;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;
import java.security.KeyFactory;
import java.security.MessageDigest;
import java.security.PrivateKey;
import java.security.PublicKey;
import java.security.Signature;
import java.security.spec.X509EncodedKeySpec;
import java.time.Instant;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.function.Function;

/**
 * Cryptographic Peer Signature Verifier for NC-06 Phase 1 (Plan #8261701).
 *
 * Verifies Ed25519 (primary) and HMAC-SHA256 (fallback) signatures over c14n-v1
 * canonical payloads, matching TypeScript `peer-auth.ts` byte-for-byte.
 */
public final class PeerSignatureVerifier {
    public static final long DEFAULT_HTTP_MAX_SKEW_MS = 300_000L;

    public record VerifiedBundle(
            PackageRequest pkg,
            String originId,
            String algorithm,
            String keyId,
            String signedAt,
            String bundleSha256
    ) {}

    private final Function<String, String> envResolver;

    public PeerSignatureVerifier() {
        this(System::getenv);
    }

    public PeerSignatureVerifier(Function<String, String> envResolver) {
        this.envResolver = Objects.requireNonNull(envResolver);
    }

    /**
     * Build deterministic c14n-v1 bundle signing text from parsed JsonNode (preserves exact JSON fields).
     */
    public static String canonicalBundleSigningText(
            String bundleVersion,
            JsonNode packageNode,
            String algorithm,
            String keyId,
            String originId,
            String signedAt
    ) {
        ObjectNode node = CanonicalJson.MAPPER.createObjectNode();
        node.put("algorithm", algorithm);
        node.put("bundleVersion", bundleVersion);
        node.put("keyId", keyId);
        node.put("originId", originId);
        node.set("package", packageNode);
        node.put("signedAt", signedAt);
        return CanonicalJson.text(node);
    }

    /**
     * Compute deterministic bundleSha256 over `{ bundleVersion, package, signature }`.
     */
    public static String computeBundleSha256(String bundleVersion, JsonNode packageNode, JsonNode signatureNode) {
        ObjectNode node = CanonicalJson.MAPPER.createObjectNode();
        node.put("bundleVersion", bundleVersion);
        node.set("package", packageNode);
        node.set("signature", signatureNode);
        return CanonicalJson.sha256(CanonicalJson.text(node));
    }

    /**
     * Build deterministic c14n-v1 signing text for HTTP correspondence requests.
     */
    public static String canonicalHttpSigningText(
            String method,
            String path,
            String originId,
            String keyId,
            String timestamp,
            String bodySha256
    ) {
        Map<String, Object> m = new LinkedHashMap<>();
        m.put("bodySha256", bodySha256);
        m.put("keyId", keyId);
        m.put("method", method.toUpperCase());
        m.put("originId", originId);
        m.put("path", path);
        m.put("timestamp", timestamp);
        return CanonicalJson.text(m);
    }

    /**
     * Sign canonical UTF-8 payload using Ed25519 private key.
     */
    public static String signEd25519(String canonicalText, PrivateKey privateKey) {
        try {
            Signature sig = Signature.getInstance("Ed25519");
            sig.initSign(privateKey);
            sig.update(canonicalText.getBytes(StandardCharsets.UTF_8));
            return Base64.getEncoder().encodeToString(sig.sign());
        } catch (Exception ex) {
            throw new IllegalStateException("Ed25519 signing failed", ex);
        }
    }

    /**
     * Sign canonical UTF-8 payload using HMAC-SHA256.
     */
    public static String signHmacSha256(String canonicalText, String keyMaterial) {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(keyMaterial.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
            byte[] digest = mac.doFinal(canonicalText.getBytes(StandardCharsets.UTF_8));
            return Base64.getEncoder().encodeToString(digest);
        } catch (Exception ex) {
            throw new IllegalStateException("HMAC-SHA256 signing failed", ex);
        }
    }

    /**
     * Encode an Ed25519 X.509 SPKI public key as PEM (compatible with Node crypto).
     */
    public static String toPublicKeyPem(PublicKey publicKey) {
        String b64 = Base64.getMimeEncoder(64, "\n".getBytes(StandardCharsets.UTF_8)).encodeToString(publicKey.getEncoded());
        return "-----BEGIN PUBLIC KEY-----\n" + b64 + "\n-----END PUBLIC KEY-----\n";
    }

    /**
     * Verify a raw `.nexus-pkg.json` signed offline bundle against enrolled PeerBinding policy and keys.
     */
    public VerifiedBundle verifyBundleJson(byte[] rawJson, CapabilityRegistry registry, Instant now) {
        JsonNode root;
        try {
            root = CanonicalJson.MAPPER.readTree(rawJson);
        } catch (Exception ex) {
            throw new CorrespondenceService.Rejected("MALFORMED_BUNDLE");
        }
        if (root == null || !root.isObject()) {
            throw new CorrespondenceService.Rejected("MALFORMED_BUNDLE");
        }
        String bundleVersion = textOrNull(root.get("bundleVersion"));
        if (!"1.0".equals(bundleVersion)) {
            throw new CorrespondenceService.Rejected("UNSUPPORTED_BUNDLE_VERSION");
        }
        JsonNode pkgNode = root.get("package");
        JsonNode sigNode = root.get("signature");
        String declaredSha256 = textOrNull(root.get("bundleSha256"));
        if (pkgNode == null || !pkgNode.isObject() || sigNode == null || !sigNode.isObject() || isBlank(declaredSha256)) {
            throw new CorrespondenceService.Rejected("MALFORMED_BUNDLE");
        }

        // 1. Verify outer bundleSha256
        String computedSha256 = computeBundleSha256(bundleVersion, pkgNode, sigNode);
        if (!computedSha256.equals(declaredSha256)) {
            throw new CorrespondenceService.Rejected("BUNDLE_SHA256_MISMATCH");
        }

        String algorithm = textOrNull(sigNode.get("algorithm"));
        String keyId = textOrNull(sigNode.get("keyId"));
        String originId = textOrNull(sigNode.get("originId"));
        String signedAt = textOrNull(sigNode.get("signedAt"));
        String signatureB64 = textOrNull(sigNode.get("signatureB64"));
        if (isBlank(algorithm) || isBlank(keyId) || isBlank(originId) || isBlank(signedAt) || isBlank(signatureB64)) {
            throw new CorrespondenceService.Rejected("MALFORMED_BUNDLE");
        }

        PackageRequest pkg;
        try {
            pkg = CanonicalJson.MAPPER.treeToValue(pkgNode, PackageRequest.class);
        } catch (Exception ex) {
            throw new CorrespondenceService.Rejected("INVALID_PACKAGE");
        }

        // 2. Verify provenance match
        if (!originId.equals(pkg.sourceInstance())) {
            throw new CorrespondenceService.Rejected("UNTRUSTED_PROVENANCE");
        }

        // 3. Verify peer binding enrollment, validity window, and allow_offline_package export policy
        Optional<CapabilityRegistry.Binding> bindingOpt = registry.findBinding(originId);
        if (bindingOpt.isEmpty()) {
            throw new CorrespondenceService.Rejected("EXPORT_POLICY_DENIED");
        }
        CapabilityRegistry.Binding binding = bindingOpt.get();
        if (binding.revoked()
                || now.isBefore(binding.validFrom())
                || !now.isBefore(binding.validUntil())
                || !"allow_offline_package".equals(binding.exportPolicy())) {
            throw new CorrespondenceService.Rejected("EXPORT_POLICY_DENIED");
        }

        // 4. Verify algorithm, keyId, and cryptographic signature
        if (!isBlank(binding.authScheme()) && !binding.authScheme().equals(algorithm)) {
            throw new CorrespondenceService.Rejected("INVALID_SIGNATURE");
        }
        if (!isBlank(binding.keyId()) && !binding.keyId().equals(keyId)) {
            throw new CorrespondenceService.Rejected("INVALID_SIGNATURE");
        }

        String signingText = canonicalBundleSigningText(bundleVersion, pkgNode, algorithm, keyId, originId, signedAt);
        if (!verifyCanonicalText(signingText, algorithm, signatureB64, binding)) {
            throw new CorrespondenceService.Rejected("INVALID_SIGNATURE");
        }

        return new VerifiedBundle(pkg, originId, algorithm, keyId, signedAt, declaredSha256);
    }

    /**
     * Verify incoming HTTP request signature headers when the peer's Binding configures `authScheme`.
     * Backwards-compatible no-op when `authScheme` is not configured on the binding.
     */
    public void verifyHttpRequest(
            String originId,
            String keyId,
            String timestamp,
            String signatureB64,
            String method,
            String path,
            Object body,
            CapabilityRegistry registry,
            Instant now,
            long maxSkewMs
    ) {
        if (isBlank(originId)) {
            return;
        }
        Optional<CapabilityRegistry.Binding> bindingOpt = registry.findBinding(originId);
        if (bindingOpt.isEmpty() || isBlank(bindingOpt.get().authScheme())) {
            return;
        }
        CapabilityRegistry.Binding binding = bindingOpt.get();
        if (isBlank(keyId) || isBlank(timestamp) || isBlank(signatureB64)) {
            throw new CorrespondenceService.Rejected("SIGNATURE_REQUIRED");
        }
        if (!isBlank(binding.keyId()) && !binding.keyId().equals(keyId)) {
            throw new CorrespondenceService.Rejected("INVALID_SIGNATURE");
        }
        Instant ts;
        try {
            ts = Instant.parse(timestamp);
        } catch (Exception ex) {
            throw new CorrespondenceService.Rejected("INVALID_SIGNATURE");
        }
        long skew = Math.abs(now.toEpochMilli() - ts.toEpochMilli());
        if (skew > maxSkewMs) {
            throw new CorrespondenceService.Rejected("INVALID_SIGNATURE");
        }

        String bodySha256;
        if (body == null) {
            bodySha256 = CanonicalJson.sha256("");
        } else if (body instanceof String s) {
            bodySha256 = CanonicalJson.sha256(s);
        } else {
            bodySha256 = CanonicalJson.sha256(CanonicalJson.text(body));
        }

        String signingText = canonicalHttpSigningText(method, path, originId, keyId, timestamp, bodySha256);
        if (!verifyCanonicalText(signingText, binding.authScheme(), signatureB64, binding)) {
            throw new CorrespondenceService.Rejected("INVALID_SIGNATURE");
        }
    }

    public boolean verifyCanonicalText(
            String canonicalText,
            String algorithm,
            String signatureB64,
            CapabilityRegistry.Binding binding
    ) {
        if (isBlank(canonicalText) || isBlank(algorithm) || isBlank(signatureB64) || binding == null) {
            return false;
        }
        byte[] sigBytes;
        try {
            sigBytes = Base64.getDecoder().decode(signatureB64);
            if (sigBytes.length == 0) {
                return false;
            }
        } catch (IllegalArgumentException ex) {
            return false;
        }

        byte[] payload = canonicalText.getBytes(StandardCharsets.UTF_8);
        if ("ed25519".equals(algorithm)) {
            if (isBlank(binding.publicKeyPem())) {
                return false;
            }
            try {
                PublicKey pub = parseSpkiPublicKey(binding.publicKeyPem());
                Signature sig = Signature.getInstance("Ed25519");
                sig.initVerify(pub);
                sig.update(payload);
                return sig.verify(sigBytes);
            } catch (Exception ex) {
                return false;
            }
        }
        if ("hmac-sha256".equals(algorithm)) {
            if (isBlank(binding.secretEnvRef())) {
                return false;
            }
            String keyMaterial = envResolver.apply(binding.secretEnvRef());
            if (isBlank(keyMaterial)) {
                return false;
            }
            try {
                Mac mac = Mac.getInstance("HmacSHA256");
                mac.init(new SecretKeySpec(keyMaterial.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
                byte[] expected = mac.doFinal(payload);
                return MessageDigest.isEqual(expected, sigBytes);
            } catch (Exception ex) {
                return false;
            }
        }
        return false;
    }

    private static PublicKey parseSpkiPublicKey(String pem) throws Exception {
        String normalized = pem
                .replace("-----BEGIN PUBLIC KEY-----", "")
                .replace("-----END PUBLIC KEY-----", "")
                .replaceAll("\\s+", "");
        byte[] der = Base64.getDecoder().decode(normalized);
        KeyFactory kf = KeyFactory.getInstance("Ed25519");
        return kf.generatePublic(new X509EncodedKeySpec(der));
    }

    private static String textOrNull(JsonNode node) {
        return node == null || node.isNull() || !node.isTextual() ? null : node.asText();
    }

    private static boolean isBlank(String s) {
        return s == null || s.isBlank();
    }
}
