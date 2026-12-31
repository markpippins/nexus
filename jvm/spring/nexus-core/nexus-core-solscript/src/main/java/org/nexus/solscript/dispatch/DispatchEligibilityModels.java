package org.nexus.solscript.dispatch;

import java.time.Instant;
import java.util.List;

/**
 * Immutable data structures for GS-05 WorkRequest APPROVED -> DISPATCHED
 * dependency eligibility evaluation and replayable explanations.
 */
public final class DispatchEligibilityModels {

    private DispatchEligibilityModels() {}

    public enum Disposition {
        ELIGIBLE,
        VETOED,
        NON_PROOF
    }

    public enum EdgeDirection {
        OUTGOING,
        INCOMING,
        UNRELATED
    }

    public enum TemporalStatus {
        ACTIVE,
        FUTURE,
        EXPIRED,
        AFTER_CUTOFF,
        UNRECONSTRUCTABLE
    }

    public enum SemanticStatus {
        VETO_BLOCKED_BY,
        NON_VETO_LINEAGE,
        UNKNOWN_SEMANTICS
    }

    public enum ResolutionStatus {
        CLEARED_COMPLETED,
        CLEARED_CANCELLED_ORDINARY,
        CLEARED_ASSISTANCE_RESOLVED,
        UNRESOLVED_BLOCKER,
        UNRESOLVED_ASSISTANCE_CANCELLED,
        UNRESOLVED_ASSISTANCE_PENDING_ANSWER,
        UNRESOLVED_ASSISTANCE_MISSING_RECEIPT,
        UNRESOLVED_ASSISTANCE_REVISION_MISMATCH,
        MISSING_ENDPOINT,
        NOT_APPLICABLE
    }

    public record WorkRequestSnapshot(
        String id,
        String businessStatus,
        String revision,
        boolean exists,
        boolean readable,
        boolean waitingForHelp,
        boolean budgetHold,
        Instant recordedAt
    ) {}

    public record AssistanceOutcome(
        String role,
        String disposition,
        String decision,
        String authorizedDecisionReceiptId,
        String matchingRefinementRevision
    ) {}

    public record IncidentEdgeRecord(
        String edgeId,
        String parentWorkRequestId,
        String childWorkRequestId,
        String edgeType,
        Instant validFrom,
        Instant validUntil,
        Instant recordedOnDt,
        boolean assistanceEdge,
        WorkRequestSnapshot childSnapshot,
        AssistanceOutcome assistanceOutcome
    ) {}

    public record SnapshotFrame(
        String subjectId,
        WorkRequestSnapshot subject,
        Instant validAt,
        Instant recordedCutoff,
        String snapshotId,
        String txIsolation,
        boolean bindingsReadable,
        int expectedIncidentCount,
        List<IncidentEdgeRecord> observedEdges,
        String readError
    ) {}

    public record EdgeClassification(
        String edgeId,
        String parentWorkRequestId,
        String childWorkRequestId,
        String edgeType,
        EdgeDirection direction,
        TemporalStatus temporalStatus,
        SemanticStatus semanticStatus,
        ResolutionStatus resolutionStatus,
        boolean vetoesDispatch,
        String reason
    ) {}

    public record DispatchEligibilityExplanation(
        Disposition disposition,
        boolean dependencySatisfied,
        boolean grantsExecutionAuthority,
        String subjectId,
        String subjectRevision,
        Instant validAt,
        Instant recordedCutoff,
        String snapshotId,
        String txIsolation,
        String ruleId,
        String ruleVersion,
        String ruleDigest,
        String policyVersion,
        String policyDigest,
        String rulingRef,
        boolean bindingsReadable,
        int expectedIncidentCount,
        int observedUniqueEdgeCount,
        boolean enumerationComplete,
        List<EdgeClassification> blockingEdges,
        List<String> nonProofReasons,
        List<EdgeClassification> edgeClassifications,
        String explanationDigest
    ) {}
}
