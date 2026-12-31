"""Hermetic unit tests for ``solscript.competence_questions`` (CQ-01 & CQ-02)."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

from solscript.competence_questions import (
    AliasAcceptanceRow,
    ArchitectSpecRow,
    AuditTrailRow,
    BlueprintPlanRow,
    CQ01Snapshot,
    CQ02Snapshot,
    CQAttestationRow,
    DirectedPlanWorkAssignment,
    GovernanceWorkRequestRow,
    NebulaSpecificationRow,
    RequirementRow,
    ResolutionImplPlanRow,
    ResolutionSpecificationRow,
    RoleHistoryRow,
    SessionRow,
    SpecificationLineageEdge,
    evaluate_cq01_discharge,
    evaluate_cq02_governance,
    main,
    normalize_upper_bound,
    perturb_cq01_work_refs,
    perturb_cq02_plans,
    replay_frozen_cq01_receipt,
    replay_frozen_cq02_receipt,
)
from solscript.evidence_gate import ProofFrame, Verdict


class CompetenceQuestionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frame = ProofFrame(
            spec_key="CQ-01",
            spec_revision="1",
            subject_id="competence_questions",
            valid_at="2026-12-31T09:30:00+00:00",
            recorded_cutoff="2026-12-31T10:00:00+00:00",
            observer="ontologist-test",
        )
        self.roles = (
            RoleHistoryRow("r-tester", "tester", can_verify_work_requests=True, can_greenlight=False, valid_from="2026-01-01T00:00:00+00:00"),
            RoleHistoryRow("r-lead", "lead-engineer", can_verify_work_requests=False, can_greenlight=True, valid_from="2026-01-01T00:00:00+00:00"),
            RoleHistoryRow("r-reviewer", "reviewer", can_verify_work_requests=False, can_greenlight=False, valid_from="2026-01-01T00:00:00+00:00"),
            RoleHistoryRow("r-architect", "architect", can_verify_work_requests=True, can_greenlight=False, valid_from="2026-01-01T00:00:00+00:00"),
        )

    def test_sentinel_normalization(self) -> None:
        self.assertEqual(normalize_upper_bound("9999-12-31T00:00:00+00:00"), "infinity")
        self.assertEqual(normalize_upper_bound("9999-12-31 23:59:59+00"), "infinity")
        self.assertEqual(normalize_upper_bound(None), "infinity")
        self.assertEqual(normalize_upper_bound("2026-12-31T00:00:00+00:00"), "2026-12-31T00:00:00+00:00")

    def test_cq01_multi_reply_control_86ff2920_and_separate_greenlight(self) -> None:
        work_ref = "agent-record:06889fc1"
        req = CQAttestationRow("86ff2920", work_ref, "verification_request", "dba", txid="17773400", recorded_on_dt="2026-12-20T10:00:00+00:00")
        replies = (
            # 1 valid independent tester attestation
            CQAttestationRow("att-tester", work_ref, "attestation", "dba", attester_role="tester", evidence=("pytest 24/24 passed",), cites_id="86ff2920", session_id="sess-t1", txid="17773430", recorded_on_dt="2026-12-20T10:15:00+00:00"),
            # 3 excluded replies: self-attestation, non-verifying role, empty evidence
            CQAttestationRow("att-self", work_ref, "attestation", "dba", attester_role="dba", evidence=("ok",), cites_id="86ff2920", txid="17773431", recorded_on_dt="2026-12-20T10:16:00+00:00"),
            CQAttestationRow("att-rev", work_ref, "attestation", "dba", attester_role="reviewer", evidence=("looks ok",), cites_id="86ff2920", txid="17773432", recorded_on_dt="2026-12-20T10:17:00+00:00"),
            CQAttestationRow("att-empty", work_ref, "attestation", "dba", attester_role="architect", evidence=(), cites_id="86ff2920", txid="17773433", recorded_on_dt="2026-12-20T10:18:00+00:00"),
        )
        snap = CQ01Snapshot((req,) + replies, self.roles)
        rep = evaluate_cq01_discharge(snap, self.frame, work_ref=work_ref, deadline="2026-12-20T12:00:00+00:00")
        self.assertTrue(rep.response_linked)
        self.assertEqual(rep.admissible_count, 1)
        self.assertEqual(rep.independent_at_origin_count, 1)
        self.assertEqual(rep.origin_class, "independent_at_origin")
        self.assertEqual(rep.decision_class, "pass")
        self.assertEqual(rep.timely_discharge, "timely")
        self.assertEqual(rep.solscript_verdict, Verdict.SUPPORTED)
        self.assertFalse(rep.release_approved)
        self.assertEqual(rep.key_differences, ())
        self.assertTrue(replay_frozen_cq01_receipt(rep.receipt).matches)

        # Adding valid greenlight sets release_approved=True without conflating review discharge
        gl = CQAttestationRow("gl-1", work_ref, "greenlight", "dba", authority_role="lead-engineer", evidence=("ship ok",), cites_id="att-tester", txid="17773499", recorded_on_dt="2026-12-20T10:30:00+00:00")
        rep_gl = evaluate_cq01_discharge(replace(snap, attestations=snap.attestations + (gl,)), self.frame, work_ref=work_ref, deadline="2026-12-20T12:00:00+00:00")
        self.assertTrue(rep_gl.release_approved)
        self.assertEqual(rep_gl.greenlight_id, "gl-1")

    def test_cq01_backfill_control_173ffca6_e66aa5eb_3e96c658(self) -> None:
        work_ref = "resolution-receipt:178539d9"
        req = CQAttestationRow("173ffca6", work_ref, "verification_request", "engineer", txid="18000001", recorded_on_dt="2026-12-21T05:00:00+00:00")
        # Backfilled tester row shares txid & timestamp, has no session_id, and audit_trail shows psql backfill
        att = CQAttestationRow("3e96c658", work_ref, "attestation", "engineer", attester_role="tester", evidence=("backfill record e66aa5eb verified",), cites_id="173ffca6", session_id=None, txid="18000001", recorded_on_dt="2026-12-21T05:00:00+00:00")
        audit = AuditTrailRow("aud-1", "2026-12-21T05:00:00+00:00", "NEBULA_AUDIT", "nebula.attestations", "INSERT", txid="18000001", application_name="psql")
        snap = CQ01Snapshot((req, att), self.roles, audit_trail=(audit,))
        rep = evaluate_cq01_discharge(snap, self.frame, work_ref=work_ref, deadline="2026-12-21T06:00:00+00:00")
        self.assertTrue(rep.response_linked)
        self.assertTrue(rep.admissible_corroborated)
        self.assertEqual(rep.origin_class, "backfill_corroborated")
        self.assertEqual(rep.independent_at_origin_count, 0)
        self.assertEqual(rep.solscript_verdict, Verdict.UNDETERMINED)
        self.assertEqual(rep.key_differences, ())
        self.assertTrue(replay_frozen_cq01_receipt(rep.receipt).matches)

        # With an overlapping independent tester session + separate txid, it becomes independent_at_origin
        indep_att = replace(att, txid="18000099", recorded_on_dt="2026-12-21T05:10:00+00:00")
        sess = SessionRow("sess-t", "tester", "2026-12-21T05:05:00+00:00", "2026-12-21T05:30:00+00:00")
        rep_indep = evaluate_cq01_discharge(CQ01Snapshot((req, indep_att), self.roles, sessions=(sess,)), self.frame, work_ref=work_ref, deadline="2026-12-21T06:00:00+00:00")
        self.assertEqual(rep_indep.origin_class, "independent_at_origin")
        self.assertEqual(rep_indep.solscript_verdict, Verdict.SUPPORTED)

    def test_cq01_negative_controls_head_capability_trigger_deadline_work_ref_adverse(self) -> None:
        work_ref = "wr:neg-1"
        req = CQAttestationRow("req-1", work_ref, "verification_request", "engineer", txid="t1", recorded_on_dt="2026-12-20T10:00:00+00:00")
        good_att = CQAttestationRow("att-1", work_ref, "attestation", "engineer", attester_role="tester", evidence=("all tests passed",), cites_id="req-1", session_id="s1", txid="t2", recorded_on_dt="2026-12-20T10:10:00+00:00")

        # (a) Mutated head (cites nonexistent request) -> UNDETERMINED
        bad_head = CQ01Snapshot((req, replace(good_att, cites_id="missing-head")), self.roles)
        self.assertEqual(evaluate_cq01_discharge(bad_head, self.frame, work_ref=work_ref, deadline="2026-12-20T12:00:00+00:00").solscript_verdict, Verdict.UNDETERMINED)

        # (b) Role lacked capability at attestation time (granted only LATER) -> UNDETERMINED
        late_grant = (RoleHistoryRow("r-late", "tester", can_verify_work_requests=True, valid_from="2026-12-25T00:00:00+00:00"),)
        self.assertEqual(evaluate_cq01_discharge(CQ01Snapshot((req, good_att), late_grant), self.frame, work_ref=work_ref, deadline="2026-12-20T12:00:00+00:00").solscript_verdict, Verdict.UNDETERMINED)

        # (c) Attestation predates trigger -> UNDETERMINED
        predates = CQ01Snapshot((req, replace(good_att, recorded_on_dt="2026-12-20T09:59:00+00:00")), self.roles)
        self.assertEqual(evaluate_cq01_discharge(predates, self.frame, work_ref=work_ref, deadline="2026-12-20T12:00:00+00:00").solscript_verdict, Verdict.UNDETERMINED)

        # (d) Deadline missed -> REFUTED; deadline omitted -> UNDETERMINED
        base_snap = CQ01Snapshot((req, good_att), self.roles)
        self.assertEqual(evaluate_cq01_discharge(base_snap, self.frame, work_ref=work_ref, deadline="2026-12-20T10:05:00+00:00").solscript_verdict, Verdict.REFUTED)
        self.assertEqual(evaluate_cq01_discharge(base_snap, self.frame, work_ref=work_ref, deadline=None).solscript_verdict, Verdict.UNDETERMINED)

        # (e) Adverse review -> REFUTED; conflicting pass + adverse -> CONFLICTING
        adv_att = replace(good_att, attestation_id="att-adv", evidence=("tests failed on regression",))
        self.assertEqual(evaluate_cq01_discharge(CQ01Snapshot((req, adv_att), self.roles), self.frame, work_ref=work_ref, deadline="2026-12-20T12:00:00+00:00").solscript_verdict, Verdict.REFUTED)
        self.assertEqual(evaluate_cq01_discharge(CQ01Snapshot((req, good_att, adv_att), self.roles), self.frame, work_ref=work_ref, deadline="2026-12-20T12:00:00+00:00").solscript_verdict, Verdict.CONFLICTING)

    def test_cq02_three_way_spec_split_mn_lineage_and_coherence(self) -> None:
        snap = CQ02Snapshot(
            architect_specs=(ArchitectSpecRow("arch-1", "NX-01 Proposal", "req-1"),),
            nebula_specs=(NebulaSpecificationRow("neb-spec-1", "ag-1", revision_number=1),),
            resolution_specs=(
                ResolutionSpecificationRow("res-spec-1", "ag-1", revision_number=1, requirement_id="req-1"),
                ResolutionSpecificationRow("res-spec-2", "ag-1", revision_number=2, requirement_id="req-2"),
            ),
            spec_lineage=(SpecificationLineageEdge("res-spec-2", "res-spec-1"),),
            requirements=(
                RequirementRow("req-1", "Req 1", "active"),
                RequirementRow("req-2", "Req 2", "active"),
            ),
            blueprints=(
                BlueprintPlanRow("bp-1", "8261700", "Governed Plan", "approved", spec_ref="res-spec-2", requirement_ref="req-2", specification_ids=("res-spec-1", "res-spec-2"), requirement_ids=("req-1", "req-2")),
            ),
            resolution_plans=(ResolutionImplPlanRow("rp-1", "8261700", "Governed Plan", "approved", specification_id="res-spec-2", requirement_id="req-2"),),
            work_requests=(GovernanceWorkRequestRow("wr-1", "Execute", "COMPLETED", source_specification_id="res-spec-2", plan_id="8261700"),),
            directed_assignments=(DirectedPlanWorkAssignment("rp-1", "8261700", "wr-1", assigned_by="planner"),),
            aliases=(AliasAcceptanceRow("al-1", "nebula.specifications", "neb-spec-1", "resolution.specification", "res-spec-1", "resolved", authorized_by="architect"),),
        )
        rep = evaluate_cq02_governance(snap, self.frame, plan_number="8261700")
        self.assertEqual(rep.solscript_verdict, Verdict.SUPPORTED)
        self.assertEqual(rep.governing_spec_ids, ("res-spec-2", "res-spec-1"))
        self.assertEqual(rep.lineage_parent_ids, ("res-spec-1",))
        self.assertEqual(rep.key_differences, ())
        self.assertTrue(replay_frozen_cq02_receipt(rep.receipt).matches)

        # Proposal-only ref (points only to nebula.architect_specs) -> UNDETERMINED
        prop_only = replace(snap, blueprints=(BlueprintPlanRow("bp-1", "8261700", "Proposal Only", "draft", spec_ref="arch-1", requirement_ref="req-1"),), resolution_plans=())
        rep_prop = evaluate_cq02_governance(prop_only, self.frame, plan_number="8261700")
        self.assertEqual(rep_prop.solscript_verdict, Verdict.UNDETERMINED)
        self.assertIn("arch-1", rep_prop.architect_proposal_ids)

        # Coherence failure: requirement ID stuffed into specification_ids -> REFUTED
        wrong_type = replace(snap, blueprints=(BlueprintPlanRow("bp-1", "8261700", "Bad Type", "draft", spec_ref="req-1", specification_ids=("req-1",)),), resolution_plans=())
        self.assertEqual(evaluate_cq02_governance(wrong_type, self.frame, plan_number="8261700").solscript_verdict, Verdict.REFUTED)

    def test_cq02_forbids_title_promotion_8261685_to_8261689_and_no_inferred_inverse(self) -> None:
        bps = tuple(
            BlueprintPlanRow(f"bp-{pn}", pn, f"Campaign ({code}): title only", "completed")
            for pn, code in (("8261685", "NX-01"), ("8261686", "OR-01"), ("8261687", "NX-02"), ("8261688", "OR-03"), ("8261689", "OR-02"))
        )
        snap_titles = CQ02Snapshot(blueprints=bps)
        for pn in ("8261685", "8261686", "8261687", "8261688", "8261689"):
            rep = evaluate_cq02_governance(snap_titles, self.frame, plan_number=pn)
            self.assertEqual(rep.solscript_verdict, Verdict.UNDETERMINED, msg=pn)
            self.assertIn("missing_binding_ref", rep.diagnostics, msg=pn)
            self.assertTrue(len(rep.title_only_proposal_codes) >= 1, msg=pn)

        # No inferred inverse: WR points to governing spec via source_specification_id WITHOUT Plan -> WR link
        no_inv = CQ02Snapshot(
            resolution_specs=(ResolutionSpecificationRow("res-spec-1", "ag-1", revision_number=1, requirement_id="req-1"),),
            requirements=(RequirementRow("req-1", "Req 1", "active"),),
            blueprints=(BlueprintPlanRow("bp-2", "8261701", "No WR Link", "approved", spec_ref="res-spec-1", requirement_ref="req-1"),),
            work_requests=(GovernanceWorkRequestRow("wr-orphan", "Unlinked WR", "COMPLETED", source_specification_id="res-spec-1", plan_id=None),),
        )
        rep_no_inv = evaluate_cq02_governance(no_inv, self.frame, plan_number="8261701")
        self.assertEqual(rep_no_inv.solscript_verdict, Verdict.UNDETERMINED)
        self.assertIn("no_inferred_inverse_from_wr", rep_no_inv.diagnostics)

        # Unauthorized / title_matched_only alias -> UNDETERMINED; conflicting aliases -> CONFLICTING
        unauth_alias = CQ02Snapshot(
            nebula_specs=(NebulaSpecificationRow("neb-s1", "ag-1"),),
            resolution_specs=(ResolutionSpecificationRow("res-s1", "ag-1"), ResolutionSpecificationRow("res-s2", "ag-1")),
            blueprints=(BlueprintPlanRow("bp-3", "8261702", "Alias Plan", "approved", spec_ref="neb-s1"),),
            work_requests=(GovernanceWorkRequestRow("wr-3", "W", "COMPLETED", plan_id="8261702"),),
            directed_assignments=(DirectedPlanWorkAssignment("bp-3", "8261702", "wr-3"),),
            aliases=(AliasAcceptanceRow("a1", "nebula.specifications", "neb-s1", "resolution.specification", "res-s1", "resolved", authorized_by="architect", title_matched_only=True),),
        )
        self.assertEqual(evaluate_cq02_governance(unauth_alias, self.frame, plan_number="8261702").solscript_verdict, Verdict.UNDETERMINED)
        conflict_alias = replace(
            unauth_alias,
            aliases=(
                AliasAcceptanceRow("a1", "nebula.specifications", "neb-s1", "resolution.specification", "res-s1", "resolved", authorized_by="architect"),
                AliasAcceptanceRow("a2", "nebula.specifications", "neb-s1", "resolution.specification", "res-s2", "resolved", authorized_by="planner"),
            ),
        )
        self.assertEqual(evaluate_cq02_governance(conflict_alias, self.frame, plan_number="8261702").solscript_verdict, Verdict.CONFLICTING)

    def test_selective_perturbation_and_cli_smoke(self) -> None:
        # CQ-01 perturbation
        r1 = CQAttestationRow("r1", "wr-a", "verification_request", "dba", txid="t1", recorded_on_dt="2026-12-20T10:00:00+00:00")
        a1 = CQAttestationRow("a1", "wr-a", "attestation", "dba", attester_role="tester", evidence=("passed",), cites_id="r1", session_id="s1", txid="t2", recorded_on_dt="2026-12-20T10:10:00+00:00")
        r2 = CQAttestationRow("r2", "wr-b", "verification_request", "dba", txid="t3", recorded_on_dt="2026-12-20T10:00:00+00:00")
        a2 = CQAttestationRow("a2", "wr-b", "attestation", "dba", attester_role="tester", evidence=("passed",), cites_id="r2", session_id="s2", txid="t4", recorded_on_dt="2026-12-20T10:10:00+00:00")
        s1 = CQ01Snapshot((r1, a1, r2, a2), self.roles)
        p1 = perturb_cq01_work_refs(
            s1, self.frame, ("wr-a", "wr-b"), "wr-a",
            lambda old: replace(old, attestations=(r1, replace(a1, evidence=("failed",)), r2, a2)),
            deadline="2026-12-20T12:00:00+00:00",
        )
        self.assertEqual(p1.invalidated_ids, ("wr-a",))
        self.assertEqual(p1.unaffected_ids, ("wr-b",))

        # CQ-02 perturbation
        s2 = CQ02Snapshot(
            resolution_specs=(ResolutionSpecificationRow("rs-1", "ag-1"),),
            blueprints=(
                BlueprintPlanRow("bp-a", "8261710", "A", "approved", spec_ref="rs-1"),
                BlueprintPlanRow("bp-b", "8261711", "B", "approved", spec_ref="rs-1"),
            ),
            work_requests=(GovernanceWorkRequestRow("wr-a", "A", "COMPLETED"), GovernanceWorkRequestRow("wr-b", "B", "COMPLETED")),
            directed_assignments=(
                DirectedPlanWorkAssignment("bp-a", "8261710", "wr-a"),
                DirectedPlanWorkAssignment("bp-b", "8261711", "wr-b"),
            ),
        )
        p2 = perturb_cq02_plans(
            s2, self.frame, ("8261710", "8261711"), "8261710",
            lambda old: replace(old, directed_assignments=(old.directed_assignments[1],)),
        )
        self.assertEqual(p2.invalidated_ids, ("8261710",))
        self.assertEqual(p2.unaffected_ids, ("8261711",))

        # CLI smoke
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cq.json"
            path.write_text(
                json.dumps(
                    {
                        "cq01": {"attestations": [asdict(x) for x in s1.attestations], "role_history": [asdict(x) for x in s1.role_history]},
                        "cq02": {
                            "resolution_specs": [asdict(x) for x in s2.resolution_specs],
                            "blueprints": [asdict(x) for x in s2.blueprints],
                            "work_requests": [asdict(x) for x in s2.work_requests],
                            "directed_assignments": [asdict(x) for x in s2.directed_assignments],
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(main(["--snapshot-json", str(path), "--cq", "both", "--plan-number", "8261710", "--deadline", "2026-12-20T12:00:00+00:00", "--replay-check", "--json"]), 0)


if __name__ == "__main__":
    unittest.main()
