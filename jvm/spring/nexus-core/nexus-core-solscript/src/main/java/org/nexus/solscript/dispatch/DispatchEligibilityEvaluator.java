package org.nexus.solscript.dispatch;

import org.nexus.solscript.dispatch.DispatchEligibilityModels.AssistanceOutcome;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.DispatchEligibilityExplanation;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.Disposition;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.EdgeClassification;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.EdgeDirection;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.IncidentEdgeRecord;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.ResolutionStatus;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SemanticStatus;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SnapshotFrame;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.TemporalStatus;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.WorkRequestSnapshot;

import java.time.Instant;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Objects;
import java.util.Set;
import java.util.stream.Collectors;

/**
 * Pure, side-effect-free GS-05 evaluator implementing Architect binding ruling
 * 62478d1e-2d49-4a70-98d1-88409d477216.
 *
 * Guarantees:
 * - Only active, unresolved outgoing blocked_by edges veto APPROVED -> DISPATCHED.
 * - Full half-open interval valid_from <= valid_at < valid_until and recorded_on_dt <= recorded_cutoff.
 * - Unknown edge kinds, missing bindings, read errors, incomplete enumerations, or unreadable endpoints
 *   yield NON_PROOF (fail-closed) while STILL reporting all known unresolved blockers.
 * - Dependency satisfaction NEVER grants PEB/lease/budget execution authority (grantsExecutionAuthority=false).
 */
public final class DispatchEligibilityEvaluator {

