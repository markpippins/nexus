"""Hermetic unit tests for ``solscript.intent_realization_proof`` (OR-02 + NX-05)."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

from solscript.evidence_gate import ProofFrame, Verdict
from solscript.intent_realization_proof import (
    AttestationRow,
    CapabilitySatisfactionRow,
    CriterionLink,
    EquivalentWorkRow,
    IdentityClaimRow,
    IntentCriterionCandidate,
    InterpretationRow,
    NX05CandidateInput,
    NebulaPlanRow,
    OR02Snapshot,
    PlanClaimRow,
    PlanCorrespondence,
    PlanCriterion,
    PlanOutcomeRow,
    PlanWorkRequestRow,
    ResolutionPlanRow,
    RoleGrantRow,
    SourceObservationRow,
    deduplicate_transcript_candidates,
    evaluate_nx05_candidate,
    evaluate_nx05_raw_predicate,
    evaluate_or02_plan,
    evaluate_or02_raw_predicate,
    main,
    perturb_intent_census,
    replay_frozen_or02_receipt,
    source_text_hash,
)


class IntentRealizationProofTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frame = ProofFrame(
            spec_key="OR-02",
            spec_revision="1",
            subject_id="plan:8261685",
            valid_at="2026-12-30T15:26:00+00:00",
            recorded_cutoff="2026-12-31T00:00:00+00:00",
            observer="test-suite",
        )

    def _passing_or02_snapshot(self) -> OR02Snapshot:
        return OR02Snapshot(
            nebula_plans=(NebulaPlanRow("neb-1", "8261685", "NX-01", "completed"),),
            resolution_plans=(ResolutionPlanRow("res-1", "8261685", "NX-01", "completed"),),
            correspondences=(PlanCorrespondence("8261685", "neb-1", "res-1", approved=True),),
            criteria=(
                PlanCriterion("c1", "8261685", "Scope bound", mandatory=True, expected_artifact_revision="sha-1"),
                PlanCriterion("c2", "8261685", "Tests pass", mandatory=True, expected_artifact_revision="sha-1"),
                PlanCriterion("c-opt", "8261685", "Optional note", mandatory=False),
            ),
            links=(
                CriterionLink("c1", "wr-1", "out-1", "att-1", artifact_revision="sha-1"),
                CriterionLink("c2", "wr-2", "out-2", "att-2", artifact_revision="sha-1"),
            ),
            work_requests=(
                PlanWorkRequestRow("wr-1", "Implement scope", "COMPLETED", plan_id="8261685"),
                PlanWorkRequestRow("wr-2", "Verify tests", "COMPLETED", plan_id="8261685"),
            ),
            claims=(
                PlanClaimRow("cl-1", "wr-1", "job-1", "COMPLETED"),
                PlanClaimRow("cl-2", "wr-2", "job-2", "COMPLETED"),
            ),
            outcomes=(
                PlanOutcomeRow("out-1", "wr-1", "cl-1", "job-1", "completed"),
                PlanOutcomeRow("out-2", "wr-2", "cl-2", "job-2", "completed"),
            ),
            attestations=(
                AttestationRow("att-1", "wr-1", "attestation", "engineer", "tester", ("pytest 18/18",)),
                AttestationRow("att-2", "wr-2", "attestation", "engineer", "tester", ("vitest 18/18",)),
            ),
            roles=(
                RoleGrantRow("tester", can_verify_work_requests=True),
                RoleGrantRow("engineer", can_verify_work_requests=False),
            ),
        )

    def test_or02_and_nx05_synthetic_positive_and_all_negative_patches(self) -> None:
        or02_pos = {"failed": 0, "passed": 2, "covered": 2, "required": 2}
        self.assertEqual(evaluate_or02_raw_predicate(or02_pos, self.frame).verdict, Verdict.SUPPORTED)
        for patch in ({"failed": 1, "passed": 1}, {"passed": 0, "covered": 0, "required": 0}, {"passed": 1, "covered": 1}):
            p = dict(or02_pos)
            p.update(patch)
            self.assertEqual(evaluate_or02_raw_predicate(p, self.frame).verdict, Verdict.REFUTED, msg=str(patch))

        nx05_pos = {"unmet": 1, "grounded": 1, "scopeComplete": 1, "identitySettled": 1, "equivalentActive": 0}
        self.assertEqual(evaluate_nx05_raw_predicate(nx05_pos, self.frame).verdict, Verdict.SUPPORTED)
        for patch in ({"grounded": 0}, {"identitySettled": 0}, {"unmet": 0}, {"equivalentActive": 1}, {"scopeComplete": 0}):
            p = dict(nx05_pos)
            p.update(patch)
            self.assertEqual(evaluate_nx05_raw_predicate(p, self.frame).verdict, Verdict.REFUTED, msg=str(patch))

    def test_or02_missing_correspondence_8261678_and_census_61_vs_55(self) -> None:
        neb_plans = tuple(
            NebulaPlanRow(f"neb-{i}", f"8261{100 + i}", f"Plan {i}", "completed" if i <= 15 else "pending")
            for i in range(1, 61)
        ) + (NebulaPlanRow("neb-8261678", "8261678", "First WorkRequest proof", "completed"),)
        res_plans = tuple(
            ResolutionPlanRow(f"res-{i}", f"8261{100 + i}", f"Plan {i}", "pending")
            for i in range(1, 56)
        )
        # Similarly titled completed WorkRequest must NOT authorize correspondence for 8261678
        snap = OR02Snapshot(
            nebula_plans=neb_plans,
            resolution_plans=res_plans,
            correspondences=(PlanCorrespondence("8261678", "neb-8261678", None, approved=False, title_matched_only=True),),
            work_requests=(PlanWorkRequestRow("wr-title", "First WorkRequest proof", "COMPLETED"),),
        )
        rep = evaluate_or02_plan(snap, self.frame, plan_number="8261678")
        self.assertEqual(rep.solscript_verdict, Verdict.UNDETERMINED)
        self.assertEqual(rep.nebula_plan_id, "neb-8261678")
        self.assertIsNone(rep.resolution_plan_id)
        self.assertEqual(rep.census.nebula_count, 61)
        self.assertEqual(rep.census.resolution_count, 55)
        self.assertEqual(rep.census.number_matches, 55)
        self.assertEqual(rep.census.absent_in_resolution, 6)
        self.assertEqual(rep.census.status_differences, 15)

    def test_or02_witness_gates_duplicate_self_attestation_stale_zero_and_status_mismatch(self) -> None:
        snap = self._passing_or02_snapshot()
        ok = evaluate_or02_plan(snap, self.frame, plan_number="8261685")
        self.assertEqual(ok.solscript_verdict, Verdict.SUPPORTED)
        self.assertFalse(ok.status_mismatch)
        self.assertFalse(ok.criterion_failure)
        self.assertEqual(ok.key_differences, ())
        self.assertTrue(replay_frozen_or02_receipt(ok.receipt).matches)

        # Duplicate witness reuse across two criteria -> second rejected -> UNDETERMINED + status_mismatch=True
        dup_snap = replace(snap, links=(
            CriterionLink("c1", "wr-1", "out-1", "att-1", artifact_revision="sha-1"),
            CriterionLink("c2", "wr-1", "out-1", "att-1", artifact_revision="sha-1"),
        ))
        dup_rep = evaluate_or02_plan(dup_snap, self.frame, plan_number="8261685")
        self.assertEqual(dup_rep.solscript_verdict, Verdict.UNDETERMINED)
        self.assertTrue(dup_rep.status_mismatch)
        self.assertFalse(dup_rep.criterion_failure)

        # Self-attestation rejected -> UNDETERMINED
        self_att = replace(snap, attestations=(
            AttestationRow("att-1", "wr-1", "attestation", "engineer", "engineer", ("self ok",)),
            snap.attestations[1],
        ))
        self.assertEqual(evaluate_or02_plan(self_att, self.frame, plan_number="8261685").solscript_verdict, Verdict.UNDETERMINED)

        # Stale build / artifact revision mismatch -> UNDETERMINED
        stale_rev = replace(snap, links=(
            CriterionLink("c1", "wr-1", "out-1", "att-1", artifact_revision="sha-old"),
            snap.links[1],
        ))
        self.assertEqual(evaluate_or02_plan(stale_rev, self.frame, plan_number="8261685").solscript_verdict, Verdict.UNDETERMINED)

        # Zero mandatory criteria -> UNDETERMINED (never vacuous support)
        zero_crit = replace(snap, criteria=(PlanCriterion("c-opt", "8261685", "Opt", mandatory=False),))
        self.assertEqual(evaluate_or02_plan(zero_crit, self.frame, plan_number="8261685").solscript_verdict, Verdict.UNDETERMINED)

        # Decisive criterion failure -> REFUTED with criterion_failure=True
        fail_out = replace(snap, outcomes=(
            PlanOutcomeRow("out-1", "wr-1", "cl-1", "job-1", "failed"),
            snap.outcomes[1],
        ))
        fail_rep = evaluate_or02_plan(fail_out, self.frame, plan_number="8261685")
        self.assertEqual(fail_rep.solscript_verdict, Verdict.REFUTED)
        self.assertTrue(fail_rep.criterion_failure)

    def test_nx05_pr1351_positive_lead_controls_dedup_and_selective_invalidation(self) -> None:
        source_a = "Transcript A: We must ensure procedure cache self-heals on Redis flush and all boot probes pass."
        obs_a = SourceObservationRow("obs-a", source_text_hash(source_a), source_a)
        interp_a = InterpretationRow("int-a", "obs-a", "procedure cache self-heals on Redis flush", "boot-resilience")

        # PR #1351 witnesses procedure availability, while remaining boot criterion is demonstrably unmet and stale provider is unknown
        cand_a = NX05CandidateInput(
            candidate_id="cand-boot",
            asset_id="asset-boot",
            observation=obs_a,
            interpretation=interp_a,
            identity_claims=(IdentityClaimRow("ic-1", "asset-boot", "canon-boot", "identity", "resolved", "architect"),),
            criteria=(
                IntentCriterionCandidate("crit-pr1351", "Procedure availability (#1351)", independent_observation_state="witnessed", evidence_ids=("pr#1351",)),
                IntentCriterionCandidate("crit-boot-all", "All boot invariants", independent_observation_state="demonstrably_unmet", evidence_ids=("probe-boot-2",)),
                IntentCriterionCandidate(
                    "crit-shrapnel-stale",
                    "Stale provider control",
                    capability_row=CapabilitySatisfactionRow("cap-1", "has-active-shrapnel-protocol", "satisfied-stale", "2026-12-21T04:20:02+00:00"),
                ),
            ),
            equivalent_works=(),
            scope_complete=True,
        )

        # Unresolved control: 8261678 with only an OPEN identity claim -> NOT planner-eligible
        source_b = "Transcript B: Verify plan 8261678 correspondence before recommending follow-up."
        obs_b = SourceObservationRow("obs-b", source_text_hash(source_b), source_b)
        cand_b = NX05CandidateInput(
            candidate_id="cand-8261678",
            asset_id="asset-8261678",
            observation=obs_b,
            interpretation=InterpretationRow("int-b", "obs-b", "plan 8261678 correspondence", "plan-8261678"),
            identity_claims=(IdentityClaimRow("ic-open", "asset-8261678", "canon-8261678", "identity", "open", None),),
            criteria=(IntentCriterionCandidate("crit-8261678", "Plan 8261678", independent_observation_state="demonstrably_unmet"),),
        )

        rep_a = evaluate_nx05_candidate(cand_a, self.frame)
        self.assertTrue(rep_a.grounded)
        self.assertTrue(rep_a.planner_eligible)
        self.assertEqual(rep_a.solscript_verdict, Verdict.SUPPORTED)
        self.assertEqual(rep_a.counts_by_class, {"witnessed": 1, "demonstrably_unmet": 1, "conflicting": 0, "unknown": 1})
        self.assertEqual(rep_a.key_differences, ())

        rep_b = evaluate_nx05_candidate(cand_b, self.frame)
        self.assertFalse(rep_b.planner_eligible)
        self.assertEqual(rep_b.solscript_verdict, Verdict.UNDETERMINED)

        # Replay same transcript without duplicate claims
        deduped = deduplicate_transcript_candidates([rep_a, evaluate_nx05_candidate(cand_a, self.frame)])
        self.assertEqual(len(deduped), 1)

        # Selective invalidation: (1) change source text -> breaks raw_hash, reopens ONLY cand-boot
        p_text = perturb_intent_census(
            [cand_a, cand_b],
            self.frame,
            "cand-boot",
            lambda c: replace(c, observation=SourceObservationRow("obs-a", c.observation.raw_hash, "Modified text without quote")),
        )
        self.assertEqual(p_text.invalidated_ids, ("cand-boot",))
        self.assertEqual(p_text.unaffected_ids, ("cand-8261678",))

        # (2) retract interpretation -> reopens ONLY cand-boot
        p_retract = perturb_intent_census(
            [cand_a, cand_b],
            self.frame,
            "cand-boot",
            lambda c: replace(c, interpretation=replace(c.interpretation, retracted=True)),
        )
        self.assertEqual(p_retract.invalidated_ids, ("cand-boot",))
        self.assertEqual(p_retract.unaffected_ids, ("cand-8261678",))

        # (3) expire evidence -> reopens ONLY cand-boot
        p_expire = perturb_intent_census(
            [cand_a, cand_b],
            self.frame,
            "cand-boot",
            lambda c: replace(
                c,
                criteria=(
                    c.criteria[0],
                    IntentCriterionCandidate("crit-boot-all", "All boot invariants", independent_observation_state="demonstrably_unmet", evidence_expires_at="2026-12-29T00:00:00+00:00"),
                    c.criteria[2],
                ),
            ),
        )
        self.assertEqual(p_expire.invalidated_ids, ("cand-boot",))
        self.assertEqual(p_expire.unaffected_ids, ("cand-8261678",))

    def test_nx05_architect_76eeb88c_source_binding_and_dual_time_boundaries(self) -> None:
        """Regression test for Architect 76eeb88c NX-05 source/revision and time-boundary gaps."""
        text = "a test of intent"
        base = NX05CandidateInput(
            "cand",
            "a",
            SourceObservationRow("obs", source_text_hash(text), text),
            InterpretationRow("i", "obs", "test of intent", "x"),
            (IdentityClaimRow("ic", "a", "canonical", "identity", "resolved", "architect"),),
            (IntentCriterionCandidate("id", "criterion", independent_observation_state="demonstrably_unmet", evidence_ids=("probe",)),),
        )
        r_base = evaluate_nx05_candidate(base, self.frame)
        self.assertTrue(r_base.grounded)
        self.assertTrue(r_base.planner_eligible)

        # 1. Mismatched interpretation.observation_id -> ungrounded & NOT planner_eligible
        r_wrong_src = evaluate_nx05_candidate(
            replace(base, interpretation=replace(base.interpretation, observation_id="other")),
            self.frame,
        )
        self.assertFalse(r_wrong_src.grounded)
        self.assertFalse(r_wrong_src.planner_eligible)
        self.assertEqual(r_wrong_src.solscript_verdict, Verdict.UNDETERMINED)

        # 2. Future observation.observed_at beyond frame.valid_at / recorded_cutoff -> ungrounded & NOT planner_eligible
        r_future_obs = evaluate_nx05_candidate(
            replace(base, observation=replace(base.observation, observed_at="2030-01-01T00:00:00+00:00")),
            self.frame,
        )
        self.assertFalse(r_future_obs.grounded)
        self.assertFalse(r_future_obs.planner_eligible)
        self.assertEqual(r_future_obs.solscript_verdict, Verdict.UNDETERMINED)

        # 3. Observation after valid_at even if before recorded_cutoff -> ungrounded & NOT planner_eligible
        r_after_valid = evaluate_nx05_candidate(
            replace(base, observation=replace(base.observation, observed_at="2026-12-30T20:00:00+00:00")),
            self.frame,
        )
        self.assertFalse(r_after_valid.grounded)
        self.assertFalse(r_after_valid.planner_eligible)

        # 4. Future interpretation.recorded_at -> ungrounded & NOT planner_eligible
        r_future_interp = evaluate_nx05_candidate(
            replace(base, interpretation=replace(base.interpretation, recorded_at="2030-01-01T00:00:00+00:00")),
            self.frame,
        )
        self.assertFalse(r_future_interp.grounded)
        self.assertFalse(r_future_interp.planner_eligible)

        # 5. Future capability provider PASS must NOT be classified witnessed
        r_future_cap = evaluate_nx05_candidate(
            replace(
                base,
                criteria=(
                    IntentCriterionCandidate(
                        "future",
                        "c",
                        capability_row=CapabilitySatisfactionRow("p", "x", "satisfied", "2030-01-01T00:00:00+00:00"),
                    ),
                ),
            ),
            self.frame,
        )
        self.assertEqual(r_future_cap.counts_by_class["witnessed"], 0)
        self.assertEqual(r_future_cap.counts_by_class["unknown"], 1)
        self.assertEqual(r_future_cap.criteria_classifications[0].reason, "capability_evidence_outside_frame")
        self.assertFalse(r_future_cap.planner_eligible)

    def test_cli_snapshot_json_smoke_advisory(self) -> None:
        snap = self._passing_or02_snapshot()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "or02.json"
            p.write_text(
                json.dumps(
                    {
                        "nebula_plans": [asdict(x) for x in snap.nebula_plans],
                        "resolution_plans": [asdict(x) for x in snap.resolution_plans],
                        "correspondences": [asdict(x) for x in snap.correspondences],
                        "criteria": [asdict(x) for x in snap.criteria],
                        "links": [asdict(x) for x in snap.links],
                        "work_requests": [asdict(x) for x in snap.work_requests],
                        "claims": [asdict(x) for x in snap.claims],
                        "outcomes": [asdict(x) for x in snap.outcomes],
                        "attestations": [asdict(x) for x in snap.attestations],
                        "roles": [asdict(x) for x in snap.roles],
                        "identity_claims": [],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(main(["--snapshot-json", str(p), "--plan-number", "8261685", "--replay-check", "--json"]), 0)


if __name__ == "__main__":
    unittest.main()
