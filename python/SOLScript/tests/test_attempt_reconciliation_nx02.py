"""Hermetic unit tests for ``solscript.attempt_reconciliation`` (NX-02)."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from solscript.attempt_reconciliation import (
    AttemptClaimRow,
    AttemptEdgeRow,
    AttemptOutcomeRow,
    AttemptRequestRow,
    AttemptSnapshot,
    HarnessJobRow,
    evaluate_nx02_attempts,
    evaluate_nx02_synthetic,
    main,
    perturb_single_witness,
    replay_frozen_receipt,
)
from solscript.evidence_gate import ProofFrame, Verdict


def _baseline_31_claims_snapshot() -> AttemptSnapshot:
    """Reproduce the Dec 30 31-claim baseline:
    - 23 COMPLETED claims with matching 'completed' outcome
    - 3 RELEASED (outcome_blocked) claims with matching 'blocked' outcome
    - 5 terminal reason-only claims (2 job_cancelled, 1 job_failed, 1 job_timed_out, 1 lease_expired)
    """
    requests = []
    claims = []
    outcomes = []
    eligible = []

    for i in range(1, 24):
        rid, cid, jid = f"req-ok-{i}", f"cl-ok-{i}", f"job-ok-{i}"
        requests.append(AttemptRequestRow(rid, f"Task {i}", "COMPLETED"))
        claims.append(AttemptClaimRow(cid, rid, "engineer", "COMPLETED", jid, claimed_at=f"2026-12-20T00:00:{i:02d}+00:00"))
        outcomes.append(AttemptOutcomeRow(f"out-ok-{i}", rid, cid, jid, "engineer", "completed"))
        eligible.append((rid, "engineer"))

    for i in range(1, 4):
        rid, cid, jid = f"req-blk-{i}", f"cl-blk-{i}", f"job-blk-{i}"
        requests.append(AttemptRequestRow(rid, f"Blocked {i}", "APPROVED"))
        claims.append(
            AttemptClaimRow(cid, rid, "engineer", "RELEASED", jid, release_reason="outcome_blocked", claimed_at=f"2026-12-21T00:00:{i:02d}+00:00")
        )
        outcomes.append(AttemptOutcomeRow(f"out-blk-{i}", rid, cid, jid, "engineer", "blocked"))
        eligible.append((rid, "engineer"))

    reason_cases = (
        ("req-can-1", "cl-can-1", "job-can-1", "CANCELLED", "RELEASED", "job_cancelled"),
        ("req-can-2", "cl-can-2", "job-can-2", "CANCELLED", "RELEASED", "job_cancelled"),
        ("req-fail-1", "cl-fail-1", "job-fail-1", "APPROVED", "RELEASED", "job_failed"),
        ("req-to-1", "cl-to-1", "job-to-1", "APPROVED", "RELEASED", "job_timed_out"),
        ("req-exp-1", "cl-exp-1", "job-exp-1", "APPROVED", "EXPIRED", "lease_expired"),
    )
    for idx, (rid, cid, jid, rstat, cstat, reason) in enumerate(reason_cases, start=1):
        requests.append(AttemptRequestRow(rid, f"Adverse {idx}", rstat))
        claims.append(
            AttemptClaimRow(cid, rid, "engineer", cstat, jid, release_reason=reason, claimed_at=f"2026-12-22T00:00:{idx:02d}+00:00")
        )
        eligible.append((rid, "engineer"))

    return AttemptSnapshot(tuple(requests), tuple(claims), tuple(outcomes), (), (), tuple(eligible))


class AttemptReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frame = ProofFrame(
            spec_key="NX-02",
            spec_revision="1",
            subject_id="resolution.work_request_claim",
            valid_at="2026-12-30T15:26:00+00:00",
            recorded_cutoff="2026-12-31T00:00:00+00:00",
            observer="test-suite",
        )

    def test_nx02_synthetic_positive_and_all_negative_patches(self) -> None:
        positive = {
            "matchingJob": 1,
            "terminalWitnesses": 1,
            "unexplainedTransitions": 0,
            "responsibilityAccounted": 1,
        }
        self.assertEqual(evaluate_nx02_synthetic(positive, self.frame).verdict, Verdict.SUPPORTED)

        negatives = (
            {"terminalWitnesses": 0},
            {"terminalWitnesses": 2},
            {"matchingJob": 0},
            {"responsibilityAccounted": 0},
        )
        for patch in negatives:
            patched = dict(positive)
            patched.update(patch)
            self.assertEqual(evaluate_nx02_synthetic(patched, self.frame).verdict, Verdict.REFUTED, msg=str(patch))

    def test_baseline_31_claims_separation_parity_and_double_replay(self) -> None:
        rep = evaluate_nx02_attempts(_baseline_31_claims_snapshot(), self.frame)
        self.assertEqual(rep.population.total_observed, 31)
        self.assertEqual(len(rep.settled_authorized), 23)
        self.assertEqual(len(rep.adverse_outcome_backed), 3)
        self.assertEqual(len(rep.adverse_reason_only), 5)
        self.assertEqual(
            dict(rep.reason_only_breakdown),
            {"job_cancelled": 2, "job_failed": 1, "job_timed_out": 1, "lease_expired": 1},
        )
        self.assertEqual(rep.missing_or_conflicting, ())
        self.assertEqual(rep.key_differences, ())
        self.assertEqual(rep.verdict, Verdict.SUPPORTED)

        # Reason-only cancellations NEVER discharge an obligation
        for audit in rep.audits:
            if audit.claim_id.startswith("cl-can-"):
                self.assertFalse(audit.obligation_discharged)
                self.assertEqual(audit.bucket, "adverse_reason_only")
                self.assertEqual(audit.next_permissible_decision, "reaffirm_or_close_with_authorized_waiver")
            if audit.claim_id in ("cl-fail-1", "cl-to-1", "cl-exp-1"):
                self.assertTrue(audit.retry_eligible)
                self.assertEqual(audit.accountable_owner, "engineer")

        replay = replay_frozen_receipt(rep.receipt)
        self.assertTrue(replay.matches)

    def test_timeout_then_late_result_produces_conflict_without_double_credit(self) -> None:
        snap = AttemptSnapshot(
            requests=(AttemptRequestRow("r1", "Work", "APPROVED"),),
            claims=(AttemptClaimRow("c1", "r1", "engineer", "RELEASED", "j1", release_reason="job_timed_out"),),
            outcomes=(AttemptOutcomeRow("o1", "r1", "c1", "j1", "engineer", "completed"),),
            jobs=(HarnessJobRow("j1", "engineer", "timed_out"),),
            eligible_roles=(("r1", "engineer"),),
        )
        rep = evaluate_nx02_attempts(snap, self.frame)
        self.assertEqual(rep.verdict, Verdict.CONFLICTING)
        self.assertEqual(rep.settled_authorized, ())
        self.assertIn("c1", rep.missing_or_conflicting)
        self.assertFalse(rep.audits[0].obligation_discharged)
        self.assertEqual(rep.key_differences, ())

    def test_duplicate_delivery_deduplicated_vs_two_distinct_outcomes_conflicting(self) -> None:
        # Same immutable outcome ID repeated -> deduplicated, single credit
        snap_dup = AttemptSnapshot(
            requests=(AttemptRequestRow("r1", "Work", "COMPLETED"),),
            claims=(AttemptClaimRow("c1", "r1", "engineer", "COMPLETED", "j1"),),
            outcomes=(
                AttemptOutcomeRow("o1", "r1", "c1", "j1", "engineer", "completed"),
                AttemptOutcomeRow("o1", "r1", "c1", "j1", "engineer", "completed"),
            ),
            eligible_roles=(("r1", "engineer"),),
        )
        rep_dup = evaluate_nx02_attempts(snap_dup, self.frame)
        self.assertEqual(rep_dup.verdict, Verdict.SUPPORTED)
        self.assertEqual(rep_dup.settled_authorized, ("c1",))

        # Two distinct outcome IDs on same claim -> conflicting, zero double credit
        snap_two = AttemptSnapshot(
            requests=(AttemptRequestRow("r1", "Work", "COMPLETED"),),
            claims=(AttemptClaimRow("c1", "r1", "engineer", "COMPLETED", "j1"),),
            outcomes=(
                AttemptOutcomeRow("o1", "r1", "c1", "j1", "engineer", "completed"),
                AttemptOutcomeRow("o2", "r1", "c1", "j1", "engineer", "completed"),
            ),
            eligible_roles=(("r1", "engineer"),),
        )
        rep_two = evaluate_nx02_attempts(snap_two, self.frame)
        self.assertEqual(rep_two.verdict, Verdict.CONFLICTING)
        self.assertEqual(rep_two.settled_authorized, ())

    def test_typed_handoff_preserves_prior_request_and_never_matches_by_title(self) -> None:
        # Same title without typed edge -> NOT matched as replacement
        snap_title_only = AttemptSnapshot(
            requests=(
                AttemptRequestRow("r-old", "Identical Title", "APPROVED"),
                AttemptRequestRow("r-other", "Identical Title", "COMPLETED"),
            ),
            claims=(AttemptClaimRow("c-old", "r-old", "engineer", "RELEASED", "j-old", release_reason="job_failed"),),
            eligible_roles=(("r-old", "engineer"),),
        )
        rep_title = evaluate_nx02_attempts(snap_title_only, self.frame)
        self.assertIsNone(rep_title.audits[0].replacement_request_id)
        self.assertTrue(rep_title.audits[0].retry_eligible)

        # Typed 'supersedes' edge -> matched as replacement, prevents duplicate recovery
        snap_typed = AttemptSnapshot(
            requests=(
                AttemptRequestRow("r-old", "Old", "APPROVED"),
                AttemptRequestRow("r-new", "Different Title", "APPROVED"),
            ),
            claims=(AttemptClaimRow("c-old", "r-old", "engineer", "RELEASED", "j-old", release_reason="job_failed"),),
            edges=(AttemptEdgeRow("e-sup", "r-new", "r-old", "supersedes"),),
            eligible_roles=(("r-old", "engineer"), ("r-new", "architect")),
        )
        rep_typed = evaluate_nx02_attempts(snap_typed, self.frame)
        self.assertEqual(rep_typed.audits[0].replacement_request_id, "r-new")
        self.assertFalse(rep_typed.audits[0].retry_eligible)
        self.assertEqual(rep_typed.recovery_awaiting_owner, ())

    def test_routing_gap_and_reader_error(self) -> None:
        snap_gap = AttemptSnapshot(
            requests=(AttemptRequestRow("r1", "Orphan", "APPROVED"),),
            claims=(AttemptClaimRow("c1", "r1", "", "RELEASED", "j1", release_reason="job_failed"),),
        )
        rep_gap = evaluate_nx02_attempts(snap_gap, self.frame)
        self.assertEqual(rep_gap.audits[0].routing_gap, "missing_eligible_role_routing_gap")
        self.assertEqual(rep_gap.verdict, Verdict.REFUTED)

        err_rep = evaluate_nx02_attempts(AttemptSnapshot(reader_error="pg_unavailable"), self.frame)
        self.assertEqual(err_rep.verdict, Verdict.EVALUATION_FAILURE)

    def test_outcome_role_mismatch_and_ineligible_role_refuse_settlement(self) -> None:
        """Regression test for Architect 76eeb88c NX-02 standalone role-alignment gap."""
        snap_ok = AttemptSnapshot(
            (AttemptRequestRow("w", "test", "COMPLETED"),),
            (AttemptClaimRow("a", "w", "engineer", "COMPLETED", "j"),),
            (AttemptOutcomeRow("o", "w", "a", "j", "engineer", "completed"),),
            eligible_roles=(("w", "engineer"),),
        )
        rep_ok = evaluate_nx02_attempts(snap_ok, self.frame)
        self.assertEqual(rep_ok.verdict, Verdict.SUPPORTED)
        self.assertEqual(rep_ok.settled_authorized, ("a",))
        self.assertTrue(rep_ok.audits[0].obligation_discharged)

        # Changing outcome role alone to planner must NOT remain settled_authorized or obligation_discharged
        snap_mismatch = AttemptSnapshot(
            (AttemptRequestRow("w", "test", "COMPLETED"),),
            (AttemptClaimRow("a", "w", "engineer", "COMPLETED", "j"),),
            (AttemptOutcomeRow("o", "w", "a", "j", "planner", "completed"),),
            eligible_roles=(("w", "engineer"),),
        )
        rep_mm = evaluate_nx02_attempts(snap_mismatch, self.frame)
        self.assertEqual(rep_mm.verdict, Verdict.CONFLICTING)
        self.assertEqual(rep_mm.settled_authorized, ())
        self.assertEqual(rep_mm.missing_or_conflicting, ("a",))
        self.assertFalse(rep_mm.audits[0].obligation_discharged)
        self.assertEqual(rep_mm.key_differences, ())
        self.assertTrue(replay_frozen_receipt(rep_mm.receipt).matches)

        # Claim + outcome both using an ineligible role when eligible_roles is present -> CONFLICTING
        snap_ineligible = AttemptSnapshot(
            (AttemptRequestRow("w", "test", "COMPLETED"),),
            (AttemptClaimRow("a", "w", "planner", "COMPLETED", "j"),),
            (AttemptOutcomeRow("o", "w", "a", "j", "planner", "completed"),),
            eligible_roles=(("w", "engineer"),),
        )
        rep_in = evaluate_nx02_attempts(snap_ineligible, self.frame)
        self.assertEqual(rep_in.verdict, Verdict.CONFLICTING)
        self.assertEqual(rep_in.settled_authorized, ())
        self.assertFalse(rep_in.audits[0].obligation_discharged)

    def test_selective_perturbation_and_cli_smoke(self) -> None:
        snap = AttemptSnapshot(
            requests=(AttemptRequestRow("r1", "A", "COMPLETED"), AttemptRequestRow("r2", "B", "COMPLETED")),
            claims=(
                AttemptClaimRow("c1", "r1", "engineer", "COMPLETED", "j1"),
                AttemptClaimRow("c2", "r2", "engineer", "COMPLETED", "j2"),
            ),
            outcomes=(
                AttemptOutcomeRow("o1", "r1", "c1", "j1", "engineer", "completed"),
                AttemptOutcomeRow("o2", "r2", "c2", "j2", "engineer", "completed"),
            ),
            eligible_roles=(("r1", "engineer"), ("r2", "engineer")),
        )

        def break_c1(old: AttemptSnapshot) -> AttemptSnapshot:
            return AttemptSnapshot(
                old.requests,
                old.claims,
                (AttemptOutcomeRow("o1", "r1", "c1", "j-mismatch", "engineer", "completed"), old.outcomes[1]),
                old.edges,
                old.jobs,
                old.eligible_roles,
            )

        pert = perturb_single_witness(snap, self.frame, "c1", break_c1)
        self.assertTrue(pert.dependent_invalidated)
        self.assertTrue(pert.independent_unchanged)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "nx02.json"
            b = _baseline_31_claims_snapshot()
            p.write_text(
                json.dumps(
                    {
                        "requests": [asdict(x) for x in b.requests],
                        "claims": [asdict(x) for x in b.claims],
                        "outcomes": [asdict(x) for x in b.outcomes],
                        "edges": [],
                        "jobs": [],
                        "eligible_roles": [list(x) for x in b.eligible_roles],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(main(["--snapshot-json", str(p), "--replay-check", "--json"]), 0)


if __name__ == "__main__":
    unittest.main()
