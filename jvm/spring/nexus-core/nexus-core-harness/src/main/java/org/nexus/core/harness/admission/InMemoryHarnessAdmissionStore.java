package org.nexus.core.harness.admission;

import org.nexus.core.harness.contract.ContractVersion;
import org.nexus.core.harness.contract.HarnessEvidenceReceipt;
import org.nexus.core.harness.contract.HarnessJobEnvelope;
import org.nexus.core.harness.contract.HarnessJobState;
import org.nexus.core.harness.contract.HarnessStreamEvent;

import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.concurrent.locks.ReentrantLock;

/**
 * Thread-safe, installation-scoped in-memory implementation of {@link HarnessAdmissionStore} (JH-03).
 */
public class InMemoryHarnessAdmissionStore implements HarnessAdmissionStore {

    private final ReentrantLock lock = new ReentrantLock();
    private final Map<String, RoleLease> leases = new HashMap<>();
    private final Map<String, HarnessJobEnvelope> jobsByScopedId = new HashMap<>();
    private final Map<String, String> scopedIdByIdempotencyKey = new HashMap<>();
    private final Map<String, List<HarnessStreamEvent>> eventsByScopedId = new HashMap<>();
    private final Map<String, List<HarnessEvidenceReceipt>> receiptsByScopedId = new HashMap<>();

    @Override
    public void registerLease(RoleLease lease) {
        Objects.requireNonNull(lease, "lease is required");
        lock.lock();
        try {
            leases.put(scopeKey(lease.issuer(), lease.leaseId()), lease);
        } finally {
            lock.unlock();
        }
    }

    @Override
    public Optional<RoleLease> findLease(String issuer, String leaseId) {
        lock.lock();
        try {
            return Optional.ofNullable(leases.get(scopeKey(issuer, leaseId)));
        } finally {
            lock.unlock();
        }
    }

    @Override
    public Optional<HarnessJobEnvelope> findByJobId(String issuer, String jobId) {
        lock.lock();
        try {
            return Optional.ofNullable(jobsByScopedId.get(scopeKey(issuer, jobId)));
        } finally {
            lock.unlock();
        }
    }

    @Override
    public Optional<HarnessJobEnvelope> findByIdempotencyKey(String issuer, String idempotencyKey) {
        lock.lock();
        try {
            String scopedJobKey = scopedIdByIdempotencyKey.get(scopeKey(issuer, idempotencyKey));
            if (scopedJobKey == null) {
                return Optional.empty();
            }
            return Optional.ofNullable(jobsByScopedId.get(scopedJobKey));
        } finally {
            lock.unlock();
        }
    }

    @Override
    public List<HarnessJobEnvelope> listJobs(String issuer) {
        lock.lock();
        try {
            List<HarnessJobEnvelope> result = new ArrayList<>();
            for (HarnessJobEnvelope env : jobsByScopedId.values()) {
                if (env.issuer().equals(issuer)) {
                    result.add(env);
                }
            }
            result.sort(Comparator.comparing(HarnessJobEnvelope::createdAt));
            return List.copyOf(result);
        } finally {
            lock.unlock();
        }
    }

    @Override
    public List<HarnessStreamEvent> listEvents(String issuer, String jobId, long afterSequence) {
        lock.lock();
        try {
            List<HarnessStreamEvent> all = eventsByScopedId.get(scopeKey(issuer, jobId));
            if (all == null || all.isEmpty()) {
                return List.of();
            }
            List<HarnessStreamEvent> filtered = new ArrayList<>();
            for (HarnessStreamEvent event : all) {
                if (event.sequence() > afterSequence) {
                    filtered.add(event);
                }
            }
            return List.copyOf(filtered);
        } finally {
            lock.unlock();
        }
    }

    @Override
    public List<HarnessEvidenceReceipt> listReceipts(String issuer, String jobId) {
        lock.lock();
        try {
            List<HarnessEvidenceReceipt> all = receiptsByScopedId.get(scopeKey(issuer, jobId));
            return all == null ? List.of() : List.copyOf(all);
        } finally {
            lock.unlock();
        }
    }

