package org.nexus.core.harness;

import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.nexus.core.harness.admission.AdmissionOutcome;
import org.nexus.core.harness.admission.HarnessAdmissionService;
import org.nexus.core.harness.admission.InMemoryHarnessAdmissionStore;
import org.nexus.core.harness.admission.JdbcHarnessAdmissionStore;
import org.nexus.core.harness.admission.RoleLease;
import org.nexus.core.harness.admission.RunBudgetClock;
import org.nexus.core.harness.contract.CanonicalInputDigest;
import org.nexus.core.harness.contract.ContractVersion;
import org.nexus.core.harness.contract.ExecutionMode;
import org.nexus.core.harness.contract.HarnessJobEnvelope;
import org.nexus.core.harness.contract.HarnessJobRequest;
import org.nexus.core.harness.contract.HarnessJobState;
import org.nexus.core.harness.contract.JobBudget;
import org.nexus.core.harness.contract.ProviderClass;
import org.nexus.core.harness.policy.InMemoryTacklePolicyStore;
import org.nexus.core.harness.policy.LocalTacklePolicyResolver;
import org.nexus.core.harness.policy.TackleModelBinding;
import org.h2.jdbcx.JdbcDataSource;

import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;

import static org.assertj.core.api.Assertions.assertThat;

class HarnessAdmissionServiceTest {

    private static final Instant FIXED_NOW = Instant.parse("2027-01-02T04:00:00Z");

    private InMemoryTacklePolicyStore policyStore;
    private InMemoryHarnessAdmissionStore admissionStore;
    private RunBudgetClock budgetClock;
    private HarnessAdmissionService service;

    @BeforeEach
    void setUp() {
        policyStore = new InMemoryTacklePolicyStore("iridium", "policy-v1");
        policyStore.addBinding(new TackleModelBinding(
                "b-eng-direct", "engineer", "direct-inference", "ollama-local", "qwen2.5-coder:32b",
                ProviderClass.REAL_PROVIDER, ExecutionMode.DIRECT_MODEL,
                true, false, true, 1, 50_000L, "policy-v1"));

        admissionStore = new InMemoryHarnessAdmissionStore();
        admissionStore.registerLease(new RoleLease(
                "lease-eng-1", "iridium", "engineer", "direct-inference", "engineer-holder",
                5, 2, FIXED_NOW.plusSeconds(3600), false));

        budgetClock = new RunBudgetClock(Clock.fixed(FIXED_NOW, ZoneOffset.UTC));
        service = new HarnessAdmissionService(
                policyStore,
                new LocalTacklePolicyResolver(policyStore),
                admissionStore,
                budgetClock
        );
    }

    @Test
    void clampsWallClockDeadlineToMinAndMaxBounds() {
        AdmissionOutcome tooShort = service.submit(request("job-short", "idem-short", 10L, 1, "p1"));
        assertThat(tooShort.httpStatus()).isEqualTo(202);
        assertThat(tooShort.envelope().effectiveBudget().maxDurationMs()).isEqualTo(RunBudgetClock.MIN_DURATION_MS);
        assertThat(tooShort.envelope().deadlineAt()).isEqualTo(FIXED_NOW.plusMillis(1_000L));

        AdmissionOutcome tooLong = service.submit(request("job-long", "idem-long", 99_999_999L, 1, "p2"));
        assertThat(tooLong.httpStatus()).isEqualTo(202);
        assertThat(tooLong.envelope().effectiveBudget().maxDurationMs()).isEqualTo(RunBudgetClock.MAX_DURATION_MS);
        assertThat(tooLong.envelope().deadlineAt()).isEqualTo(FIXED_NOW.plusMillis(7_200_000L));
    }