    public DispatchEligibilityExplanation evaluate(SnapshotFrame frame) {
        Objects.requireNonNull(frame, "frame must not be null");

        List<String> nonProofReasons = new ArrayList<>();
        List<EdgeClassification> classifications = new ArrayList<>();
        List<EdgeClassification> blockingEdges = new ArrayList<>();

        if (!frame.bindingsReadable()) {
            nonProofReasons.add("MISSING_BINDING");
        }
        if (frame.readError() != null && !frame.readError().isBlank()) {
            nonProofReasons.add("READ_ERROR:" + frame.readError());
        }
        if (frame.validAt() == null || frame.recordedCutoff() == null) {
            nonProofReasons.add("UNRECONSTRUCTABLE_FRAME_TIME");
        }

        WorkRequestSnapshot subject = frame.subject();
        String subjectRevision = null;
        if (subject == null || !subject.exists() || !subject.readable()) {
            nonProofReasons.add("SUBJECT_UNREADABLE");
        } else {
            subjectRevision = subject.revision();
        }

        List<IncidentEdgeRecord> rawEdges = frame.observedEdges() != null ? frame.observedEdges() : List.of();
        Set<String> uniqueEdgeIds = new LinkedHashSet<>();
        boolean hasNullOrDuplicateEdgeId = false;

        List<IncidentEdgeRecord> sortedEdges = new ArrayList<>(rawEdges);
        sortedEdges.sort(Comparator.comparing(
            e -> e.edgeId() != null ? e.edgeId() : "",
            Comparator.naturalOrder()
        ));

        for (IncidentEdgeRecord edge : sortedEdges) {
            if (edge == null || edge.edgeId() == null || edge.edgeId().isBlank()) {
                hasNullOrDuplicateEdgeId = true;
                continue;
            }
            if (!uniqueEdgeIds.add(edge.edgeId())) {
                hasNullOrDuplicateEdgeId = true;
                continue;
            }
            EdgeClassification classified = classifyEdge(edge, frame, subjectRevision, nonProofReasons);
            classifications.add(classified);
            if (classified.vetoesDispatch()) {
                blockingEdges.add(classified);
            }
        }

        if (hasNullOrDuplicateEdgeId) {
            nonProofReasons.add("DUPLICATE_OR_UNRECONCILED_EDGE");
        }

        boolean enumerationComplete =
            frame.bindingsReadable()
            && (frame.readError() == null || frame.readError().isBlank())
            && !hasNullOrDuplicateEdgeId
            && frame.expectedIncidentCount() >= 0
            && uniqueEdgeIds.size() == frame.expectedIncidentCount();

        if (!enumerationComplete && !nonProofReasons.contains("ENUMERATION_INCOMPLETE")) {
            if (frame.expectedIncidentCount() < 0 || uniqueEdgeIds.size() != frame.expectedIncidentCount()) {
                nonProofReasons.add("ENUMERATION_INCOMPLETE:expected=" + frame.expectedIncidentCount()
                    + ",observed=" + uniqueEdgeIds.size());
            }
        }

        // Preserve separate hold / waiting-for-help checks from ruling 62478d1e
        boolean hasSubjectHold = false;
        if (subject != null && subject.exists() && subject.readable()) {
            if (subject.waitingForHelp()) {
                hasSubjectHold = true;
                blockingEdges.add(new EdgeClassification(
                    "hold:waiting-for-help:" + frame.subjectId(),
                    frame.subjectId(),
                    null,
                    "waiting_for_help_hold",
                    EdgeDirection.OUTGOING,
                    TemporalStatus.ACTIVE,
                    SemanticStatus.VETO_BLOCKED_BY,
                    ResolutionStatus.UNRESOLVED_ASSISTANCE_PENDING_ANSWER,
                    true,
                    "Subject has an active waiting-for-help hold (pending question)"
                ));
            }
            if (subject.budgetHold()) {
                hasSubjectHold = true;
                blockingEdges.add(new EdgeClassification(
                    "hold:budget:" + frame.subjectId(),
                    frame.subjectId(),
                    null,
                    "budget_hold",
                    EdgeDirection.OUTGOING,
                    TemporalStatus.ACTIVE,
                    SemanticStatus.VETO_BLOCKED_BY,
                    ResolutionStatus.UNRESOLVED_BLOCKER,
                    true,
                    "Subject has an active budget hold"
                ));
            }
        }

        Disposition disposition;
        if (!nonProofReasons.isEmpty()) {
            disposition = Disposition.NON_PROOF;
        } else if (!blockingEdges.isEmpty() || hasSubjectHold) {
            disposition = Disposition.VETOED;
        } else {
            disposition = Disposition.ELIGIBLE;
        }

        boolean dependencySatisfied = (disposition == Disposition.ELIGIBLE);
        String explanationDigest = computeExplanationDigest(
            disposition,
            frame,
            subjectRevision,
            enumerationComplete,
            blockingEdges,
            nonProofReasons,
            classifications
        );

        return new DispatchEligibilityExplanation(
            disposition,
            dependencySatisfied,
            false, // Dependency satisfaction alone NEVER grants execution authority
            frame.subjectId(),
            subjectRevision,
            frame.validAt(),
            frame.recordedCutoff(),
            frame.snapshotId(),
            frame.txIsolation(),
            DispatchEdgeVocabulary.RULE_ID,
            DispatchEdgeVocabulary.RULE_VERSION,
            DispatchEdgeVocabulary.RULE_DIGEST,
            DispatchEdgeVocabulary.POLICY_VERSION,
            DispatchEdgeVocabulary.POLICY_DIGEST,
            DispatchEdgeVocabulary.RULING_REF,
            frame.bindingsReadable(),
            frame.expectedIncidentCount(),
            uniqueEdgeIds.size(),
            enumerationComplete,
            List.copyOf(blockingEdges),
            List.copyOf(nonProofReasons),
            List.copyOf(classifications),
            explanationDigest
        );
    }

