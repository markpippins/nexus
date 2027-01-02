package org.nexus.core.harness;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.nexus.core.harness.contract.CanonicalInputDigest;
import org.nexus.core.harness.contract.ContractVersion;
import org.nexus.core.harness.contract.ExecutionMode;
import org.nexus.core.harness.contract.HarnessJobRequest;
import org.nexus.core.harness.contract.JobBudget;
import org.nexus.core.harness.contract.ProviderClass;
import org.nexus.core.harness.policy.InMemoryTacklePolicyStore;
import org.nexus.core.harness.policy.LocalTacklePolicyResolver;
import org.nexus.core.harness.policy.PolicyDecision;
import org.nexus.core.harness.policy.TackleModelBinding;

import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;

class LocalTacklePolicyResolverTest {

    private InMemoryTacklePolicyStore policyStore;
    private LocalTacklePolicyResolver resolver;

    @BeforeEach
    void setUp() {
        policyStore = new InMemoryTacklePolicyStore("iridium", "policy-rev-42");
        resolver = new LocalTacklePolicyResolver(policyStore);
    }

    @Test
    void selectsVerifiedDirectCandidateAndRecordsExclusions() {
        // Seed inactive, unverified higher-priority, CLI-only, and verified direct candidates
        policyStore.addBinding(new TackleModelBinding(
                "b-inactive", "engineer", "direct-inference", "prov-a", "model-inactive",
                ProviderClass.REAL_PROVIDER, ExecutionMode.DIRECT_MODEL,
                false, false, true, 1, 10_000L, "policy-rev-42"));
        policyStore.addBinding(new TackleModelBinding(
                "b-unverified", "engineer", "direct-inference", "prov-a", "model-unverified",
                ProviderClass.REAL_PROVIDER, ExecutionMode.DIRECT_MODEL,
                true, false, false, 2, 10_000L, "policy-rev-42"));
        policyStore.addBinding(new TackleModelBinding(
                "b-cli-only", "engineer", "direct-inference", "prov-cli", "model-cli",
                ProviderClass.REAL_PROVIDER, ExecutionMode.SUPERVISED_CLI,
                true, false, true, 3, 10_000L, "policy-rev-42"));
        policyStore.addBinding(new TackleModelBinding(
                "b-verified-direct", "engineer", "direct-inference", "ollama-local", "qwen2.5-coder:32b",
                ProviderClass.REAL_PROVIDER, ExecutionMode.DIRECT_MODEL,
                true, false, true, 10, 20_000L, "policy-rev-42"));

        PolicyDecision decision = resolver.resolve(baseRequest("iridium", "engineer", "direct-inference", Map.of()));

        assertThat(decision.allowed()).isTrue();
        assertThat(decision.selectedBinding().bindingId()).isEqualTo("b-verified-direct");
        assertThat(decision.selectedBinding().providerClass()).isEqualTo(ProviderClass.REAL_PROVIDER);
        assertThat(decision.excludedReasons()).containsExactlyInAnyOrder(
                "b-inactive:INACTIVE",
                "b-unverified:UNVERIFIED",
                "b-cli-only:MODE_MISMATCH"
        );
    }

    @Test
    void rejectsWrongIssuerWithIssuerMismatch() {
        policyStore.addBinding(verifiedRealBinding("b-ok", "engineer", "direct-inference", 5));

        PolicyDecision decision = resolver.resolve(baseRequest("titanium", "engineer", "direct-inference", Map.of()));

        assertThat(decision.allowed()).isFalse();
        assertThat(decision.reasonCode()).isEqualTo(LocalTacklePolicyResolver.CODE_ISSUER_MISMATCH);
        assertThat(decision.selectedBinding()).isNull();
    }

    @Test
    void rejectsDeprecatedModelWithNoUnauthorizedFallback() {
        policyStore.addBinding(new TackleModelBinding(
                "b-deprecated", "engineer", "direct-inference", "ollama-local", "legacy-model",
                ProviderClass.REAL_PROVIDER, ExecutionMode.DIRECT_MODEL,
                true, true, true, 1, 10_000L, "policy-rev-42"));
        // Even if another role has an active model, resolver must never fall back to another role
        policyStore.addBinding(verifiedRealBinding("b-other-role", "reviewer", "direct-inference", 1));

        PolicyDecision decision = resolver.resolve(baseRequest("iridium", "engineer", "direct-inference", Map.of()));

        assertThat(decision.allowed()).isFalse();
        assertThat(decision.reasonCode()).isEqualTo(LocalTacklePolicyResolver.CODE_MODEL_DEPRECATED);
        assertThat(decision.excludedReasons()).contains("b-deprecated:DEPRECATED");
    }

