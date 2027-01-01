package org.nexus.solscript.commit;

import org.nexus.solscript.dispatch.DispatchEdgeVocabulary;

import java.time.Instant;
import java.util.List;

/**
 * Immutable models for GS-07 governed offline JVM dispatch commit and durable receipt recovery.
 */
public final class GovernedDispatchModels {

    private GovernedDispatchModels() {}

    public enum CommitOutcome {
        COMMITTED,
        REPLAYED,
        CONFLICT_IDEMPOTENCY_KEY,
        REFUSED_AUTHORITY,
        REFUSED_STALE_REVISION,
        REFUSED_POLICY,
        REFUSED_GUARD,
        REFUSED_INVALID_STATE,
        UNAVAILABLE
    }

    public record DispatchPolicyConfig(
        String policyVersion,
        boolean requireApprovedStatus,
        boolean requireNonEmptyIntent,
        boolean allowOrdinaryCancelledClear
    ) {
        public String policyDigest() {
            return DispatchEdgeVocabulary.sha256Hex(
                "version=" + policyVersion
                + "|approved=" + requireApprovedStatus
                + "|nonEmptyIntent=" + requireNonEmptyIntent
                + "|ordinaryCancelledClear=" + allowOrdinaryCancelledClear
            );
        }
    }

    public record AuthorityGrant(
        String grantId,
        String role,
        String scope,
        Instant issuedAt,
        Instant expiresAt,
        boolean revoked
    ) {
        public boolean isCurrentAt(Instant at) {
            return grantId != null && !grantId.isBlank()
                && role != null && !role.isBlank()
                && scope != null && !scope.isBlank()
                && !revoked
                && expiresAt != null
                && at != null
                && expiresAt.isAfter(at);
        }
    }

    public record GovernedDispatchRequest(
        String idempotencyKey,
        String workRequestId,
        String expectedRevision,
        AuthorityGrant authority,
        Instant validAt,
        Instant recordedCutoff
    ) {}

    public record GovernedDispatchReceipt(
        CommitOutcome outcome,
        int httpStatus,
        String receiptId,
        String idempotencyKey,
        String authorityFingerprint,
        String workRequestId,
        String previousStatus,
        String newStatus,
        String subjectRevision,
        String policyVersion,
        String policyDigest,
        String explanationDigest,
        boolean replayed,
        List<String> reasons,
        Instant committedAt
    ) {}
}
