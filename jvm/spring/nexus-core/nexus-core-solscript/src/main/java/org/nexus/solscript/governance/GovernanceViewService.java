package org.nexus.solscript.governance;

import org.nexus.solscript.dispatch.DispatchEligibilityEvaluator;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.DispatchEligibilityExplanation;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.Disposition;
import org.nexus.solscript.dispatch.DispatchEligibilityModels.SnapshotFrame;
import org.nexus.solscript.dispatch.PgDispatchEligibilityRepository;
import org.nexus.solscript.governance.GovernanceViewModels.GovernanceState;
import org.nexus.solscript.governance.GovernanceViewModels.GovernanceView;
import org.nexus.solscript.governance.GovernanceViewModels.PlanDisclosure;
import org.nexus.solscript.governance.GovernanceViewModels.ReceiptSummary;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Service;

import javax.sql.DataSource;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.List;
import java.util.UUID;

/**
 * Projects a single traceable Throttler governance view for a WorkRequest:
 * request context, explicit missing-plan disclosure, dependency explanation,
 * authorized next actions, and durable committed receipt.
 */
@Service
public class GovernanceViewService {

    private final ObjectProvider<DataSource> dataSourceProvider;
    private final ObjectProvider<PgDispatchEligibilityRepository> repoProvider;
    private final DispatchEligibilityEvaluator evaluator = new DispatchEligibilityEvaluator();

    @Autowired
    public GovernanceViewService(
        ObjectProvider<DataSource> dataSourceProvider,
        ObjectProvider<PgDispatchEligibilityRepository> repoProvider
    ) {
        this.dataSourceProvider = dataSourceProvider;
        this.repoProvider = repoProvider;
    }

    public GovernanceView buildView(String workRequestId, Instant validAt, Instant recordedCutoff) {
        Instant at = validAt != null ? validAt : Instant.now();
        Instant cutoff = recordedCutoff != null ? recordedCutoff : at;

        PgDispatchEligibilityRepository repo = repoProvider != null ? repoProvider.getIfAvailable() : null;
        SnapshotFrame frame = repo != null
            ? repo.readSnapshot(workRequestId, at, cutoff)
            : new SnapshotFrame(workRequestId, null, at, cutoff, null, "NONE", false, -1, List.of(), "DATASOURCE_UNAVAILABLE");

        DispatchEligibilityExplanation exp = evaluator.evaluate(frame);

        String title = null;
        String planId = null;
        ReceiptSummary latestReceipt = null;
        DataSource ds = dataSourceProvider != null ? dataSourceProvider.getIfAvailable() : null;
        if (ds != null) {
            try {
                UUID uuid = UUID.fromString(workRequestId);
                try (Connection conn = ds.getConnection()) {
                    try (PreparedStatement ps = conn.prepareStatement(
                        "SELECT title, plan_id FROM resolution.work_request WHERE id = ? LIMIT 1"
                    )) {
                        ps.setObject(1, uuid);
                        try (ResultSet rs = ps.executeQuery()) {
                            if (rs.next()) {
                                title = rs.getString("title");
                                planId = rs.getString("plan_id");
                            }
                        }
                    }
                    try (PreparedStatement ps = conn.prepareStatement(
                        "SELECT id, idempotency_key, producer_id, created_at "
                            + "FROM resolution.receipt "
                            + "WHERE refs->>'workRequestId' = ? "
                            + "ORDER BY created_at DESC LIMIT 1"
                    )) {
                        ps.setString(1, workRequestId);
                        try (ResultSet rs = ps.executeQuery()) {
                            if (rs.next()) {
                                Timestamp ts = rs.getTimestamp("created_at");
                                latestReceipt = new ReceiptSummary(
                                    rs.getString("id"),
                                    rs.getString("idempotency_key"),
                                    rs.getString("producer_id"),
                                    ts != null ? ts.toInstant() : null
                                );
                            }
                        }
                    }
                }
            } catch (IllegalArgumentException | SQLException ignored) {
                // Fail-closed: explanation already captures unreadable state
            }
        }

        String businessStatus = frame.subject() != null && frame.subject().exists()
            ? frame.subject().businessStatus() : null;

        return projectView(workRequestId, title, businessStatus, planId, exp, latestReceipt, at);
    }

    /**
     * Pure projection helper (unit-testable without live JDBC).
     */
    public GovernanceView projectView(
        String workRequestId,
        String title,
        String businessStatus,
        String planId,
        DispatchEligibilityExplanation exp,
        ReceiptSummary latestReceipt,
        Instant evaluatedAt
    ) {
        // Explicit disclosure of missing plan (never invent a plan!)
        PlanDisclosure plan = (planId != null && !planId.isBlank())
            ? new PlanDisclosure(true, planId, "Linked to originating plan " + planId)
            : new PlanDisclosure(false, null, "MISSING_PLAN: No originating plan_id is linked to this WorkRequest");

        GovernanceState state;
        List<String> nextActions;
        if ("DISPATCHED".equalsIgnoreCase(businessStatus) || "COMPLETED".equalsIgnoreCase(businessStatus)) {
            state = GovernanceState.COMMITTED;
            nextActions = List.of();
        } else if (exp.disposition() == Disposition.NON_PROOF) {
            state = GovernanceState.UNKNOWN;
            nextActions = List.of();
        } else if (exp.disposition() == Disposition.VETOED) {
            state = GovernanceState.BLOCKED;
            nextActions = List.of();
        } else if ("APPROVED".equalsIgnoreCase(businessStatus) && exp.dependencySatisfied()) {
            state = GovernanceState.PENDING;
            nextActions = List.of("DISPATCH");
        } else {
            state = GovernanceState.REFUSED;
            nextActions = List.of();
        }

        List<String> blockerIds = exp.blockingEdges().stream().map(e -> e.edgeId()).toList();
        return new GovernanceView(
            workRequestId,
            title,
            businessStatus,
            exp.subjectRevision(),
            state,
            plan,
            nextActions,
            false,
            exp.ruleVersion(),
            exp.policyDigest(),
            exp.explanationDigest(),
            exp.snapshotId(),
            blockerIds,
            exp.nonProofReasons(),
            latestReceipt,
            evaluatedAt
        );
    }
}