    /**
     * Commitment fence: re-evaluates on the commit-time snapshot and fails closed if
     * evidence, subject revision, policy digest, or blocking/incident edges changed
     * (e.g., a new blocker inserted between evaluation and commitment).
     */
    public DispatchEligibilityExplanation verifyCommitmentFence(
        DispatchEligibilityExplanation priorEvaluation,
        SnapshotFrame commitFrame
    ) {
        DispatchEligibilityExplanation current = evaluate(commitFrame);
        boolean unchanged =
            priorEvaluation.disposition() == Disposition.ELIGIBLE
            && current.disposition() == Disposition.ELIGIBLE
            && Objects.equals(priorEvaluation.subjectRevision(), current.subjectRevision())
            && Objects.equals(priorEvaluation.policyDigest(), current.policyDigest())
            && Objects.equals(priorEvaluation.ruleDigest(), current.ruleDigest())
            && Objects.equals(priorEvaluation.observedUniqueEdgeCount(), current.observedUniqueEdgeCount())
            && edgeIds(priorEvaluation.edgeClassifications()).equals(edgeIds(current.edgeClassifications()));

        if (unchanged) {
            return current;
        }

        List<String> reasons = new ArrayList<>(current.nonProofReasons());
        reasons.add("COMMITMENT_FENCE_MISMATCH");

        Disposition fencedDisposition =
            !current.nonProofReasons().isEmpty()
                ? Disposition.NON_PROOF
                : (!current.blockingEdges().isEmpty() ? Disposition.VETOED : Disposition.NON_PROOF);

        String digest = computeExplanationDigest(
            fencedDisposition,
            commitFrame,
            current.subjectRevision(),
            current.enumerationComplete(),
            current.blockingEdges(),
            reasons,
            current.edgeClassifications()
        );

        return new DispatchEligibilityExplanation(
            fencedDisposition,
            false,
            false,
            current.subjectId(),
            current.subjectRevision(),
            current.validAt(),
            current.recordedCutoff(),
            current.snapshotId(),
            current.txIsolation(),
            current.ruleId(),
            current.ruleVersion(),
            current.ruleDigest(),
            current.policyVersion(),
            current.policyDigest(),
            current.rulingRef(),
            current.bindingsReadable(),
            current.expectedIncidentCount(),
            current.observedUniqueEdgeCount(),
            current.enumerationComplete(),
            current.blockingEdges(),
            List.copyOf(reasons),
            current.edgeClassifications(),
            digest
        );
    }

