"""Hermetic unit tests for ``solscript.operational_proof`` (OR-01 + NX-03)."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from solscript.evidence_gate import ProofFrame, Verdict
from solscript.operational_proof import (
    AuthorizedObligation,
    FollowupSnapshot,
    WorkRequestClaimRow,
    WorkRequestEdgeRow,
    WorkRequestOutcomeRow,
    WorkRequestRow,
    evaluate_nx03_synthetic,
    evaluate_or01_followups,
    evaluate_or01_synthetic,
    main,
    perturb_single_witness,
    replay_frozen_receipt,
)


def _dec30_baseline_snapshot() -> FollowupSnapshot:
    """Reproduce the Dec 30 baseline: 17 edges (13 causal, 3 blocked_by, 1 refines).

    Within the 13 causal edges from completed parents:
      - 9 completed children with matching claim/job/completed outcome
      - 3 APPROVED children without completion
      - 1 CANCELLED child without completion
    """
    requests = [WorkRequestRow("parent-0", "COMPLETED")]
    edges = []
    claims = []
    outcomes = []

    for i in range(1, 10):
        cid = f"child-done-{i}"
        requests.append(WorkRequestRow(cid, "COMPLETED"))
        edges.append(WorkRequestEdgeRow(f"edge-done-{i}", "parent-0", cid, "caused_followup"))
        claims.append(WorkRequestClaimRow(f"claim-{i}", cid, f"job-{i}", "COMPLETED"))
        outcomes.append(WorkRequestOutcomeRow(f"out-{i}", cid, f"job-{i}", "completed", claim_id=f"claim-{i}"))

    for i in range(1, 4):
        cid = f"child-approved-{i}"
        requests.append(WorkRequestRow(cid, "APPROVED"))
        edges.append(WorkRequestEdgeRow(f"edge-approved-{i}", "parent-0", cid, "caused_followup"))

    requests.append(WorkRequestRow("child-cancelled-1", "CANCELLED"))
    edges.append(WorkRequestEdgeRow("edge-cancelled-1", "parent-0", "child-cancelled-1", "caused_followup"))

    # 3 blocking edges + 1 refinement edge
    for i in range(1, 4):
        cid = f"child-block-{i}"
        requests.append(WorkRequestRow(cid, "COMPLETED"))
        edges.append(WorkRequestEdgeRow(f"edge-block-{i}", "parent-0", cid, "blocked_by"))

    requests.append(WorkRequestRow("child-refines-1", "COMPLETED"))
    edges.append(WorkRequestEdgeRow("edge-refines-1", "parent-0", "child-refines-1", "refines"))

    return FollowupSnapshot(tuple(requests), tuple(edges), tuple(claims), tuple(outcomes))


class OperationalProofTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frame = ProofFrame(
            spec_key="OR-01",
            spec_revision="1",
            subject_id="resolution.work_request_edge",
            valid_at="2026-12-30T17:00:00+00:00",
            recorded_cutoff="2026-12-31T00:00:00+00:00",
            observer="test-suite",
        )

    def test_or01_synthetic_positive_and_all_negative_patches(self) -> None:
        positive = {
            "kind": "caused_followup",
            "parent": "COMPLETED",
            "child": "COMPLETED",
            "outcome": "completed",
            "childId": "c",
            "requestId": "c",
            "claimJob": "j",
            "outcomeJob": "j",
        }
        self.assertEqual(evaluate_or01_synthetic(positive, self.frame).verdict, Verdict.SUPPORTED)

        negatives = (
            {"child": "BLOCKED", "outcome": "blocked"},
            {"kind": "refines"},
            {"kind": "blocked_by"},
            {"outcomeJob": "other"},
        )
        for patch in negatives:
            patched = dict(positive)
            patched.update(patch)
            self.assertEqual(evaluate_or01_synthetic(patched, self.frame).verdict, Verdict.REFUTED, msg=str(patch))

    def test_nx03_synthetic_positive_and_all_negative_patches(self) -> None:
        positive = {
            "subjectCount": 1,
            "assertions": 1,
            "coverage": 1,
            "keyDifferences": 0,
            "replayMatches": 1,
        }
        self.assertEqual(evaluate_nx03_synthetic(positive, self.frame).verdict, Verdict.SUPPORTED)

        negatives = (
            {"subjectCount": 0},
            {"assertions": 0},
            {"coverage": 0},
            {"keyDifferences": 1},
            {"replayMatches": 0},
        )
        for patch in negatives:
            patched = dict(positive)
            patched.update(patch)
            self.assertEqual(evaluate_nx03_synthetic(patched, self.frame).verdict, Verdict.REFUTED, msg=str(patch))

    def test_dec30_baseline_census_parity_and_double_replay(self) -> None:
        report = evaluate_or01_followups(_dec30_baseline_snapshot(), self.frame)
        self.assertEqual(report.population.total_observed, 17)
        self.assertEqual(report.population.included_count, 13)
        self.assertEqual(dict(report.excluded_by_edge_type), {"blocked_by": 3, "refines": 1})
        self.assertEqual(len(report.completed_witnessed), 9)
        self.assertEqual(len(report.approved_pending), 3)
        self.assertEqual(len(report.cancelled_without_completion), 1)
        self.assertEqual(report.key_differences, ())
        self.assertEqual(report.nx03_receipt.verdict, Verdict.SUPPORTED)
        self.assertEqual(report.duty_verdict, Verdict.UNDETERMINED)

        replay = replay_frozen_receipt(report.or01_receipt)
        self.assertTrue(replay.matches)
        self.assertEqual(replay.first.or01_receipt.read_set_digest, replay.second.or01_receipt.read_set_digest)

    def test_same_endpoints_edge_type_toggle_never_implies_blocking(self) -> None:
        base_reqs = (WorkRequestRow("p", "COMPLETED"), WorkRequestRow("c", "COMPLETED"))
        base_claims = (WorkRequestClaimRow("cl1", "c", "j1", "COMPLETED"),)
        base_outcomes = (WorkRequestOutcomeRow("o1", "c", "j1", "completed", claim_id="cl1"),)

        for non_causal in ("blocked_by", "refines", "verifies", "supersedes"):
            snap = FollowupSnapshot(
                base_reqs, (WorkRequestEdgeRow("e1", "p", "c", non_causal),), base_claims, base_outcomes
            )
            rep = evaluate_or01_followups(snap, self.frame)
            self.assertEqual(rep.population.included_count, 0)
            self.assertEqual(dict(rep.excluded_by_edge_type), {non_causal: 1})
            self.assertEqual(rep.verdict, Verdict.UNDETERMINED)

        causal_snap = FollowupSnapshot(
            base_reqs, (WorkRequestEdgeRow("e1", "p", "c", "caused_followup"),), base_claims, base_outcomes
        )
        causal_rep = evaluate_or01_followups(causal_snap, self.frame)
        self.assertEqual(causal_rep.verdict, Verdict.SUPPORTED)
        self.assertEqual(causal_rep.duty_verdict, Verdict.UNDETERMINED)

        # Duty assessed only with separately authorized obligation
        obligation = AuthorizedObligation(
            obligation_id="ob-1",
            obligor="engineer",
            beneficiary="planner",
            trigger="parent_completed",
            deadline="2026-12-31T00:00:00+00:00",
            admissible_witness="work_request_outcome",
        )
        duty_rep = evaluate_or01_followups(causal_snap, self.frame, authorized_obligation=obligation)
        self.assertEqual(duty_rep.duty_verdict, Verdict.SUPPORTED)

    def test_wrong_job_orphan_conflicting_attempts_and_outcome_dedup(self) -> None:
        reqs = (
            WorkRequestRow("p", "COMPLETED"),
            WorkRequestRow("c-wrong", "COMPLETED"),
            WorkRequestRow("c-conflict", "COMPLETED"),
            WorkRequestRow("c-dedup", "COMPLETED"),
            WorkRequestRow("p-draft", "APPROVED"),
            WorkRequestRow("c-parent-draft", "COMPLETED"),
        )
        edges = (
            WorkRequestEdgeRow("e-wrong", "p", "c-wrong", "caused_followup"),
            WorkRequestEdgeRow("e-orphan", "p", "missing-child", "caused_followup"),
            WorkRequestEdgeRow("e-conflict", "p", "c-conflict", "caused_followup"),
            WorkRequestEdgeRow("e-dedup", "p", "c-dedup", "caused_followup"),
            WorkRequestEdgeRow("e-p-draft", "p-draft", "c-parent-draft", "caused_followup"),
        )
        claims = (
            WorkRequestClaimRow("cl-w", "c-wrong", "job-expected", "COMPLETED"),
            WorkRequestClaimRow("cl-c1", "c-conflict", "job-a", "ACTIVE", claimed_at="2026-12-30T10:00:00+00:00"),
            WorkRequestClaimRow("cl-c2", "c-conflict", "job-b", "ACTIVE", claimed_at="2026-12-30T10:00:00+00:00"),
            WorkRequestClaimRow("cl-d", "c-dedup", "job-d", "COMPLETED"),
            WorkRequestClaimRow("cl-pd", "c-parent-draft", "job-pd", "COMPLETED"),
        )
        outcomes = (
            WorkRequestOutcomeRow("out-w", "c-wrong", "job-other", "completed", claim_id="cl-w"),
            # Duplicate immutable outcome ID should deduplicate cleanly
            WorkRequestOutcomeRow("out-d", "c-dedup", "job-d", "completed", claim_id="cl-d"),
            WorkRequestOutcomeRow("out-d", "c-dedup", "job-d", "completed", claim_id="cl-d"),
            WorkRequestOutcomeRow("out-pd", "c-parent-draft", "job-pd", "completed", claim_id="cl-pd"),
        )
        rep = evaluate_or01_followups(FollowupSnapshot(reqs, edges, claims, outcomes), self.frame)
        self.assertIn("e-wrong", rep.unwitnessed_wrong_job)
        self.assertIn("e-conflict", rep.conflicting_attempts)
        self.assertIn("e-dedup", rep.completed_witnessed)
        self.assertIn("e-p-draft", rep.parent_not_completed)
        self.assertTrue(any("e-orphan:orphan_missing_endpoint" == u for u in rep.population.unresolved_ids))
        self.assertEqual(rep.key_differences, ())
        self.assertEqual(rep.verdict, Verdict.CONFLICTING)

    def test_hindsight_rejection_and_reader_error(self) -> None:
        reqs = (
            WorkRequestRow("p", "COMPLETED"),
            WorkRequestRow("c", "COMPLETED"),
        )
        edges = (WorkRequestEdgeRow("e1", "p", "c", "caused_followup"),)
        claims = (WorkRequestClaimRow("cl1", "c", "j1", "COMPLETED"),)
        # Outcome recorded AFTER recorded_cutoff is excluded as hindsight
        outcomes = (WorkRequestOutcomeRow("o1", "c", "j1", "completed", recorded_at="2027-01-01T00:00:00+00:00"),)
        rep = evaluate_or01_followups(FollowupSnapshot(reqs, edges, claims, outcomes), self.frame)
        self.assertIn("e1", rep.unwitnessed_missing_outcome_or_claim)
        self.assertEqual(rep.verdict, Verdict.UNDETERMINED)

        err_rep = evaluate_or01_followups(FollowupSnapshot(reader_error="pg_disconnected"), self.frame)
        self.assertEqual(err_rep.verdict, Verdict.EVALUATION_FAILURE)

    def test_selective_single_witness_perturbation(self) -> None:
        reqs = (WorkRequestRow("p", "COMPLETED"), WorkRequestRow("c1", "COMPLETED"), WorkRequestRow("c2", "COMPLETED"))
        edges = (
            WorkRequestEdgeRow("e1", "p", "c1", "caused_followup"),
            WorkRequestEdgeRow("e2", "p", "c2", "caused_followup"),
        )
        claims = (
            WorkRequestClaimRow("cl1", "c1", "j1", "COMPLETED"),
            WorkRequestClaimRow("cl2", "c2", "j2", "COMPLETED"),
        )
        outcomes = (
            WorkRequestOutcomeRow("o1", "c1", "j1", "completed", claim_id="cl1"),
            WorkRequestOutcomeRow("o2", "c2", "j2", "completed", claim_id="cl2"),
        )
        snap = FollowupSnapshot(reqs, edges, claims, outcomes)

        def break_e1(old: FollowupSnapshot) -> FollowupSnapshot:
            return FollowupSnapshot(
                old.requests,
                old.edges,
                old.claims,
                (WorkRequestOutcomeRow("o1", "c1", "j-wrong", "completed", claim_id="cl1"), old.outcomes[1]),
            )

        pert = perturb_single_witness(snap, self.frame, "e1", break_e1)
        self.assertTrue(pert.dependent_invalidated)
        self.assertTrue(pert.independent_unchanged)

    def test_cli_snapshot_json_smoke(self) -> None:
        snap = _dec30_baseline_snapshot()
        with tempfile.TemporaryDirectory() as tmpdir:
            snap_path = Path(tmpdir) / "baseline.json"
            snap_path.write_text(
                json.dumps(
                    {
                        "requests": [asdict(r) for r in snap.requests],
                        "edges": [asdict(e) for e in snap.edges],
                        "claims": [asdict(c) for c in snap.claims],
                        "outcomes": [asdict(o) for o in snap.outcomes],
                    }
                ),
                encoding="utf-8",
            )
            rc = main(["--snapshot-json", str(snap_path), "--replay-check", "--json"])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
