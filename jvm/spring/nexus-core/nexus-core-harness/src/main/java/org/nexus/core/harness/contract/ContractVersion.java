package org.nexus.core.harness.contract;

import java.util.Objects;

/**
 * Version identifier for the portable JVM execution harness contract (JH-01).
 */
public record ContractVersion(String value) {

    public static final String CURRENT = "jh.v1";
    public static final ContractVersion JH_V1 = new ContractVersion(CURRENT);

    public ContractVersion {
        Objects.requireNonNull(value, "contractVersion must not be null");
        String trimmed = value.trim();
        if (!CURRENT.equals(trimmed)) {
            throw new IllegalArgumentException(
                    "Unsupported harness contract version: '" + value + "'; supported: " + CURRENT);
        }
        value = trimmed;
    }

    public static ContractVersion parse(String raw) {
        return new ContractVersion(raw);
    }

    public static boolean isSupported(String raw) {
        return raw != null && CURRENT.equals(raw.trim());
    }
}