    @Test
    void rejectsSsrfEndpointAndCredentialOverridesWithoutEchoingValues() {
        policyStore.addBinding(verifiedRealBinding("b-ok", "engineer", "direct-inference", 5));

        String untrustedHost = "https://untrusted.example.invalid/v1";
        PolicyDecision endpointDecision = resolver.resolve(
                baseRequest("iridium", "engineer", "direct-inference", Map.of("endpoint_url", untrustedHost)));
        assertThat(endpointDecision.allowed()).isFalse();
        assertThat(endpointDecision.reasonCode()).isEqualTo(LocalTacklePolicyResolver.CODE_FORBIDDEN_OVERRIDE);
        assertThat(endpointDecision.explanation()).doesNotContain(untrustedHost);

        String canaryValue = "canary-value-do-not-leak-999";
        PolicyDecision keyDecision = resolver.resolve(
                baseRequest("iridium", "engineer", "direct-inference", Map.of("api_key", canaryValue)));
        assertThat(keyDecision.allowed()).isFalse();
        assertThat(keyDecision.reasonCode()).isEqualTo(LocalTacklePolicyResolver.CODE_FORBIDDEN_OVERRIDE);
        assertThat(keyDecision.explanation()).doesNotContain(canaryValue);

        PolicyDecision sneakyUrlValue = resolver.resolve(
                baseRequest("iridium", "engineer", "direct-inference", Map.of("custom_target", untrustedHost)));
        assertThat(sneakyUrlValue.allowed()).isFalse();
        assertThat(sneakyUrlValue.reasonCode()).isEqualTo(LocalTacklePolicyResolver.CODE_FORBIDDEN_OVERRIDE);
    }

    @Test
    void separatesSyntheticStubFromRealProviderByScopePolicy() {
        policyStore.addBinding(new TackleModelBinding(
                "b-synth", "engineer", "direct-inference", "stub-prov", "synthetic-echo",
                ProviderClass.SYNTHETIC_STUB, ExecutionMode.DIRECT_MODEL,
                true, false, true, 1, 0L, "policy-rev-42"));

        PolicyDecision denied = resolver.resolve(baseRequest("iridium", "engineer", "direct-inference", Map.of()));
        assertThat(denied.allowed()).isFalse();
        assertThat(denied.reasonCode()).isEqualTo(LocalTacklePolicyResolver.CODE_NO_VERIFIED_BINDING);
        assertThat(denied.excludedReasons()).contains("b-synth:SYNTHETIC_NOT_ALLOWED");

        policyStore.allowSyntheticScope("direct-inference");
        PolicyDecision allowed = resolver.resolve(baseRequest("iridium", "engineer", "direct-inference", Map.of()));
        assertThat(allowed.allowed()).isTrue();
        assertThat(allowed.selectedBinding().providerClass()).isEqualTo(ProviderClass.SYNTHETIC_STUB);
    }

    @Test
    void rejectsAmbiguousPriorityTieAndUnknownRoleAndUnsupportedVersion() {
        policyStore.addBinding(verifiedRealBinding("b-tie-1", "engineer", "direct-inference", 5));
        policyStore.addBinding(verifiedRealBinding("b-tie-2", "engineer", "direct-inference", 5));

        PolicyDecision tie = resolver.resolve(baseRequest("iridium", "engineer", "direct-inference", Map.of()));
        assertThat(tie.allowed()).isFalse();
        assertThat(tie.reasonCode()).isEqualTo(LocalTacklePolicyResolver.CODE_AMBIGUOUS_TIE);

        PolicyDecision unknownRole = resolver.resolve(baseRequest("iridium", "ghost-role", "direct-inference", Map.of()));
        assertThat(unknownRole.allowed()).isFalse();
        assertThat(unknownRole.reasonCode()).isEqualTo(LocalTacklePolicyResolver.CODE_ROLE_NOT_FOUND);

        HarnessJobRequest badVersion = new HarnessJobRequest(
                "jh.v99", "job-v99", "idem-v99", "iridium", "holder-1",
                "engineer", "direct-inference", "lease-1", ExecutionMode.DIRECT_MODEL,
                null, CanonicalInputDigest.sha256("x"), null,
                new JobBudget(10_000L, 1024, 50_000L, 1), Map.of());
        PolicyDecision versionDecision = resolver.resolve(badVersion);
        assertThat(versionDecision.allowed()).isFalse();
        assertThat(versionDecision.reasonCode()).isEqualTo(LocalTacklePolicyResolver.CODE_UNSUPPORTED_VERSION);
    }

    private static TackleModelBinding verifiedRealBinding(String id, String role, String scope, int priority) {
        return new TackleModelBinding(
                id, role, scope, "ollama-local", "qwen2.5-coder:32b",
                ProviderClass.REAL_PROVIDER, ExecutionMode.DIRECT_MODEL,
                true, false, true, priority, 25_000L, "policy-rev-42");
    }

    private static HarnessJobRequest baseRequest(
            String issuer,
            String role,
            String scope,
            Map<String, String> overrides
    ) {
        return new HarnessJobRequest(
                ContractVersion.CURRENT,
                "job-pol-1",
                "idem-pol-1",
                issuer,
                "engineer-holder",
                role,
                scope,
                "lease-eng-1",
                ExecutionMode.DIRECT_MODEL,
                "ctx:jh02",
                CanonicalInputDigest.sha256("payload"),
                null,
                new JobBudget(30_000L, 2048, 50_000L, 1),
                overrides
        );
    }
}
