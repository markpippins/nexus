package org.nexus.solscript.governance;

import org.nexus.solscript.dispatch.DispatchEdgeVocabulary;

import java.time.Instant;
import java.util.List;

/**
 * Immutable models for GS-08 unified Throttler governance view and
 * cross-realization parity comparison with deduplicated drift tracking.
 */
public final class GovernanceViewModels {

    private GovernanceViewModels() {}

    public enum GovernanceState {
        UNKNOWN,
        BLOCKED,
        PENDING,
        REFUSED,
        COMMITTED
    }

    public record PlanDisclosure(
        boolean present,
        String planId,
        String disclosureNote
    ) {}

    public record ReceiptSummary(
        String receiptId,
        String idempotencyKey,
        String producerId,
        Instant committedAt
    ) {}

    public record GovernanceView(
        String workRequestId,
        String title,
        String businessStatus,
        String subjectRevision,
        GovernanceState governanceState,
        PlanDisclosure plan,
        List<String> authorizedNextActions,
        boolean grantsExecutionAuthority,
        String ruleVersion,
        String policyDigest,
        String explanationDigest,
        String snapshotId,
        List<String> blockingEdgeIds,
        List<String> nonProofReasons,
        ReceiptSummary latestReceipt,
        Instant evaluatedAt
    ) {}

    public record RealizationObservation(
        String realizationId,
        String caseId,
        String contractVersion,
        GovernanceState governanceState,
        boolean dependencySatisfied,
        boolean grantsExecutionAuthority,
        List<String> blockingEdgeIds,
        List<String> nonProofReasons,
        boolean observed
    ) {}

    public record DriftFinding(
        String findingFingerprint,
        String caseId,
        String contractVersion,
        String owner,
        String fixtureId,
        RealizationObservation expected,
        RealizationObservation observed,
        String status,
        int occurrenceCount,
        boolean autoCommissionedWorkRequest
    ) {
        public static String fingerprint(
            String caseId,
            String contractVersion,
            GovernanceState expectedState,
            GovernanceState observedState,
            String owner
        ) {
            return DispatchEdgeVocabulary.sha256Hex(
                "case=" + caseId
                + "|contract=" + contractVersion
                + "|expected=" + expectedState
                + "|observed=" + observedState
                + "|owner=" + owner
            );
        }
    }

    public record ParityReport(
        int requiredCases,
        int observedCases,
        int matchedCases,
        int unexplainedDifferences,
        int duplicateFindings,
        boolean complete,
        List<DriftFinding> findings
    ) {}
}
