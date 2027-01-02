package org.nexus.core.harness;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.nexus.core.harness.admission.HarnessAdmissionService;
import org.nexus.core.harness.admission.InMemoryHarnessAdmissionStore;
import org.nexus.core.harness.admission.RoleLease;
import org.nexus.core.harness.admission.RunBudgetClock;
import org.nexus.core.harness.api.HarnessJobController;
import org.nexus.core.harness.contract.CanonicalInputDigest;
import org.nexus.core.harness.contract.ContractVersion;
import org.nexus.core.harness.contract.ExecutionMode;
import org.nexus.core.harness.contract.HarnessJobRequest;
import org.nexus.core.harness.contract.JobBudget;
import org.nexus.core.harness.contract.ProviderClass;
import org.nexus.core.harness.policy.InMemoryTacklePolicyStore;
import org.nexus.core.harness.policy.LocalTacklePolicyResolver;
import org.nexus.core.harness.policy.TackleModelBinding;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import tools.jackson.databind.json.JsonMapper;

import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.Map;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class HarnessJobControllerTest {

    private static final Instant FIXED_NOW = Instant.parse("2027-01-02T05:00:00Z");

    private final JsonMapper mapper = JsonMapper.builder().build();
    private MockMvc mvc;

    @BeforeEach
    void setUp() {
        InMemoryTacklePolicyStore policyStore = new InMemoryTacklePolicyStore("iridium", "policy-v1");
        policyStore.addBinding(new TackleModelBinding(
                "b-eng-1", "engineer", "direct-inference", "ollama-local", "qwen2.5-coder:32b",
                ProviderClass.REAL_PROVIDER, ExecutionMode.DIRECT_MODEL,
                true, false, true, 1, 50_000L, "policy-v1"));

        InMemoryHarnessAdmissionStore admissionStore = new InMemoryHarnessAdmissionStore();
        admissionStore.registerLease(new RoleLease(
                "lease-1", "iridium", "engineer", "direct-inference", "engineer-holder",
                2, 1, FIXED_NOW.plusSeconds(3600), false));

        HarnessAdmissionService service = new HarnessAdmissionService(
                policyStore,
                new LocalTacklePolicyResolver(policyStore),
                admissionStore,
                new RunBudgetClock(Clock.fixed(FIXED_NOW, ZoneOffset.UTC))
        );

        mvc = MockMvcBuilders.standaloneSetup(new HarnessJobController(service)).build();
    }

    @Test
    void submitListInspectEventsReceiptsAndInterruptFlow() throws Exception {
        HarnessJobRequest req = new HarnessJobRequest(
                ContractVersion.CURRENT,
                "job-api-1",
                "idem-api-1",
                "iridium",
                "engineer-holder",
                "engineer",
                "direct-inference",
                "lease-1",
                ExecutionMode.DIRECT_MODEL,
                "ctx:api",
                CanonicalInputDigest.sha256("api-payload"),
                null,
                new JobBudget(30_000L, 2048, 50_000L, 1),
                Map.of()
        );
        String body = mapper.writeValueAsString(req);

        // Fresh submit -> 202 Accepted
        mvc.perform(post("/api/harness/jobs")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isAccepted())
                .andExpect(jsonPath("$.jobId").value("job-api-1"))
                .andExpect(jsonPath("$.state").value("ACCEPTED"))
                .andExpect(jsonPath("$.reconciled").value(false));

        // Duplicate submit -> 200 OK reconciled
        mvc.perform(post("/api/harness/jobs")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.jobId").value("job-api-1"))
                .andExpect(jsonPath("$.reconciled").value(true));

        // Second distinct job while first is active (maxConcurrent=1) -> 429 CAPACITY_DENIED
        HarnessJobRequest second = new HarnessJobRequest(
                ContractVersion.CURRENT,
                "job-api-2",
                "idem-api-2",
                "iridium",
                "engineer-holder",
                "engineer",
                "direct-inference",
                "lease-1",
                ExecutionMode.DIRECT_MODEL,
                "ctx:api",
                CanonicalInputDigest.sha256("api-payload-2"),
                null,
                new JobBudget(30_000L, 2048, 50_000L, 1),
                Map.of()
        );
        mvc.perform(post("/api/harness/jobs")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(mapper.writeValueAsString(second)))
                .andExpect(status().isTooManyRequests())
                .andExpect(jsonPath("$.code").value("CAPACITY_DENIED"));

        // Wrong issuer -> 403 ISSUER_MISMATCH
        HarnessJobRequest foreign = new HarnessJobRequest(
                ContractVersion.CURRENT,
                "job-api-foreign",
                "idem-api-foreign",
                "titanium",
                "engineer-holder",
                "engineer",
                "direct-inference",
                "lease-1",
                ExecutionMode.DIRECT_MODEL,
                "ctx:api",
                CanonicalInputDigest.sha256("foreign-payload"),
                null,
                new JobBudget(30_000L, 2048, 50_000L, 1),
                Map.of()
        );
        mvc.perform(post("/api/harness/jobs")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(mapper.writeValueAsString(foreign)))
                .andExpect(status().isForbidden())
                .andExpect(jsonPath("$.code").value("ISSUER_MISMATCH"));

        // List jobs
        mvc.perform(get("/api/harness/jobs"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.count").value(1));

        // Get job & 404
        mvc.perform(get("/api/harness/jobs/job-api-1"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.jobId").value("job-api-1"));
        mvc.perform(get("/api/harness/jobs/nonexistent"))
                .andExpect(status().isNotFound());

        // Interrupt job -> CANCELLED
        mvc.perform(post("/api/harness/jobs/job-api-1/interrupt")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"reason\":\"operator cancel\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.state").value("CANCELLED"));

        // Events & Receipts
        mvc.perform(get("/api/harness/jobs/job-api-1/events"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.events.length()").value(2))
                .andExpect(jsonPath("$.lastSequence").value(2));

        mvc.perform(get("/api/harness/jobs/job-api-1/receipts"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.count").value(3));
    }
}
