package org.nexus.solscript.dispatch;

import org.junit.jupiter.api.Test;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.AssistanceOutcome;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.DispatchEligibilityExplanation;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.Disposition;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.IncidentEdgeRecord;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.ResolutionStatus;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SnapshotFrame;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.WorkRequestSnapshot;

import java.time.Instant;
import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Comprehensive GS-05 + Architect ruling 62478d1e unit and negative-control suite.
 */
class DispatchEligibilityEvaluatorTest {

    private static final Instant T0 = Instant.parse("2026-12-31T12:00:00Z");
    private static final Instant T1 = Instant.parse("2026-12-31T13:00:00Z");
    private static final Instant T2 = Instant.parse("2026-12-31T14:00:00Z");
    private static final Instant T3 = Instant.parse("2026-12-31T15:00:00Z");

    private final DispatchEligibilityEvaluator evaluator = new DispatchEligibilityEvaluator();

    private static WorkRequestSnapshot wr(String id, String status, String rev) {
        return new WorkRequestSnapshot(id, status, rev, true, true, false, false, T0);
    }

    private static SnapshotFrame frame(String subjectId, WorkRequestSnapshot subject, Instant validAt,
                                       Instant cutoff, int expectedCount, List<IncidentEdgeRecord> edges) {
        return new SnapshotFrame(subjectId, subject, validAt, cutoff, "snap-1", "REPEATABLE_READ",
            true, expectedCount, edges, null);
    }

