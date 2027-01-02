package org.nexus.core.harness.contract;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HexFormat;
import java.util.Objects;

/**
 * Canonical input digest convention shared across JVM and TypeScript harness contracts (JH-01).
 */
public final class CanonicalInputDigest {

    public static final String PREFIX = "sha256:";

    private CanonicalInputDigest() {
    }

    public static String sha256(String canonicalPayload) {
        Objects.requireNonNull(canonicalPayload, "canonicalPayload must not be null");
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] digest = md.digest(canonicalPayload.getBytes(StandardCharsets.UTF_8));
            return PREFIX + HexFormat.of().formatHex(digest);
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException("SHA-256 algorithm unavailable", e);
        }
    }

    public static boolean isValid(String digest) {
        if (digest == null || !digest.startsWith(PREFIX)) {
            return false;
        }
        String hex = digest.substring(PREFIX.length());
        if (hex.length() != 64) {
            return false;
        }
        for (int i = 0; i < hex.length(); i++) {
            char c = hex.charAt(i);
            boolean hexDigit = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
            if (!hexDigit) {
                return false;
            }
        }
        return true;
    }
}
