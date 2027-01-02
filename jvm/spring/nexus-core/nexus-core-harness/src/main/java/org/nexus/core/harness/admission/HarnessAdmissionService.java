package org.nexus.core.harness.admission;

import org.nexus.core.harness.contract.ContractVersion;
import org.nexus.core.harness.contract.HarnessEvidenceReceipt;
import org.nexus.core.harness.contract.HarnessJobEnvelope;
import org.nexus.core.harness.contract.HarnessJobRequest;
import org.nexus.core.harness.contract.HarnessJobState;
import org.nexus.core.harness.contract.HarnessStreamEvent;
import org.nexus.core.harness.contract.JobBudget;
import org.nexus.core.harness.policy.LocalTacklePolicyResolver;
import org.nexus.core.harness.policy.PolicyDecision;
import org.nexus.core.harness.policy.TackleModelBinding;
import org.nexus.core.harness.policy.TacklePolicyPort;
import org.springframework.stereotype.Service;

import java.time.Instant;
import java.util.List;
import java.util.Objects;
import java.util.Optional;
import java.util.UUID;

/**
 * Atomic admission, metering, and idempotent reconciliation service (JH-03).
 *
 * <p>Enforces:
 * <ul>
 *   <li>Local Tackle policy verification (JH-02) prior to any reservation or debit</li>
 *   <li>Clamped single-run wall-clock deadline ({@code [1_000 ms, 7_200_000 ms]})</li>
 *   <li>Scoped role lease validation (issuer, role, scope, holder, expiry, revocation)</li>
 *   <li>Atomic concurrency &amp; lease-unit reservation mapping denials to {@code 429 CAPACITY_DENIED}</li>
 *   <li>Idempotent reconciliation by {@code idempotencyKey}/{@code jobId} without duplicate execution
 *       or resetting terminal jobs</li>
 *   <li>Immutable {@link HarnessEvidenceReceipt} recording for every outcome</li>
 * </ul>
 */
@Service
public class HarnessAdmissionService {

    public static final String CODE_ADMITTED = "ADMITTED";
    public static final String CODE_RECONCILED = "RECONCILED";
    public static final String CODE_ADMISSION_DENIED = "ADMISSION_DENIED";
    public static final String CODE_CAPACITY_DENIED = "CAPACITY_DENIED";
    public static final String CODE_IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT";
    public static final String CODE_LEASE_REVOKED = "LEASE_REVOKED";
    public static final String CODE_LEASE_EXPIRED = "LEASE_EXPIRED";
    public static final String CODE_LEASE_MISMATCH = "LEASE_MISMATCH";
    public static final String CODE_INTERRUPTED = "INTERRUPTED";
    public static final String CODE_TIMED_OUT = "TIMED_OUT";
    public static final String CODE_INDETERMINATE = "INDETERMINATE";
    public static final String CODE_COMPLETED = "COMPLETED";

    private final TacklePolicyPort policyPort;
    private final LocalTacklePolicyResolver policyResolver;
    private final HarnessAdmissionStore store;
    private final RunBudgetClock clock;

    public HarnessAdmissionService(
            TacklePolicyPort policyPort,
            LocalTacklePolicyResolver policyResolver,
            HarnessAdmissionStore store,
            RunBudgetClock clock
    ) {
        this.policyPort = Objects.requireNonNull(policyPort, "policyPort is required");
        this.policyResolver = Objects.requireNonNull(policyResolver, "policyResolver is required");
        this.store = Objects.requireNonNull(store, "store is required");
        this.clock = Objects.requireNonNull(clock, "clock is required");
    }

    public String localInstanceId() {
        return policyPort.localInstanceId();
    }

