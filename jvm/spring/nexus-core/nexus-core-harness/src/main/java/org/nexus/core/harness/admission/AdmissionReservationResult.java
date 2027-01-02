package org.nexus.core.harness.admission;

import org.nexus.core.harness.contract.HarnessJobEnvelope;

import java.util.Objects;

/**
 * Atomic outcome returned by {@link HarnessAdmissionStore#atomicReserve}.
 */
public record AdmissionReservationResult(
        Status status,
        HarnessJobEnvelope envelope,
        String detail
) {
    public enum Status {
        RESERVED,
        RECONCILED,
        CONFLICT,
        CAPACITY_DENIED,
        LEASE_INVALID
    }

    public AdmissionReservationResult {
        Objects.requireNonNull(status, "status is required");
        detail = detail == null ? "" : detail;
    }

    public static AdmissionReservationResult reserved(HarnessJobEnvelope envelope) {
        return new AdmissionReservationResult(Status.RESERVED, envelope, "Reserved atomically");
    }

    public static AdmissionReservationResult reconciled(HarnessJobEnvelope existing) {
        return new AdmissionReservationResult(
                Status.RECONCILED, existing.asReconciled(), "Reconciled existing job without duplicate execution");
    }

    public static AdmissionReservationResult conflict(String detail) {
        return new AdmissionReservationResult(Status.CONFLICT, null, detail);
    }

    public static AdmissionReservationResult capacityDenied(String detail) {
        return new AdmissionReservationResult(Status.CAPACITY_DENIED, null, detail);
    }

    public static AdmissionReservationResult leaseInvalid(String detail) {
        return new AdmissionReservationResult(Status.LEASE_INVALID, null, detail);
    }
}
