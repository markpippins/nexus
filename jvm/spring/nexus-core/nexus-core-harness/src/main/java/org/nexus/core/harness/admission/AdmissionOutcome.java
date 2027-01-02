package org.nexus.core.harness.admission;

import org.nexus.core.harness.contract.HarnessEvidenceReceipt;
import org.nexus.core.harness.contract.HarnessJobEnvelope;

import java.util.Objects;

/**
 * Service-layer outcome of a job submission request (JH-03).
 */
public record AdmissionOutcome(
        int httpStatus,
        String reasonCode,
        String message,
        HarnessJobEnvelope envelope,
        HarnessEvidenceReceipt receipt
) {
    public AdmissionOutcome {
        Objects.requireNonNull(reasonCode, "reasonCode is required");
        Objects.requireNonNull(message, "message is required");
        Objects.requireNonNull(receipt, "receipt is required");
    }

    public boolean isAdmittedOrReconciled() {
        return httpStatus == 202 || httpStatus == 200;
    }
}