    /**
     * Submits a portable job request through policy verification, lease validation,
     * and atomic admission or idempotent reconciliation.
     */
    public AdmissionOutcome submit(HarnessJobRequest request) {
        Objects.requireNonNull(request, "request is required");
        Instant now = clock.now();
        String actingInstance = policyPort.localInstanceId();

        // 1. Policy resolution (JH-02) — zero side effects, zero debits.
        PolicyDecision decision = policyResolver.resolve(request);
        if (!decision.allowed()) {
            int status = LocalTacklePolicyResolver.CODE_UNSUPPORTED_VERSION.equals(decision.reasonCode())
                    ? 400
                    : 403;
            HarnessEvidenceReceipt denialReceipt = new HarnessEvidenceReceipt(
                    nextReceiptId(),
                    ContractVersion.isSupported(request.contractVersion())
                            ? request.contractVersion()
                            : ContractVersion.CURRENT,
                    request.jobId(),
                    request.idempotencyKey(),
                    request.issuer(),
                    actingInstance,
                    request.role(),
                    request.scope(),
                    HarnessJobState.DENIED,
                    decision.reasonCode(),
                    decision.explanation(),
                    null,
                    null,
                    decision.policyRevision(),
                    request.inputDigest(),
                    0,
                    0L,
                    now
            );
            store.appendReceipt(denialReceipt);
            return new AdmissionOutcome(status, decision.reasonCode(), decision.explanation(), null, denialReceipt);
        }

        TackleModelBinding binding = decision.selectedBinding();

        // 2. Scoped role lease validation (issuer, role, scope, holder, expiry, revocation).
        Optional<RoleLease> leaseOpt = store.findLease(actingInstance, request.leaseId());
        String leaseFailureCode = validateLease(leaseOpt.orElse(null), request, actingInstance, now);
        if (leaseFailureCode != null) {
            String detail = "Scoped lease validation failed (" + leaseFailureCode + ") for lease '"
                    + request.leaseId() + "'";
            HarnessEvidenceReceipt denialReceipt = new HarnessEvidenceReceipt(
                    nextReceiptId(),
                    ContractVersion.CURRENT,
                    request.jobId(),
                    request.idempotencyKey(),
                    request.issuer(),
                    actingInstance,
                    request.role(),
                    request.scope(),
                    HarnessJobState.DENIED,
                    leaseFailureCode,
                    detail,
                    binding.providerClass(),
                    binding.modelId(),
                    decision.policyRevision(),
                    request.inputDigest(),
                    0,
                    0L,
                    now
            );
            store.appendReceipt(denialReceipt);
            return new AdmissionOutcome(403, CODE_ADMISSION_DENIED, detail, null, denialReceipt);
        }

        // 3. Clamp wall-clock deadline and construct candidate envelope + admission receipt.
        long clampedDurationMs = clock.clampDurationMs(request.budget().maxDurationMs());
        JobBudget effectiveBudget = request.budget().withMaxDurationMs(clampedDurationMs);
        Instant deadlineAt = clock.computeDeadline(now, clampedDurationMs);

        HarnessJobEnvelope candidate = new HarnessJobEnvelope(
                ContractVersion.CURRENT,
                request.jobId(),
                request.idempotencyKey(),
                request.issuer(),
                actingInstance,
                request.role(),
                request.scope(),
                request.leaseId(),
                request.mode(),
                HarnessJobState.ACCEPTED,
                binding.modelId(),
                binding.providerId(),
                binding.providerClass(),
                decision.policyRevision(),
                request.inputDigest(),
                effectiveBudget,
                now,
                now,
                deadlineAt,
                1,
                null,
                false
        );

        HarnessEvidenceReceipt admittedReceipt = new HarnessEvidenceReceipt(
                nextReceiptId(),
                ContractVersion.CURRENT,
                candidate.jobId(),
                candidate.idempotencyKey(),
                candidate.issuer(),
                actingInstance,
                candidate.role(),
                candidate.scope(),
                HarnessJobState.ACCEPTED,
                CODE_ADMITTED,
                "Atomically admitted with clamped deadline " + clampedDurationMs + "ms",
                binding.providerClass(),
                binding.modelId(),
                decision.policyRevision(),
                candidate.inputDigest(),
                effectiveBudget.maxLeaseUnits(),
                0L,
                now
        );

        // 4. Atomic reservation or idempotent reconciliation.
        AdmissionReservationResult res = store.atomicReserve(
                candidate,
                effectiveBudget.maxLeaseUnits(),
                now,
                admittedReceipt
        );

        return switch (res.status()) {
            case RESERVED -> new AdmissionOutcome(
                    202, CODE_ADMITTED, "Job admitted", res.envelope(), admittedReceipt);
            case RECONCILED -> {
                HarnessJobEnvelope existing = res.envelope();
                HarnessEvidenceReceipt reconReceipt = new HarnessEvidenceReceipt(
                        nextReceiptId(),
                        ContractVersion.CURRENT,
                        existing.jobId(),
                        existing.idempotencyKey(),
                        existing.issuer(),
                        actingInstance,
                        existing.role(),
                        existing.scope(),
                        existing.state(),
                        CODE_RECONCILED,
                        "Idempotent replay reconciled without duplicate execution",
                        existing.providerClass(),
                        existing.resolvedModelId(),
                        existing.policyRevision(),
                        existing.inputDigest(),
                        0,
                        0L,
                        now
                );
                store.appendReceipt(reconReceipt);
                yield new AdmissionOutcome(
                        200, CODE_RECONCILED, "Reconciled existing job", existing, reconReceipt);
            }
            case CONFLICT -> {
                HarnessEvidenceReceipt conflictReceipt = new HarnessEvidenceReceipt(
                        nextReceiptId(),
                        ContractVersion.CURRENT,
                        request.jobId(),
                        request.idempotencyKey(),
                        request.issuer(),
                        actingInstance,
                        request.role(),
                        request.scope(),
                        HarnessJobState.DENIED,
                        CODE_IDEMPOTENCY_CONFLICT,
                        res.detail(),
                        binding.providerClass(),
                        binding.modelId(),
                        decision.policyRevision(),
                        request.inputDigest(),
                        0,
                        0L,
                        now
                );
                store.appendReceipt(conflictReceipt);
                yield new AdmissionOutcome(
                        409, CODE_IDEMPOTENCY_CONFLICT, res.detail(), null, conflictReceipt);
            }
            case CAPACITY_DENIED -> {
                HarnessEvidenceReceipt capReceipt = new HarnessEvidenceReceipt(
                        nextReceiptId(),
                        ContractVersion.CURRENT,
                        request.jobId(),
                        request.idempotencyKey(),
                        request.issuer(),
                        actingInstance,
                        request.role(),
                        request.scope(),
                        HarnessJobState.DENIED,
                        CODE_CAPACITY_DENIED,
                        res.detail(),
                        binding.providerClass(),
                        binding.modelId(),
                        decision.policyRevision(),
                        request.inputDigest(),
                        0,
                        0L,
                        now
                );
                store.appendReceipt(capReceipt);
                yield new AdmissionOutcome(
                        429, CODE_CAPACITY_DENIED, res.detail(), null, capReceipt);
            }
            case LEASE_INVALID -> {
                HarnessEvidenceReceipt leaseReceipt = new HarnessEvidenceReceipt(
                        nextReceiptId(),
                        ContractVersion.CURRENT,
                        request.jobId(),
                        request.idempotencyKey(),
                        request.issuer(),
                        actingInstance,
                        request.role(),
                        request.scope(),
                        HarnessJobState.DENIED,
                        CODE_ADMISSION_DENIED,
                        res.detail(),
                        binding.providerClass(),
                        binding.modelId(),
                        decision.policyRevision(),
                        request.inputDigest(),
                        0,
                        0L,
                        now
                );
                store.appendReceipt(leaseReceipt);
                yield new AdmissionOutcome(
                        403, CODE_ADMISSION_DENIED, res.detail(), null, leaseReceipt);
            }
        };
    }