    private EdgeClassification classifyEdge(
        IncidentEdgeRecord edge,
        SnapshotFrame frame,
        String subjectRevision,
        List<String> nonProofReasons
    ) {
        EdgeDirection direction;
        if (Objects.equals(edge.parentWorkRequestId(), frame.subjectId())) {
            direction = EdgeDirection.OUTGOING;
        } else if (Objects.equals(edge.childWorkRequestId(), frame.subjectId())) {
            direction = EdgeDirection.INCOMING;
        } else {
            direction = EdgeDirection.UNRELATED;
        }

        TemporalStatus temporal = classifyTemporal(edge, frame.validAt(), frame.recordedCutoff());
        if (temporal == TemporalStatus.UNRECONSTRUCTABLE) {
            nonProofReasons.add("UNRECONSTRUCTABLE_EDGE_TIME:" + edge.edgeId());
        }

        SemanticStatus semantic;
        if (DispatchEdgeVocabulary.BLOCKED_BY.equals(edge.edgeType())) {
            semantic = SemanticStatus.VETO_BLOCKED_BY;
        } else if (edge.edgeType() != null && DispatchEdgeVocabulary.NON_VETO_EDGE_TYPES.contains(edge.edgeType())) {
            semantic = SemanticStatus.NON_VETO_LINEAGE;
        } else {
            semantic = SemanticStatus.UNKNOWN_SEMANTICS;
            if (direction == EdgeDirection.OUTGOING && temporal == TemporalStatus.ACTIVE) {
                nonProofReasons.add("UNKNOWN_EDGE_SEMANTICS:" + edge.edgeId() + ":" + edge.edgeType());
            }
        }

        if (direction != EdgeDirection.OUTGOING || temporal != TemporalStatus.ACTIVE) {
            return new EdgeClassification(
                edge.edgeId(),
                edge.parentWorkRequestId(),
                edge.childWorkRequestId(),
                edge.edgeType(),
                direction,
                temporal,
                semantic,
                ResolutionStatus.NOT_APPLICABLE,
                false,
                direction != EdgeDirection.OUTGOING
                    ? "Non-outgoing edge does not impose dependency veto on subject"
                    : "Edge outside evaluation frame (" + temporal + ")"
            );
        }

        if (semantic == SemanticStatus.NON_VETO_LINEAGE) {
            return new EdgeClassification(
                edge.edgeId(),
                edge.parentWorkRequestId(),
                edge.childWorkRequestId(),
                edge.edgeType(),
                direction,
                temporal,
                semantic,
                ResolutionStatus.NOT_APPLICABLE,
                false,
                "Non-veto lineage edge (" + edge.edgeType() + ") does not block dispatch"
            );
        }

        if (semantic == SemanticStatus.UNKNOWN_SEMANTICS) {
            return new EdgeClassification(
                edge.edgeId(),
                edge.parentWorkRequestId(),
                edge.childWorkRequestId(),
                edge.edgeType(),
                direction,
                temporal,
                semantic,
                ResolutionStatus.NOT_APPLICABLE,
                false,
                "Unknown edge semantics (" + edge.edgeType() + ") withholds dispatch as NON_PROOF"
            );
        }

        // Active outgoing blocked_by edge: evaluate prerequisite child
        WorkRequestSnapshot child = edge.childSnapshot();
        if (child == null || !child.exists() || !child.readable() || child.businessStatus() == null) {
            nonProofReasons.add("MISSING_ENDPOINT:" + edge.edgeId() + ":" + edge.childWorkRequestId());
            return new EdgeClassification(
                edge.edgeId(),
                edge.parentWorkRequestId(),
                edge.childWorkRequestId(),
                edge.edgeType(),
                direction,
                temporal,
                semantic,
                ResolutionStatus.MISSING_ENDPOINT,
                true,
                "Prerequisite endpoint unreadable or missing in snapshot"
            );
        }

        String childStatus = child.businessStatus().toUpperCase();
        if (!edge.assistanceEdge()) {
            if ("COMPLETED".equals(childStatus)) {
                return new EdgeClassification(
                    edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                    direction, temporal, semantic, ResolutionStatus.CLEARED_COMPLETED, false,
                    "Ordinary blocker cleared by COMPLETED prerequisite"
                );
            }
            if ("CANCELLED".equals(childStatus)) {
                return new EdgeClassification(
                    edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                    direction, temporal, semantic, ResolutionStatus.CLEARED_CANCELLED_ORDINARY, false,
                    "Ordinary blocker cleared by CANCELLED prerequisite"
                );
            }
            return new EdgeClassification(
                edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                direction, temporal, semantic, ResolutionStatus.UNRESOLVED_BLOCKER, true,
                "Active blocked_by prerequisite is " + childStatus
            );
        }

        // V243 assistance edge: cancellation alone CANNOT clear assistance; requires COMPLETED + qualifying answer
        if ("CANCELLED".equals(childStatus)) {
            return new EdgeClassification(
                edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                direction, temporal, semantic, ResolutionStatus.UNRESOLVED_ASSISTANCE_CANCELLED, true,
                "V243 assistance child is CANCELLED; cancellation alone cannot resolve assistance"
            );
        }
        if (!"COMPLETED".equals(childStatus)) {
            return new EdgeClassification(
                edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                direction, temporal, semantic, ResolutionStatus.UNRESOLVED_BLOCKER, true,
                "V243 assistance child is " + childStatus + " (must be COMPLETED with qualifying answer)"
            );
        }

        AssistanceOutcome outcome = edge.assistanceOutcome();
        if (outcome == null) {
            return new EdgeClassification(
                edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                direction, temporal, semantic, ResolutionStatus.UNRESOLVED_ASSISTANCE_PENDING_ANSWER, true,
                "V243 assistance child COMPLETED but missing qualifying answer outcome"
            );
        }

        String role = outcome.role() != null ? outcome.role().toLowerCase() : "";
        if ("reviewer".equals(role)) {
            if ("resolved".equalsIgnoreCase(outcome.disposition())) {
                return new EdgeClassification(
                    edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                    direction, temporal, semantic, ResolutionStatus.CLEARED_ASSISTANCE_RESOLVED, false,
                    "V243 reviewer assistance cleared by COMPLETED child with disposition=resolved"
                );
            }
            return new EdgeClassification(
                edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                direction, temporal, semantic, ResolutionStatus.UNRESOLVED_ASSISTANCE_PENDING_ANSWER, true,
                "V243 reviewer assistance requires disposition=resolved (observed=" + outcome.disposition() + ")"
            );
        }

        if ("architect".equals(role)) {
            if (!"approved".equalsIgnoreCase(outcome.decision())) {
                return new EdgeClassification(
                    edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                    direction, temporal, semantic, ResolutionStatus.UNRESOLVED_ASSISTANCE_PENDING_ANSWER, true,
                    "V243 architect assistance requires decision=approved (observed=" + outcome.decision() + ")"
                );
            }
            if (outcome.authorizedDecisionReceiptId() == null || outcome.authorizedDecisionReceiptId().isBlank()) {
                return new EdgeClassification(
                    edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                    direction, temporal, semantic, ResolutionStatus.UNRESOLVED_ASSISTANCE_MISSING_RECEIPT, true,
                    "V243 architect decision missing authorized decision receipt"
                );
            }
            if (subjectRevision == null
                || outcome.matchingRefinementRevision() == null
                || !Objects.equals(subjectRevision, outcome.matchingRefinementRevision())) {
                return new EdgeClassification(
                    edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                    direction, temporal, semantic, ResolutionStatus.UNRESOLVED_ASSISTANCE_REVISION_MISMATCH, true,
                    "V243 architect refinement revision mismatch (subject=" + subjectRevision
                        + ", refinement=" + outcome.matchingRefinementRevision() + ")"
                );
            }
            return new EdgeClassification(
                edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
                direction, temporal, semantic, ResolutionStatus.CLEARED_ASSISTANCE_RESOLVED, false,
                "V243 architect assistance cleared by approved decision, authorized receipt, and matching refinement"
            );
        }

        return new EdgeClassification(
            edge.edgeId(), edge.parentWorkRequestId(), edge.childWorkRequestId(), edge.edgeType(),
            direction, temporal, semantic, ResolutionStatus.UNRESOLVED_ASSISTANCE_PENDING_ANSWER, true,
            "V243 assistance role unrecognized or missing qualifying answer (" + role + ")"
        );
    }