    @Test
    void deniesCapacityWith429WithoutDebitingLeaseOrSpawningWork() {
        // Fill concurrency cap (maxConcurrent = 2)
        assertThat(service.submit(request("job-c1", "idem-c1", 60_000L, 1, "p1")).httpStatus()).isEqualTo(202);
        assertThat(service.submit(request("job-c2", "idem-c2", 60_000L, 1, "p2")).httpStatus()).isEqualTo(202);
        assertThat(admissionStore.findLease("iridium", "lease-eng-1").orElseThrow().remainingUnits()).isEqualTo(3);

        // Third concurrent job -> 429 CAPACITY_DENIED, remainingUnits untouched (still 3)
        AdmissionOutcome denied = service.submit(request("job-c3", "idem-c3", 60_000L, 1, "p3"));
        assertThat(denied.httpStatus()).isEqualTo(429);
        assertThat(denied.reasonCode()).isEqualTo(HarnessAdmissionService.CODE_CAPACITY_DENIED);
        assertThat(denied.envelope()).isNull();
        assertThat(denied.receipt().outcomeState()).isEqualTo(HarnessJobState.DENIED);
        assertThat(denied.receipt().leaseUnitsDebited()).isZero();
        assertThat(admissionStore.findLease("iridium", "lease-eng-1").orElseThrow().remainingUnits()).isEqualTo(3);
        assertThat(service.getJob("job-c3")).isEmpty();

        // Complete both active jobs, then request more lease units than remaining (remaining=3, ask=4)
        service.complete("job-c1", "done");
        service.complete("job-c2", "done");
        AdmissionOutcome unitDenied = service.submit(request("job-c4", "idem-c4", 60_000L, 4, "p4"));
        assertThat(unitDenied.httpStatus()).isEqualTo(429);
        assertThat(unitDenied.reasonCode()).isEqualTo(HarnessAdmissionService.CODE_CAPACITY_DENIED);
        assertThat(admissionStore.findLease("iridium", "lease-eng-1").orElseThrow().remainingUnits()).isEqualTo(3);
    }

    @Test
    void idempotentReconciliationNeverDuplicatesExecutionOrResetsTerminalJob() {
        HarnessJobRequest req = request("job-idem-1", "idem-key-1", 30_000L, 1, "same-payload");
        AdmissionOutcome first = service.submit(req);
        assertThat(first.httpStatus()).isEqualTo(202);
        assertThat(first.envelope().reconciled()).isFalse();
        assertThat(first.envelope().attemptCount()).isEqualTo(1);
        assertThat(admissionStore.findLease("iridium", "lease-eng-1").orElseThrow().remainingUnits()).isEqualTo(4);

        // Duplicate while active -> reconciled (200), no extra debit, attemptCount stays 1
        AdmissionOutcome replayActive = service.submit(req);
        assertThat(replayActive.httpStatus()).isEqualTo(200);
        assertThat(replayActive.envelope().reconciled()).isTrue();
        assertThat(replayActive.envelope().state()).isEqualTo(HarnessJobState.ACCEPTED);
        assertThat(replayActive.envelope().attemptCount()).isEqualTo(1);
        assertThat(admissionStore.findLease("iridium", "lease-eng-1").orElseThrow().remainingUnits()).isEqualTo(4);

        // Complete the job, then replay again -> stays COMPLETED (never reset to ACCEPTED/RUNNING!)
        service.markRunning("job-idem-1");
        service.complete("job-idem-1", "ok");

        AdmissionOutcome replayTerminal = service.submit(req);
        assertThat(replayTerminal.httpStatus()).isEqualTo(200);
        assertThat(replayTerminal.envelope().reconciled()).isTrue();
        assertThat(replayTerminal.envelope().state()).isEqualTo(HarnessJobState.COMPLETED);
        assertThat(replayTerminal.envelope().attemptCount()).isEqualTo(1);
        assertThat(admissionStore.findLease("iridium", "lease-eng-1").orElseThrow().remainingUnits()).isEqualTo(4);

        // Same idempotency key with DIFFERENT input digest -> 409 CONFLICT
        HarnessJobRequest conflicting = request("job-idem-other", "idem-key-1", 30_000L, 1, "different-payload");
        AdmissionOutcome conflict = service.submit(conflicting);
        assertThat(conflict.httpStatus()).isEqualTo(409);
        assertThat(conflict.reasonCode()).isEqualTo(HarnessAdmissionService.CODE_IDEMPOTENCY_CONFLICT);
        assertThat(admissionStore.findLease("iridium", "lease-eng-1").orElseThrow().remainingUnits()).isEqualTo(4);
    }

