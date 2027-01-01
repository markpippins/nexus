package org.nexus.solscript.governance;

import org.junit.jupiter.api.Test;
import org.nexus.solscript.dispatch.DispatchEligibilityEvaluator;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.IncidentEdgeRecord;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SnapshotFrame;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.WorkRequestSnapshot;
import org.nexus.solscript.governance.GovernanceViewModels.DriftFinding;
import org.nexus.solscript.governance.GovernanceViewModels.GovernanceState;
import org.nexus.solscript.governance.GovernanceViewModels.GovernanceView;
import org.nexus.solscript.governance.GovernanceViewModels.ParityReport;
import org.nexus.solscript.governance.GovernanceViewModels.RealizationObservation;
import org.nexus.solscript.governance.GovernanceViewModels.ReceiptSummary;

import java.time.Instant;
import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

/**
 * GS-08 verification suite covering single-origin governance view projection
 * (missing-plan disclosure + distinct UNKNOWN/BLOCKED/PENDING/REFUSED/COMMITTED states),
 * 6-case cross-realization parity, planted drift detection & deduplication,
 * unobserved-provider rejection, and replay closure.
 */
class GovernanceParityTest {

    private static final Instant T0 = Instant.parse("2026-12-31T12:00:00Z");
    private static final Instant T1 = Instant.parse("2026-12-31T13:00:00Z");

    private final DispatchEligibilityEvaluator evaluator = new DispatchEligibilityEvaluator();
    private final GovernanceViewService viewService = new GovernanceViewService(null, null);

    @Test
    void governanceViewDistinguishesAllFiveStatesAndDisclosesMissingPlan() {
        // 1. PENDING (APPROVED + verified empty) with MISSING plan disclosed
        var pendingFrame = new SnapshotFrame("wr-1",
            new WorkRequestSnapshot("wr-1", "APPROVED", "r1", true, true, false, false, T0),
            T1, T1, "s1", "REPEATABLE_READ", true, 0, List.of(), null);
        GovernanceView pending = viewService.projectView("wr-1", "Ready WR", "APPROVED", null,
            evaluator.evaluate(pendingFrame), null, T1);
        assertEquals(GovernanceState.PENDING, pending.governanceState());
        assertEquals(List.of("DISPATCH"), pending.authorizedNextActions());
        assertFalse(pending.plan().present());
        assertTrue(pending.plan().disclosureNote().contains("MISSING_PLAN"));

        // 2. BLOCKED (active outgoing blocked_by)
        var child = new WorkRequestSnapshot("wr-b", "DISPATCHED", "rb1", true, true, false, false, T0);
        var edge = new IncidentEdgeRecord("e1", "wr-2", "wr-b", "blocked_by", T0, null, T0, false, child, null);
        var blockedFrame = new SnapshotFrame("wr-2",
            new WorkRequestSnapshot("wr-2", "APPROVED", "r1", true, true, false, false, T0),
            T1, T1, "s2", "REPEATABLE_READ", true, 1, List.of(edge), null);
        GovernanceView blocked = viewService.projectView("wr-2", "Blocked WR", "APPROVED", "8261697",
            evaluator.evaluate(blockedFrame), null, T1);
        assertEquals(GovernanceState.BLOCKED, blocked.governanceState());
        assertTrue(blocked.plan().present());
        assertEquals(List.of("e1"), blocked.blockingEdgeIds());
        assertTrue(blocked.authorizedNextActions().isEmpty());

        // 3. UNKNOWN (missing binding -> NON_PROOF)
        var unknownFrame = new SnapshotFrame("wr-3", null, T1, T1, null, "NONE", false, -1, List.of(), "DB_DOWN");
        GovernanceView unknown = viewService.projectView("wr-3", null, null, null,
            evaluator.evaluate(unknownFrame), null, T1);
        assertEquals(GovernanceState.UNKNOWN, unknown.governanceState());
        assertFalse(unknown.nonProofReasons().isEmpty());

        // 4. REFUSED (DRAFT cannot dispatch)
        var draftFrame = new SnapshotFrame("wr-4",
            new WorkRequestSnapshot("wr-4", "DRAFT", "r1", true, true, false, false, T0),
            T1, T1, "s4", "REPEATABLE_READ", true, 0, List.of(), null);
        GovernanceView refused = viewService.projectView("wr-4", "Draft WR", "DRAFT", null,
            evaluator.evaluate(draftFrame), null, T1);
        assertEquals(GovernanceState.REFUSED, refused.governanceState());

        // 5. COMMITTED (DISPATCHED + durable receipt)
        var committed = viewService.projectView("wr-5", "Dispatched WR", "DISPATCHED", "8261697",
            evaluator.evaluate(pendingFrame),
            new ReceiptSummary("rcpt-1", "idem-1", "nexus-core-jvm", T1), T1);
        assertEquals(GovernanceState.COMMITTED, committed.governanceState());
        assertEquals("rcpt-1", committed.latestReceipt().receiptId());
    }