    @Test
    void verifiedEmptyIncidentSetPassesWithoutGrantingAuthority() {
        var exp = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 0, List.of()));
        assertEquals(Disposition.ELIGIBLE, exp.disposition());
        assertTrue(exp.dependencySatisfied());
        assertFalse(exp.grantsExecutionAuthority());
        assertTrue(exp.enumerationComplete());
        assertTrue(exp.blockingEdges().isEmpty());
        assertEquals(DispatchEdgeVocabulary.RULE_ID, exp.ruleId());
        assertEquals(DispatchEdgeVocabulary.RULING_REF, exp.rulingRef());
    }

    @Test
    void outgoingBlockedByIncompleteVetoesWhileNonVetoEdgesDoNot() {
        var incompleteChild = wr("B", "IN_PROGRESS", "rb1");
        var blocked = new IncidentEdgeRecord("e1", "A", "B", "blocked_by", T0, null, T0, false, incompleteChild, null);
        var expBlocked = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(blocked)));
        assertEquals(Disposition.VETOED, expBlocked.disposition());
        assertFalse(expBlocked.dependencySatisfied());
        assertEquals(1, expBlocked.blockingEdges().size());
        assertEquals(ResolutionStatus.UNRESOLVED_BLOCKER, expBlocked.blockingEdges().get(0).resolutionStatus());

        List<IncidentEdgeRecord> nonVeto = List.of(
            new IncidentEdgeRecord("e2", "A", "B", "caused_followup", T0, null, T0, false, incompleteChild, null),
            new IncidentEdgeRecord("e3", "A", "B", "refines", T0, null, T0, false, incompleteChild, null),
            new IncidentEdgeRecord("e4", "A", "B", "verifies", T0, null, T0, false, incompleteChild, null),
            new IncidentEdgeRecord("e5", "A", "B", "supersedes", T0, null, T0, false, incompleteChild, null)
        );
        var expNonVeto = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 4, nonVeto));
        assertEquals(Disposition.ELIGIBLE, expNonVeto.disposition());
        assertTrue(expNonVeto.blockingEdges().isEmpty());
        assertEquals(4, expNonVeto.edgeClassifications().size());
    }

    @Test
    void reversedBlockedByEdgeDoesNotBlockPrerequisite() {
        // B is blocked_by A (parent=B, child=A). Evaluating A must NOT be vetoed.
        var incoming = new IncidentEdgeRecord("e1", "B", "A", "blocked_by", T0, null, T0, false, wr("A", "APPROVED", "r1"), null);
        var exp = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(incoming)));
        assertEquals(Disposition.ELIGIBLE, exp.disposition());
        assertTrue(exp.blockingEdges().isEmpty());
    }

    @Test
    void halfOpenFiniteValidityIntervalAndRecordedCutoffBoundaries() {
        var incomplete = wr("B", "IN_PROGRESS", "rb1");
        var finite = new IncidentEdgeRecord("e1", "A", "B", "blocked_by", T1, T2, T1, false, incomplete, null);

        // Before valid_from -> FUTURE (not active)
        assertEquals(Disposition.ELIGIBLE,
            evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T0, T2, 1, List.of(finite))).disposition());
        // Exact valid_from -> ACTIVE -> VETOED
        assertEquals(Disposition.VETOED,
            evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T2, 1, List.of(finite))).disposition());
        // Exact valid_until -> EXPIRED (half-open) -> ELIGIBLE
        assertEquals(Disposition.ELIGIBLE,
            evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T2, T2, 1, List.of(finite))).disposition());
        // Recorded after cutoff -> AFTER_CUTOFF -> ELIGIBLE
        assertEquals(Disposition.ELIGIBLE,
            evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T0, 1, List.of(finite))).disposition());
    }

    @Test
    void ordinaryCancelledClearsButV243AssistanceCancelledStillVetoes() {
        var cancelled = wr("B", "CANCELLED", "rb1");
        var ordinary = new IncidentEdgeRecord("e1", "A", "B", "blocked_by", T0, null, T0, false, cancelled, null);
        assertEquals(Disposition.ELIGIBLE,
            evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(ordinary))).disposition());

        var assistance = new IncidentEdgeRecord("e2", "A", "B", "blocked_by", T0, null, T0, true, cancelled, null);
        var exp = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(assistance)));
        assertEquals(Disposition.VETOED, exp.disposition());
        assertEquals(ResolutionStatus.UNRESOLVED_ASSISTANCE_CANCELLED, exp.blockingEdges().get(0).resolutionStatus());
    }

    @Test
    void v243ReviewerAndArchitectAssistanceQualificationControls() {
        var completed = wr("B", "COMPLETED", "rb1");

        // Reviewer resolved -> ELIGIBLE
        var revOk = new IncidentEdgeRecord("e1", "A", "B", "blocked_by", T0, null, T0, true, completed,
            new AssistanceOutcome("reviewer", "resolved", null, null, null));
        assertEquals(Disposition.ELIGIBLE,
            evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(revOk))).disposition());

        // Architect approved + receipt + matching revision -> ELIGIBLE
        var archOk = new IncidentEdgeRecord("e2", "A", "B", "blocked_by", T0, null, T0, true, completed,
            new AssistanceOutcome("architect", null, "approved", "rcpt-1", "r1"));
        assertEquals(Disposition.ELIGIBLE,
            evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(archOk))).disposition());

        // Architect missing receipt -> VETOED
        var archNoRcpt = new IncidentEdgeRecord("e3", "A", "B", "blocked_by", T0, null, T0, true, completed,
            new AssistanceOutcome("architect", null, "approved", null, "r1"));
        var expNoRcpt = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(archNoRcpt)));
        assertEquals(Disposition.VETOED, expNoRcpt.disposition());
        assertEquals(ResolutionStatus.UNRESOLVED_ASSISTANCE_MISSING_RECEIPT, expNoRcpt.blockingEdges().get(0).resolutionStatus());

        // Architect wrong refinement revision -> VETOED
        var archWrongRev = new IncidentEdgeRecord("e4", "A", "B", "blocked_by", T0, null, T0, true, completed,
            new AssistanceOutcome("architect", null, "approved", "rcpt-1", "r-old"));
        var expWrongRev = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(archWrongRev)));
        assertEquals(Disposition.VETOED, expWrongRev.disposition());
        assertEquals(ResolutionStatus.UNRESOLVED_ASSISTANCE_REVISION_MISMATCH, expWrongRev.blockingEdges().get(0).resolutionStatus());
    }

    @Test
    void unknownSemanticsMissingBindingAndIncompleteEnumerationYieldNonProofWhileRetainingBlockers() {
        var incomplete = wr("B", "IN_PROGRESS", "rb1");
        // Legacy depends_on is NEVER coerced -> NON_PROOF
        var legacy = new IncidentEdgeRecord("e1", "A", "B", "depends_on", T0, null, T0, false, incomplete, null);
        var expLegacy = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(legacy)));
        assertEquals(Disposition.NON_PROOF, expLegacy.disposition());
        assertFalse(expLegacy.dependencySatisfied());

        // Incomplete enumeration (expected=2, observed=1) with 1 known blocker -> NON_PROOF AND blocker still reported!
        var blocker = new IncidentEdgeRecord("e2", "A", "B", "blocked_by", T0, null, T0, false, incomplete, null);
        var expIncomplete = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 2, List.of(blocker)));
        assertEquals(Disposition.NON_PROOF, expIncomplete.disposition());
        assertFalse(expIncomplete.enumerationComplete());
        assertEquals(1, expIncomplete.blockingEdges().size());

        // Unreadable binding -> NON_PROOF (never empty set)
        var brokenFrame = new SnapshotFrame("A", null, T1, T1, null, "REPEATABLE_READ", false, -1, List.of(), "DB_DOWN");
        var expBroken = evaluator.evaluate(brokenFrame);
        assertEquals(Disposition.NON_PROOF, expBroken.disposition());
        assertFalse(expBroken.bindingsReadable());
    }

    @Test
    void waitingForHelpAndBudgetHoldsVetoDispatch() {
        var held = new WorkRequestSnapshot("A", "APPROVED", "r1", true, true, true, true, T0);
        var exp = evaluator.evaluate(frame("A", held, T1, T1, 0, List.of()));
        assertEquals(Disposition.VETOED, exp.disposition());
        assertEquals(2, exp.blockingEdges().size());
    }

    @Test
    void prerequisiteStatusChangeAndHistoricalReplayPlusCommitmentFence() {
        var eBefore = new IncidentEdgeRecord("e1", "A", "B", "blocked_by", T0, null, T0, false, wr("B", "IN_PROGRESS", "rb1"), null);
        var expT1 = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(eBefore)));
        assertEquals(Disposition.VETOED, expT1.disposition());

        var eAfter = new IncidentEdgeRecord("e1", "A", "B", "blocked_by", T0, null, T0, false, wr("B", "COMPLETED", "rb2"), null);
        var expT2 = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T2, T2, 1, List.of(eAfter)));
        assertEquals(Disposition.ELIGIBLE, expT2.disposition());

        // Replay at T1 yields identical digest & witness IDs
        var replayT1 = evaluator.evaluate(frame("A", wr("A", "APPROVED", "r1"), T1, T1, 1, List.of(eBefore)));
        assertEquals(expT1.explanationDigest(), replayT1.explanationDigest());
        assertEquals("e1", replayT1.blockingEdges().get(0).edgeId());

        // Commitment fence: new blocker inserted between T2 evaluation and T3 commitment -> aborted!
        var newBlocker = new IncidentEdgeRecord("e-new", "A", "C", "blocked_by", T2, null, T2, false, wr("C", "APPROVED", "rc1"), null);
        var commitFrame = frame("A", wr("A", "APPROVED", "r1"), T3, T3, 2, List.of(eAfter, newBlocker));
        DispatchEligibilityExplanation fenced = evaluator.verifyCommitmentFence(expT2, commitFrame);
        assertFalse(fenced.dependencySatisfied());
        assertTrue(fenced.nonProofReasons().contains("COMMITMENT_FENCE_MISMATCH"));
        assertEquals(1, fenced.blockingEdges().size());
        assertEquals("e-new", fenced.blockingEdges().get(0).edgeId());
    }

    @Test
    void repositoryClassInitializesCleanlyAndFailsClosedWithoutDataSource() {
        var repo = new PgDispatchEligibilityRepository(
            new org.springframework.beans.factory.support.StaticListableBeanFactory().getBeanProvider(javax.sql.DataSource.class),
            new org.springframework.beans.factory.support.StaticListableBeanFactory().getBeanProvider(com.fasterxml.jackson.databind.ObjectMapper.class)
        );
        var snap = repo.readSnapshot("11111111-1111-4111-8111-111111111111", T1, T1);
        var exp = evaluator.evaluate(snap);
        assertEquals(Disposition.NON_PROOF, exp.disposition());
        assertFalse(exp.bindingsReadable());
        assertTrue(exp.nonProofReasons().contains("READ_ERROR:DATASOURCE_UNAVAILABLE"));
    }
}
