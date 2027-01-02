package org.nexus.core.harness;

import org.junit.jupiter.api.Test;
import org.nexus.core.harness.contract.CanonicalInputDigest;
import org.nexus.core.harness.contract.ContractVersion;
import org.nexus.core.harness.contract.ExecutionMode;
import org.nexus.core.harness.contract.HarnessEvidenceReceipt;
import org.nexus.core.harness.contract.HarnessJobEnvelope;
import org.nexus.core.harness.contract.HarnessJobRequest;
import org.nexus.core.harness.contract.HarnessJobState;
import org.nexus.core.harness.contract.HarnessStreamEvent;
import org.nexus.core.harness.contract.JobBudget;
import org.nexus.core.harness.contract.ProviderClass;
import tools.jackson.databind.json.JsonMapper;

import java.time.Instant;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

class ContractSerializationTest {

    private final JsonMapper mapper = JsonMapper.builder().build();

    @Test
    void contractVersionAcceptsJhV1AndRejectsUnknown() {
        assertThat(ContractVersion.parse("jh.v1")).isEqualTo(ContractVersion.JH_V1);
        assertThat(ContractVersion.isSupported("jh.v1")).isTrue();
        assertThat(ContractVersion.isSupported("jh.v2")).isFalse();
        assertThat(ContractVersion.isSupported(null)).isFalse();

        assertThatThrownBy(() -> ContractVersion.parse("jh.v99"))
                .isInstanceOf(IllegalArgumentException.class)
                .hasMessageContaining("Unsupported harness contract version");
    }

    @Test
    void canonicalInputDigestIsDeterministicAndValidatesFormat() {
        String d1 = CanonicalInputDigest.sha256("{\"role\":\"engineer\",\"task\":\"jh-01\"}");
        String d2 = CanonicalInputDigest.sha256("{\"role\":\"engineer\",\"task\":\"jh-01\"}");
        String d3 = CanonicalInputDigest.sha256("{\"role\":\"engineer\",\"task\":\"jh-02\"}");

        assertThat(d1).isEqualTo(d2).startsWith("sha256:");
        assertThat(d1).isNotEqualTo(d3);
        assertThat(CanonicalInputDigest.isValid(d1)).isTrue();
        assertThat(CanonicalInputDigest.isValid("md5:1234")).isFalse();
        assertThat(CanonicalInputDigest.isValid("sha256:ZZZZ")).isFalse();
        assertThat(CanonicalInputDigest.isValid(null)).isFalse();
    }

    @Test
    void jobStateEnforcesTerminalImmutability() {
        assertThat(HarnessJobState.ACCEPTED.isActive()).isTrue();
        assertThat(HarnessJobState.ACCEPTED.canTransitionTo(HarnessJobState.RUNNING)).isTrue();
        assertThat(HarnessJobState.RUNNING.canTransitionTo(HarnessJobState.COMPLETED)).isTrue();
        assertThat(HarnessJobState.RUNNING.canTransitionTo(HarnessJobState.CANCELLED)).isTrue();
        assertThat(HarnessJobState.RUNNING.canTransitionTo(HarnessJobState.TIMED_OUT)).isTrue();
        assertThat(HarnessJobState.RUNNING.canTransitionTo(HarnessJobState.INDETERMINATE)).isTrue();

        for (HarnessJobState terminal : new HarnessJobState[]{
                HarnessJobState.COMPLETED,
                HarnessJobState.FAILED,
                HarnessJobState.CANCELLED,
                HarnessJobState.TIMED_OUT,
                HarnessJobState.DENIED,
                HarnessJobState.INDETERMINATE
        }) {
            assertThat(terminal.isTerminal()).isTrue();
            assertThat(terminal.canTransitionTo(HarnessJobState.ACCEPTED)).isFalse();
            assertThat(terminal.canTransitionTo(HarnessJobState.RUNNING)).isFalse();
            assertThat(terminal.canTransitionTo(HarnessJobState.COMPLETED)).isFalse();
        }
    }

    @Test
    void executionModeSeparatesPtyCapability() {
        assertThat(ExecutionMode.DIRECT_MODEL.isPtyCapable()).isFalse();
        assertThat(ExecutionMode.SUPERVISED_CLI.isPtyCapable()).isTrue();
        assertThat(ExecutionMode.MEDIATED_AGENT.isPtyCapable()).isFalse();
    }

    @Test
    void jobBudgetRejectsInvalidBounds() {
        assertThatThrownBy(() -> new JobBudget(0, 100, 100, 1))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new JobBudget(5000, 0, 100, 1))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new JobBudget(5000, 100, -1, 1))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> new JobBudget(5000, 100, 100, 0))
                .isInstanceOf(IllegalArgumentException.class);
    }

    @Test
    void contractRecordsRoundTripThroughJson() {
        Instant now = Instant.parse("2027-01-02T03:00:00Z");
        String digest = CanonicalInputDigest.sha256("sample-input");
        JobBudget budget = new JobBudget(60_000L, 4096, 50_000L, 1);

        HarnessJobRequest req = new HarnessJobRequest(
                ContractVersion.CURRENT,
                "job-001",
                "idem-001",
                "iridium",
                "engineer-session-1",
                "engineer",
                "direct-inference",
                "lease-eng-1",
                ExecutionMode.DIRECT_MODEL,
                "ctx:plan-jh01",
                digest,
                "schema:judgment.v1",
                budget,
                Map.of("temperature", "0.2")
        );

        String reqJson = mapper.writeValueAsString(req);
        HarnessJobRequest parsedReq = mapper.readValue(reqJson, HarnessJobRequest.class);
        assertThat(parsedReq).isEqualTo(req);

        HarnessJobEnvelope env = new HarnessJobEnvelope(
                ContractVersion.CURRENT,
                "job-001",
                "idem-001",
                "iridium",
                "iridium",
                "engineer",
                "direct-inference",
                "lease-eng-1",
                ExecutionMode.DIRECT_MODEL,
                HarnessJobState.ACCEPTED,
                "qwen2.5-coder:32b",
                "ollama-local",
                ProviderClass.REAL_PROVIDER,
                "policy-v1",
                digest,
                budget,
                now,
                now,
                now.plusSeconds(60),
                1,
                null,
                false
        );

        String envJson = mapper.writeValueAsString(env);
        HarnessJobEnvelope parsedEnv = mapper.readValue(envJson, HarnessJobEnvelope.class);
        assertThat(parsedEnv).isEqualTo(env);

        HarnessEvidenceReceipt receipt = new HarnessEvidenceReceipt(
                "rcpt-1",
                ContractVersion.CURRENT,
                "job-001",
                "idem-001",
                "iridium",
                "iridium",
                "engineer",
                "direct-inference",
                HarnessJobState.ACCEPTED,
                "ADMITTED",
                "Atomically admitted",
                ProviderClass.REAL_PROVIDER,
                "qwen2.5-coder:32b",
                "policy-v1",
                digest,
                1,
                0L,
                now
        );
        String receiptJson = mapper.writeValueAsString(receipt);
        assertThat(mapper.readValue(receiptJson, HarnessEvidenceReceipt.class)).isEqualTo(receipt);

        HarnessStreamEvent event = new HarnessStreamEvent(
                ContractVersion.CURRENT,
                "job-001",
                1L,
                "JOB_ACCEPTED",
                HarnessJobState.ACCEPTED,
                "Admitted",
                now
        );
        String eventJson = mapper.writeValueAsString(event);
        assertThat(mapper.readValue(eventJson, HarnessStreamEvent.class)).isEqualTo(event);
    }
}
