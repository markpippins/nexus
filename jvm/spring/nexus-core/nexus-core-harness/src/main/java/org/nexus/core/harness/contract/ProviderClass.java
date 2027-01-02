package org.nexus.core.harness.contract;

/**
 * Provenance classification separating real model providers from synthetic test stubs (JH-02).
 */
public enum ProviderClass {
    REAL_PROVIDER,
    SYNTHETIC_STUB
}