    @Test
    void concurrentDuplicateRaceProducesExactlyOneReservationAndOneDebit() throws Exception {
        HarnessJobRequest req = request("job-race-1", "idem-race-1", 30_000L, 1, "race-payload");
        ExecutorService pool = Executors.newFixedThreadPool(4);
        try {
            List<Callable<AdmissionOutcome>> tasks = new ArrayList<>();
            for (int i = 0; i < 8; i++) {
                tasks.add(() -> service.submit(req));
            }
            List<Future<AdmissionOutcome>> futures = pool.invokeAll(tasks);
            long admittedCount = 0;
            long reconciledCount = 0;
            for (Future<AdmissionOutcome> f : futures) {
                AdmissionOutcome outcome = f.get();
                if (outcome.httpStatus() == 202) {
                    admittedCount++;
                } else if (outcome.httpStatus() == 200) {
                    reconciledCount++;
                }
            }
            assertThat(admittedCount).isEqualTo(1);
            assertThat(reconciledCount).isEqualTo(7);
            assertThat(admissionStore.findLease("iridium", "lease-eng-1").orElseThrow().remainingUnits()).isEqualTo(4);
        } finally {
            pool.shutdownNow();
        }
    }

    @Test
    void interruptTimeoutAndIndeterminatePreserveTerminalImmutability() {
        service.submit(request("job-int", "idem-int", 30_000L, 1, "p-int"));
        service.markRunning("job-int");
        HarnessJobEnvelope cancelled = service.interrupt("job-int", "operator stop").orElseThrow();
        assertThat(cancelled.state()).isEqualTo(HarnessJobState.CANCELLED);

        // Attempt to complete after cancel -> remains CANCELLED
        HarnessJobEnvelope stillCancelled = service.complete("job-int", "late result").orElseThrow();
        assertThat(stillCancelled.state()).isEqualTo(HarnessJobState.CANCELLED);
        assertThat(service.getEvents("job-int", 0L)).hasSize(3);
        assertThat(service.getEvents("job-int", 1L)).hasSize(2);

        service.submit(request("job-to", "idem-to", 30_000L, 1, "p-to"));
        assertThat(service.markTimedOut("job-to").orElseThrow().state()).isEqualTo(HarnessJobState.TIMED_OUT);

        service.submit(request("job-ind", "idem-ind", 30_000L, 1, "p-ind"));
        assertThat(service.markIndeterminate("job-ind", "restart before ack").orElseThrow().state())
                .isEqualTo(HarnessJobState.INDETERMINATE);
        // Replay on indeterminate job returns INDETERMINATE without auto-retrying
        AdmissionOutcome replayInd = service.submit(request("job-ind", "idem-ind", 30_000L, 1, "p-ind"));
        assertThat(replayInd.httpStatus()).isEqualTo(200);
        assertThat(replayInd.envelope().state()).isEqualTo(HarnessJobState.INDETERMINATE);
    }

    @Test
    void revokedAndExpiredLeasesAreRejectedWith403AndZeroDebit() {
        admissionStore.registerLease(new RoleLease(
                "lease-revoked", "iridium", "engineer", "direct-inference", "engineer-holder",
                5, 2, FIXED_NOW.plusSeconds(3600), true));
        HarnessJobRequest revokedReq = new HarnessJobRequest(
                ContractVersion.CURRENT, "job-rev", "idem-rev", "iridium", "engineer-holder",
                "engineer", "direct-inference", "lease-revoked", ExecutionMode.DIRECT_MODEL,
                null, CanonicalInputDigest.sha256("rev"), null,
                new JobBudget(30_000L, 2048, 50_000L, 1), Map.of());
        AdmissionOutcome revOutcome = service.submit(revokedReq);
        assertThat(revOutcome.httpStatus()).isEqualTo(403);
        assertThat(revOutcome.receipt().reasonCode()).isEqualTo(HarnessAdmissionService.CODE_LEASE_REVOKED);

        admissionStore.registerLease(new RoleLease(
                "lease-expired", "iridium", "engineer", "direct-inference", "engineer-holder",
                5, 2, FIXED_NOW.minusSeconds(1), false));
        HarnessJobRequest expReq = new HarnessJobRequest(
                ContractVersion.CURRENT, "job-exp", "idem-exp", "iridium", "engineer-holder",
                "engineer", "direct-inference", "lease-expired", ExecutionMode.DIRECT_MODEL,
                null, CanonicalInputDigest.sha256("exp"), null,
                new JobBudget(30_000L, 2048, 50_000L, 1), Map.of());
        AdmissionOutcome expOutcome = service.submit(expReq);
        assertThat(expOutcome.httpStatus()).isEqualTo(403);
        assertThat(expOutcome.receipt().reasonCode()).isEqualTo(HarnessAdmissionService.CODE_LEASE_EXPIRED);
    }

