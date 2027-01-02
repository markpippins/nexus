package org.nexus.core.harness.admission;

import org.nexus.core.harness.contract.HarnessEvidenceReceipt;
import org.nexus.core.harness.contract.HarnessJobEnvelope;
import org.nexus.core.harness.contract.HarnessJobState;
import org.nexus.core.harness.contract.HarnessStreamEvent;

import java.time.Instant;
import java.util.List;
import java.util.Optional;

/**
 * Storage port for atomic job admission, lease accounting, idempotent reconciliation,
 * and append-only evidence receipts and stream events (JH-03).
 *
 * <p>All reads and reservations are scoped by {@code issuer} so one installation
 * can never read or mutate another installation's jobs or receipts.
 */
public interface HarnessAdmissionStore {

    void registerLease(RoleLease lease);

    Optional<RoleLease> findLease(String issuer, String leaseId);

    Optional<HarnessJobEnvelope> findByJobId(String issuer, String jobId);

    Optional<HarnessJobEnvelope> findByIdempotencyKey(String issuer, String idempotencyKey);

    List<HarnessJobEnvelope> listJobs(String issuer);

    List<HarnessStreamEvent> listEvents(String issuer, String jobId, long afterSequence);

    List<HarnessEvidenceReceipt> listReceipts(String issuer, String jobId);

    /**
     * Atomically checks idempotency, validates lease capacity &amp; remaining units,
     * debits lease units, persists the envelope, and appends the initial receipt and event.
     */
    AdmissionReservationResult atomicReserve(
            HarnessJobEnvelope candidate,
            String requester,
            RunBudgetClock clock,
            HarnessEvidenceReceipt admittedReceipt
    );

    /**
     * Single-writer state transition. Terminal states are immutable and never transition.
     */
    Optional<HarnessJobEnvelope> transitionState(
            String issuer,
            String jobId,
            HarnessJobState nextState,
            String eventType,
            String reasonCode,
            String reasonDetail,
            Instant now,
            String receiptId
    );

    void appendReceipt(HarnessEvidenceReceipt receipt);
}