    public Optional<HarnessJobEnvelope> markRunning(String jobId) {
        return store.transitionState(
                localInstanceId(),
                jobId,
                HarnessJobState.RUNNING,
                "JOB_RUNNING",
                "RUNNING",
                "Job transitioned to RUNNING",
                clock.now(),
                nextReceiptId()
        );
    }

    public Optional<HarnessJobEnvelope> complete(String jobId, String detail) {
        return store.transitionState(
                localInstanceId(),
                jobId,
                HarnessJobState.COMPLETED,
                "JOB_COMPLETED",
                CODE_COMPLETED,
                detail == null || detail.isBlank() ? "Completed" : detail,
                clock.now(),
                nextReceiptId()
        );
    }

    public Optional<HarnessJobEnvelope> fail(String jobId, String reasonCode, String detail) {
        return store.transitionState(
                localInstanceId(),
                jobId,
                HarnessJobState.FAILED,
                "JOB_FAILED",
                reasonCode == null || reasonCode.isBlank() ? "FAILED" : reasonCode,
                detail == null || detail.isBlank() ? "Job failed" : detail,
                clock.now(),
                nextReceiptId()
        );
    }

    public Optional<HarnessJobEnvelope> interrupt(String jobId, String reason) {
        String detail = (reason == null || reason.isBlank()) ? "Interrupted by caller" : reason;
        return store.transitionState(
                localInstanceId(),
                jobId,
                HarnessJobState.CANCELLED,
                "JOB_INTERRUPTED",
                CODE_INTERRUPTED,
                detail,
                clock.now(),
                nextReceiptId()
        );
    }