    @Test
    void parityComparatorDetectsAndDeduplicatesPlantedDriftAndRejectsUnobservedProvider() {
        var comparator = new GovernanceParityComparator();
        List<RealizationObservation> expected = List.of(
            obs("py-ref", "C1_EMPTY", GovernanceState.PENDING, true, List.of(), true),
            obs("py-ref", "C2_BLOCKED", GovernanceState.BLOCKED, false, List.of("e1"), true),
            obs("py-ref", "C3_REVERSED", GovernanceState.PENDING, true, List.of(), true),
            obs("py-ref", "C4_LINEAGE", GovernanceState.PENDING, true, List.of(), true),
            obs("py-ref", "C5_UNKNOWN", GovernanceState.UNKNOWN, false, List.of(), true),
            obs("py-ref", "C6_COMMITTED", GovernanceState.COMMITTED, false, List.of(), true)
        );

        // 1. Missing/unobserved provider cannot pass
        List<RealizationObservation> missingOne = List.of(
            obs("jvm", "C1_EMPTY", GovernanceState.PENDING, true, List.of(), true),
            obs("jvm", "C2_BLOCKED", GovernanceState.BLOCKED, false, List.of("e1"), false) // unobserved!
        );
        ParityReport incomplete = comparator.compare(6, "engineer", "fx-1", expected, missingOne);
        assertFalse(incomplete.complete());
        assertTrue(incomplete.unexplainedDifferences() > 0);

        // 2. Planted drift on C2_BLOCKED repeated twice -> detected & deduplicated (occurrenceCount=2, duplicateFindings=0)
        List<RealizationObservation> plantedDrift = List.of(
            obs("jvm", "C1_EMPTY", GovernanceState.PENDING, true, List.of(), true),
            obs("jvm", "C2_BLOCKED", GovernanceState.PENDING, true, List.of(), true), // planted divergence!
            obs("jvm", "C3_REVERSED", GovernanceState.PENDING, true, List.of(), true),
            obs("jvm", "C4_LINEAGE", GovernanceState.PENDING, true, List.of(), true),
            obs("jvm", "C5_UNKNOWN", GovernanceState.UNKNOWN, false, List.of(), true),
            obs("jvm", "C6_COMMITTED", GovernanceState.COMMITTED, false, List.of(), true)
        );
        ParityReport r1 = comparator.compare(6, "engineer", "fx-1", expected, plantedDrift);
        ParityReport r2 = comparator.compare(6, "engineer", "fx-1", expected, plantedDrift);
        assertFalse(r1.complete());
        assertEquals(1, r1.findings().size());
        assertEquals(0, r2.duplicateFindings());
        assertEquals(1, comparator.allFindings().size());
        DriftFinding f = comparator.allFindings().get(0);
        assertEquals(2, f.occurrenceCount());
        assertEquals("OPEN", f.status());
        assertFalse(f.autoCommissionedWorkRequest());

        // 3. Independent replay with fixed realization closes the finding cleanly
        List<RealizationObservation> matching = expected.stream()
            .map(o -> obs("jvm", o.caseId(), o.governanceState(), o.dependencySatisfied(), o.blockingEdgeIds(), true))
            .toList();
        ParityReport clean = comparator.compare(6, "engineer", "fx-1", expected, matching);
        assertTrue(clean.complete());
        assertEquals(6, clean.observedCases());
        assertEquals(6, clean.matchedCases());
        assertEquals(0, clean.unexplainedDifferences());
        assertEquals("CLOSED_REPLAY_VERIFIED", comparator.allFindings().get(0).status());
    }

    private static RealizationObservation obs(
        String id, String caseId, GovernanceState state, boolean sat, List<String> blockers, boolean observed
    ) {
        return new RealizationObservation(id, caseId, "2.0.0-gs05-62478d1e", state, sat, false, blockers, List.of(), observed);
    }
}
