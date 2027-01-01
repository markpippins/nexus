package org.nexus.solscript.commit;

import org.junit.jupiter.api.Test;
import org.nexus.solscript.commit.GovernedDispatchModels.AuthorityGrant;
import org.nexus.solscript.commit.GovernedDispatchModels.CommitOutcome;
import org.nexus.solscript.commit.GovernedDispatchModels.DispatchPolicyConfig;
import org.nexus.solscript.commit.GovernedDispatchModels.GovernedDispatchReceipt;
import org.nexus.solscript.commit.GovernedDispatchModels.GovernedDispatchRequest;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.IncidentEdgeRecord;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SnapshotFrame;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.WorkRequestSnapshot;
import org.springframework.beans.factory.support.StaticListableBeanFactory;

import javax.sql.DataSource;
import java.time.Instant;
import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

/**
 * GS-07 unit & negative-control test suite for governed dispatch commit,
 * authority enforcement, stale revision refusal, guard veto, runtime policy
 * change without rebuild, and fail-closed DB unavailability.
 */
class GovernedDispatchCommitterTest {

    private static final Instant T0 = Instant.parse("2026-12-31T12:00:00Z");
    private static final Instant T1 = Instant.parse("2026-12-31T13:00:00Z");
    private static final Instant T2 = Instant.parse("2026-12-31T14:00:00Z");

    private GovernedDispatchCommitter newCommitter(GovernedDispatchPolicyStore store) {
        return new GovernedDispatchCommitter(
            new StaticListableBeanFactory().getBeanProvider(DataSource.class),
            store
        );
    }

    private static AuthorityGrant validGrant() {
        return new AuthorityGrant("grant-1", "planner", "gestalt", T0, T2, false);
    }

    private static SnapshotFrame approvedEmptyFrame(String wrId, String rev) {
        var subj = new WorkRequestSnapshot(wrId, "APPROVED", rev, true, true, false, false, T0);
        return new SnapshotFrame(wrId, subj, T1, T1, "snap-1", "READ_COMMITTED_FOR_UPDATE", true, 0, List.of(), null);
    }

    @Test
    void commitsWhenAuthorityRevisionPolicyAndGuardAllPass() {
        var store = new GovernedDispatchPolicyStore();
        var committer = newCommitter(store);
        var req = new GovernedDispatchRequest("idem-1", "11111111-1111-4111-8111-111111111111", "r1", validGrant(), T1, T1);

        GovernedDispatchReceipt rcpt = committer.evaluatePreCommit(req, store.current(), approvedEmptyFrame(req.workRequestId(), "r1"), "run-gs07");
        assertEquals(CommitOutcome.COMMITTED, rcpt.outcome());
        assertEquals(200, rcpt.httpStatus());
        assertEquals("APPROVED", rcpt.previousStatus());
        assertEquals("DISPATCHED", rcpt.newStatus());
        assertNotNull(rcpt.receiptId());
        assertNotNull(rcpt.explanationDigest());
    }

    @Test
    void refusesExpiredOrRevokedAuthorityStaleRevisionAndBlockedGuard() {
        var store = new GovernedDispatchPolicyStore();
        var committer = newCommitter(store);
        String wrId = "11111111-1111-4111-8111-111111111111";

        // Expired authority -> 403
        var expired = new AuthorityGrant("grant-exp", "planner", "gestalt", T0, T0, false);
        var rExp = committer.evaluatePreCommit(
            new GovernedDispatchRequest("idem-exp", wrId, "r1", expired, T1, T1),
            store.current(), approvedEmptyFrame(wrId, "r1"), "intent");
        assertEquals(CommitOutcome.REFUSED_AUTHORITY, rExp.outcome());
        assertEquals(403, rExp.httpStatus());

        // Revoked authority -> 403
        var revoked = new AuthorityGrant("grant-rev", "planner", "gestalt", T0, T2, true);
        var rRev = committer.evaluatePreCommit(
            new GovernedDispatchRequest("idem-rev", wrId, "r1", revoked, T1, T1),
            store.current(), approvedEmptyFrame(wrId, "r1"), "intent");
        assertEquals(CommitOutcome.REFUSED_AUTHORITY, rRev.outcome());

        // Stale revision -> 409
        var rStale = committer.evaluatePreCommit(
            new GovernedDispatchRequest("idem-stale", wrId, "r-old", validGrant(), T1, T1),
            store.current(), approvedEmptyFrame(wrId, "r2"), "intent");
        assertEquals(CommitOutcome.REFUSED_STALE_REVISION, rStale.outcome());
        assertEquals(409, rStale.httpStatus());

        // Unresolved blocked_by guard -> 422
        var subj = new WorkRequestSnapshot(wrId, "APPROVED", "r1", true, true, false, false, T0);
        var child = new WorkRequestSnapshot("22222222-2222-4222-8222-222222222222", "DISPATCHED", "rb1", true, true, false, false, T0);
        var blocker = new IncidentEdgeRecord("e1", wrId, child.id(), "blocked_by", T0, null, T0, false, child, null);
        var blockedFrame = new SnapshotFrame(wrId, subj, T1, T1, "snap-2", "READ_COMMITTED_FOR_UPDATE", true, 1, List.of(blocker), null);
        var rBlocked = committer.evaluatePreCommit(
            new GovernedDispatchRequest("idem-blk", wrId, "r1", validGrant(), T1, T1),
            store.current(), blockedFrame, "intent");
        assertEquals(CommitOutcome.REFUSED_GUARD, rBlocked.outcome());
        assertEquals(422, rBlocked.httpStatus());
    }

    @Test
    void runtimePolicyChangeWithoutRebuildFlipsDecisionAndUnavailableDbFailsClosed() {
        var store = new GovernedDispatchPolicyStore();
        var committer = newCommitter(store);
        String wrId = "11111111-1111-4111-8111-111111111111";
        var req = new GovernedDispatchRequest("idem-pol", wrId, "r1", validGrant(), T1, T1);

        // Under v1 (requireNonEmptyIntent=false), blank intent is admitted
        assertEquals(CommitOutcome.COMMITTED,
            committer.evaluatePreCommit(req, store.current(), approvedEmptyFrame(wrId, "r1"), "").outcome());

        // Update policy metadata at runtime to v2 (requireNonEmptyIntent=true) -> refused without rebuild!
        store.update(new DispatchPolicyConfig("gs07-policy-v2", true, true, true));
        var rPol = committer.evaluatePreCommit(req, store.current(), approvedEmptyFrame(wrId, "r1"), "");
        assertEquals(CommitOutcome.REFUSED_POLICY, rPol.outcome());
        assertEquals(422, rPol.httpStatus());
        assertEquals("gs07-policy-v2", rPol.policyVersion());

        // Live commit without DataSource fails closed with 503 UNAVAILABLE
        var rUnavail = committer.commit(req);
        assertEquals(CommitOutcome.UNAVAILABLE, rUnavail.outcome());
        assertEquals(503, rUnavail.httpStatus());
    }
}