    @Override
    public AdmissionReservationResult atomicReserve(
            HarnessJobEnvelope candidate,
            String requester,
            RunBudgetClock clock,
            HarnessEvidenceReceipt admittedReceipt
    ) {
        Objects.requireNonNull(candidate, "candidate is required");
        Objects.requireNonNull(clock, "clock is required");
        Objects.requireNonNull(admittedReceipt, "admittedReceipt is required");

        lock.lock();
        try {
            String issuer = candidate.issuer();
            String scopedJobKey = scopeKey(issuer, candidate.jobId());
            String scopedIdemKey = scopeKey(issuer, candidate.idempotencyKey());

            String leaseKey = scopeKey(issuer, candidate.leaseId());
            RoleLease lease = leases.get(leaseKey);
            Instant now = clock.now();
            if (lease == null || !lease.authorizes(candidate, requester, now)) {
                return AdmissionReservationResult.leaseInvalid(
                        "Scoped role lease '" + candidate.leaseId() + "' no longer authorizes this job");
            }

            // 1. Check existing by idempotencyKey or jobId within the same installation.
            String existingScopedKey = scopedIdByIdempotencyKey.get(scopedIdemKey);
            HarnessJobEnvelope existing = existingScopedKey != null
                    ? jobsByScopedId.get(existingScopedKey)
                    : jobsByScopedId.get(scopedJobKey);

            if (existing != null) {
                if (!existing.inputDigest().equals(candidate.inputDigest())) {
                    return AdmissionReservationResult.conflict(
                            "Idempotency key '" + candidate.idempotencyKey()
                                    + "' already bound to a different input digest");
                }
                return AdmissionReservationResult.reconciled(existing);
            }

            // 2. Atomically validate lease remaining units and active concurrency.
            int unitsToDebit = candidate.effectiveBudget().maxLeaseUnits();

            long activeForLease = countActiveJobsForLease(issuer, candidate.leaseId());
            if (activeForLease >= lease.maxConcurrent()) {
                return AdmissionReservationResult.capacityDenied(
                        "Concurrency limit (" + lease.maxConcurrent()
                                + ") reached for lease '" + candidate.leaseId() + "'");
            }

            if (lease.remainingUnits() < unitsToDebit) {
                return AdmissionReservationResult.capacityDenied(
                        "Insufficient lease units: remaining=" + lease.remainingUnits()
                                + ", required=" + unitsToDebit);
            }

            // 3. Commit lease debit, job envelope, initial receipt, and sequence-1 event atomically.
            leases.put(leaseKey, lease.debit(unitsToDebit));
            jobsByScopedId.put(scopedJobKey, candidate);
            scopedIdByIdempotencyKey.put(scopedIdemKey, scopedJobKey);

            receiptsByScopedId
                    .computeIfAbsent(scopedJobKey, k -> new ArrayList<>())
                    .add(admittedReceipt);

            HarnessStreamEvent acceptedEvent = new HarnessStreamEvent(
                    ContractVersion.CURRENT,
                    candidate.jobId(),
                    1L,
                    "JOB_ACCEPTED",
                    HarnessJobState.ACCEPTED,
                    "Admitted under policy revision " + candidate.policyRevision(),
                    now
            );
            eventsByScopedId
                    .computeIfAbsent(scopedJobKey, k -> new ArrayList<>())
                    .add(acceptedEvent);

            return AdmissionReservationResult.reserved(candidate);
        } finally {
            lock.unlock();
        }
    }

    @Override
    public Optional<HarnessJobEnvelope> transitionState(
            String issuer,
            String jobId,
            HarnessJobState nextState,
            String eventType,
            String reasonCode,
            String reasonDetail,
            Instant now,
            String receiptId
    ) {
        lock.lock();
        try {
            String scopedJobKey = scopeKey(issuer, jobId);
            HarnessJobEnvelope current = jobsByScopedId.get(scopedJobKey);
            if (current == null) {
                return Optional.empty();
            }
            // Terminal states are strictly immutable.
            if (current.state().isTerminal() || !current.state().canTransitionTo(nextState)) {
                return Optional.of(current);
            }

            HarnessJobEnvelope updated = current.withState(nextState, now, reasonDetail);
            jobsByScopedId.put(scopedJobKey, updated);

            List<HarnessStreamEvent> events = eventsByScopedId
                    .computeIfAbsent(scopedJobKey, k -> new ArrayList<>());
            long nextSeq = events.isEmpty() ? 1L : events.get(events.size() - 1).sequence() + 1L;
            events.add(new HarnessStreamEvent(
                    ContractVersion.CURRENT,
                    jobId,
                    nextSeq,
                    eventType,
                    nextState,
                    reasonDetail,
                    now
            ));

            long elapsedMs = Math.max(0L, Duration.between(current.createdAt(), now).toMillis());
            HarnessEvidenceReceipt receipt = new HarnessEvidenceReceipt(
                    receiptId,
                    ContractVersion.CURRENT,
                    current.jobId(),
                    current.idempotencyKey(),
                    current.issuer(),
                    current.actingInstance(),
                    current.role(),
                    current.scope(),
                    nextState,
                    reasonCode,
                    reasonDetail,
                    current.providerClass(),
                    current.resolvedModelId(),
                    current.policyRevision(),
                    current.inputDigest(),
                    0,
                    elapsedMs,
                    now
            );
            receiptsByScopedId
                    .computeIfAbsent(scopedJobKey, k -> new ArrayList<>())
                    .add(receipt);

            return Optional.of(updated);
        } finally {
            lock.unlock();
        }
    }

    @Override
    public void appendReceipt(HarnessEvidenceReceipt receipt) {
        Objects.requireNonNull(receipt, "receipt is required");
        lock.lock();
        try {
            String scopedJobKey = scopeKey(receipt.issuer(), receipt.jobId());
            receiptsByScopedId
                    .computeIfAbsent(scopedJobKey, k -> new ArrayList<>())
                    .add(receipt);
        } finally {
            lock.unlock();
        }
    }

    private long countActiveJobsForLease(String issuer, String leaseId) {
        long count = 0;
        for (HarnessJobEnvelope env : jobsByScopedId.values()) {
            if (env.issuer().equals(issuer)
                    && env.leaseId().equals(leaseId)
                    && env.state().isActive()) {
                count++;
            }
        }
        return count;
    }

    private static String scopeKey(String issuer, String key) {
        return issuer + "::" + key;
    }
}