    private TemporalStatus classifyTemporal(IncidentEdgeRecord edge, Instant validAt, Instant recordedCutoff) {
        if (validAt == null || recordedCutoff == null || edge.validFrom() == null) {
            return TemporalStatus.UNRECONSTRUCTABLE;
        }
        if (edge.recordedOnDt() != null && edge.recordedOnDt().isAfter(recordedCutoff)) {
            return TemporalStatus.AFTER_CUTOFF;
        }
        if (validAt.isBefore(edge.validFrom())) {
            return TemporalStatus.FUTURE;
        }
        // Half-open [validFrom, validUntil): validUntil == null means infinity
        if (edge.validUntil() != null && !validAt.isBefore(edge.validUntil())) {
            return TemporalStatus.EXPIRED;
        }
        return TemporalStatus.ACTIVE;
    }

    private static Set<String> edgeIds(List<EdgeClassification> list) {
        return list.stream().map(EdgeClassification::edgeId).collect(Collectors.toCollection(LinkedHashSet::new));
    }

    private static String computeExplanationDigest(
        Disposition disposition,
        SnapshotFrame frame,
        String subjectRevision,
        boolean enumerationComplete,
        List<EdgeClassification> blockingEdges,
        List<String> nonProofReasons,
        List<EdgeClassification> classifications
    ) {
        StringBuilder sb = new StringBuilder();
        sb.append("disp=").append(disposition)
            .append("|subj=").append(frame.subjectId())
            .append("|rev=").append(subjectRevision)
            .append("|validAt=").append(frame.validAt())
            .append("|cutoff=").append(frame.recordedCutoff())
            .append("|rule=").append(DispatchEdgeVocabulary.RULE_DIGEST)
            .append("|policy=").append(DispatchEdgeVocabulary.POLICY_DIGEST)
            .append("|complete=").append(enumerationComplete)
            .append("|blockers=").append(blockingEdges.stream()
                .map(b -> b.edgeId() + ":" + b.resolutionStatus())
                .collect(Collectors.joining(",")))
            .append("|nonProof=").append(String.join(",", nonProofReasons))
            .append("|edges=").append(classifications.stream()
                .map(c -> c.edgeId() + ":" + c.direction() + ":" + c.temporalStatus()
                    + ":" + c.semanticStatus() + ":" + c.resolutionStatus())
                .collect(Collectors.joining(",")));
        return DispatchEdgeVocabulary.sha256Hex(sb.toString());
    }
}