    @Test
    void jdbcAdmissionStoreSupportsAtomicReservationReconciliationAndIsolation() {
        JdbcDataSource ds = new JdbcDataSource();
        ds.setURL("jdbc:h2:mem:harness_test;DB_CLOSE_DELAY=-1");
        ds.setUser("sa");
        JdbcHarnessAdmissionStore jdbcStore = new JdbcHarnessAdmissionStore(ds);
        jdbcStore.initializeSchema();

        jdbcStore.registerLease(new RoleLease(
                "lease-jdbc-1", "iridium", "engineer", "direct-inference", "engineer-holder",
                2, 1, FIXED_NOW.plusSeconds(3600), false));

        HarnessAdmissionService jdbcService = new HarnessAdmissionService(
                policyStore,
                new LocalTacklePolicyResolver(policyStore),
                jdbcStore,
                budgetClock
        );

        HarnessJobRequest req = new HarnessJobRequest(
                ContractVersion.CURRENT, "job-jdbc-1", "idem-jdbc-1", "iridium", "engineer-holder",
                "engineer", "direct-inference", "lease-jdbc-1", ExecutionMode.DIRECT_MODEL,
                "ctx:jdbc", CanonicalInputDigest.sha256("jdbc-payload"), null,
                new JobBudget(20_000L, 2048, 50_000L, 1), Map.of());

        AdmissionOutcome first = jdbcService.submit(req);
        assertThat(first.httpStatus()).isEqualTo(202);
        assertThat(jdbcStore.findLease("iridium", "lease-jdbc-1").orElseThrow().remainingUnits()).isEqualTo(1);

        // Idempotent replay
        AdmissionOutcome replay = jdbcService.submit(req);
        assertThat(replay.httpStatus()).isEqualTo(200);
        assertThat(replay.envelope().reconciled()).isTrue();
        assertThat(jdbcStore.findLease("iridium", "lease-jdbc-1").orElseThrow().remainingUnits()).isEqualTo(1);

        // Foreign installation cannot read iridium's job or receipts
        assertThat(jdbcStore.findByJobId("titanium", "job-jdbc-1")).isEmpty();
        assertThat(jdbcStore.listReceipts("titanium", "job-jdbc-1")).isEmpty();

        // Interrupt transitions to CANCELLED and persists event + receipt
        HarnessJobEnvelope interrupted = jdbcService.interrupt("job-jdbc-1", "jdbc stop").orElseThrow();
        assertThat(interrupted.state()).isEqualTo(HarnessJobState.CANCELLED);
        assertThat(jdbcService.getEvents("job-jdbc-1", 0L)).hasSize(2);
        assertThat(jdbcService.getReceipts("job-jdbc-1")).hasSize(3);
    }

    private static HarnessJobRequest request(
            String jobId,
            String idempotencyKey,
            long durationMs,
            int leaseUnits,
            String payload
    ) {
        return new HarnessJobRequest(
                ContractVersion.CURRENT,
                jobId,
                idempotencyKey,
                "iridium",
                "engineer-holder",
                "engineer",
                "direct-inference",
                "lease-eng-1",
                ExecutionMode.DIRECT_MODEL,
                "ctx:jh03",
                CanonicalInputDigest.sha256(payload),
                null,
                new JobBudget(durationMs, 2048, 50_000L, leaseUnits),
                Map.of()
        );
    }
}
