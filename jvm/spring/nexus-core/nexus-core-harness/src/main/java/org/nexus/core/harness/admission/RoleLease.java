package org.nexus.core.harness.admission;

import org.nexus.core.harness.contract.HarnessJobEnvelope;

import java.time.Instant;
import java.util.Objects;

/**
 * Scoped role lease authorizing bounded job admission on a single installation (JH-03).
 * Lease units are kept distinct from provider tokens, wall time, and cost ceilings.
 */
public record RoleLease(
        String leaseId,
        String issuer,
        String role,
        String scope,
        String holder,
        int remainingUnits,
        int maxConcurrent,
        Instant expiresAt,
        boolean revoked
) {
    public RoleLease {
        Objects.requireNonNull(leaseId, "leaseId is required");
        Objects.requireNonNull(issuer, "issuer is required");
        Objects.requireNonNull(role, "role is required");
        Objects.requireNonNull(scope, "scope is required");
        Objects.requireNonNull(holder, "holder is required");
        Objects.requireNonNull(expiresAt, "expiresAt is required");
        if (remainingUnits < 0) {
            throw new IllegalArgumentException("remainingUnits must be non-negative");
        }
        if (maxConcurrent <= 0) {
            throw new IllegalArgumentException("maxConcurrent must be positive");
        }
    }

    /** Recheck the current grant after the admission lock, including any time spent waiting. */
    boolean authorizes(HarnessJobEnvelope job, String requester, Instant now) {
        return !revoked && now.isBefore(expiresAt) && now.isBefore(job.deadlineAt())
                && issuer.equals(job.issuer()) && issuer.equals(job.actingInstance())
                && leaseId.equals(job.leaseId()) && holder.equals(requester)
                && role.equals(job.role()) && scope.equals(job.scope());
    }

    public RoleLease debit(int units) {
        if (units <= 0 || units > remainingUnits) {
            throw new IllegalArgumentException("Cannot debit " + units + " from " + remainingUnits);
        }
        return new RoleLease(
                leaseId,
                issuer,
                role,
                scope,
                holder,
                remainingUnits - units,
                maxConcurrent,
                expiresAt,
                revoked
        );
    }

    public RoleLease withRevoked(boolean nextRevoked) {
        return new RoleLease(
                leaseId,
                issuer,
                role,
                scope,
                holder,
                remainingUnits,
                maxConcurrent,
                expiresAt,
                nextRevoked
        );
    }
}