    public Optional<HarnessJobEnvelope> markTimedOut(String jobId) {
        return store.transitionState(
                localInstanceId(),
                jobId,
                HarnessJobState.TIMED_OUT,
                "JOB_TIMED_OUT",
                CODE_TIMED_OUT,
                "Job exceeded clamped wall-clock deadline",
                clock.now(),
                nextReceiptId()
        );
    }

    public Optional<HarnessJobEnvelope> markIndeterminate(String jobId, String detail) {
        return store.transitionState(
                localInstanceId(),
                jobId,
                HarnessJobState.INDETERMINATE,
                "JOB_INDETERMINATE",
                CODE_INDETERMINATE,
                detail == null || detail.isBlank()
                        ? "Ambiguous outcome after restart; automatic retry withheld"
                        : detail,
                clock.now(),
                nextReceiptId()
        );
    }

    public Optional<HarnessJobEnvelope> getJob(String jobId) {
        return store.findByJobId(localInstanceId(), jobId);
    }

    public List<HarnessJobEnvelope> listJobs() {
        return store.listJobs(localInstanceId());
    }

    public List<HarnessStreamEvent> getEvents(String jobId, long afterSequence) {
        return store.listEvents(localInstanceId(), jobId, afterSequence);
    }

    public List<HarnessEvidenceReceipt> getReceipts(String jobId) {
        return store.listReceipts(localInstanceId(), jobId);
    }

    private static String validateLease(
            RoleLease lease,
            HarnessJobRequest request,
            String actingInstance,
            Instant now
    ) {
        if (lease == null) {
            return CODE_LEASE_MISMATCH;
        }
        if (lease.revoked()) {
            return CODE_LEASE_REVOKED;
        }
        if (!now.isBefore(lease.expiresAt())) {
            return CODE_LEASE_EXPIRED;
        }
        if (!lease.issuer().equals(actingInstance)
                || !lease.role().equals(request.role())
                || !lease.scope().equals(request.scope())
                || !lease.holder().equals(request.requester())) {
            return CODE_LEASE_MISMATCH;
        }
        return null;
    }

    private static String nextReceiptId() {
        return "rcpt-" + UUID.randomUUID();
    }
}
