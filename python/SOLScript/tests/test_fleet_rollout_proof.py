"""Hermetic unit tests for ``solscript.fleet_rollout_proof`` (OR-03 + NX-04)."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path

from solscript.evidence_gate import ProofFrame, Verdict
from solscript.fleet_rollout_proof import (
    DeployReceiptRow,
    ExemptionRule,
    FleetRolloutSnapshot,
    ObserverProbeObs,
    ReleaseRow,
    RolloutPolicy,
    RuntimeIdentityObs,
    ServiceSpecRow,
    TopologyTargetRow,
    evaluate_nx04_raw_predicate,
    evaluate_nx04_wave,
    evaluate_or03_instance,
    evaluate_or03_raw_predicate,
    main,
    perturb_single_witness,
    replay_frozen_receipt,
)


class FleetRolloutProofTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frame = ProofFrame(
            spec_key="OR-03",
            spec_revision="1",
            subject_id="cesium/nebula-srv/nebula-srv",
            valid_at="2026-12-30T16:00:00+00:00",
            recorded_cutoff="2026-12-30T16:05:00+00:00",
            observer="fleet_observer",
        )
        self.policy = RolloutPolicy(
            probe_ttl_seconds=60,
            exemptions=(
                ExemptionRule(
                    "*",
                    "db-migrations",
                    "operator",
                    "2026-12-31T00:00:00+00:00",
                    "one-shot migration job with no persistent endpoint",
                ),
            ),
        )

    def _healthy_two_host_snapshot(self) -> FleetRolloutSnapshot:
        rel = ReleaseRow(
            release_id="rel-1",
            release_key="2026-12-30-a",
            repository="markpippins/nexus",
            desired_sha="aaaaaaa",
            state="running",
            approved_by="operator",
            approved_at="2026-12-30T15:50:00+00:00",
            created_at="2026-12-30T15:49:00+00:00",
        )
        specs = (
            ServiceSpecRow("nebula-srv", wave=1, enabled=True),
            ServiceSpecRow("timeclock", wave=1, enabled=True),
            ServiceSpecRow("db-migrations", wave=1, enabled=True),  # no active endpoint
            ServiceSpecRow("legacy-disabled", wave=1, enabled=False),
            ServiceSpecRow("conduit-ui", wave=2, enabled=True),
        )
        targets = (
            TopologyTargetRow("cesium", "nebula-srv", "nebula-srv", wave=1),
            TopologyTargetRow("lithium", "timeclock", "timeclock", wave=1),
        )
        receipts = (
            DeployReceiptRow("rc-1", "rel-1", "cesium", "nebula-srv", 1, "aaaaaaa", "pass", "2026-12-30T15:55:00+00:00", "2026-12-30T15:55:01+00:00"),
            DeployReceiptRow("rc-2", "rel-1", "lithium", "timeclock", 1, "aaaaaaa", "pass", "2026-12-30T15:55:00+00:00", "2026-12-30T15:55:01+00:00"),
        )
        runtimes = (
            RuntimeIdentityObs("rt-1", "cesium", "nebula-srv", "nebula-srv", "aaaaaaa", "2026-12-30T15:59:00+00:00", "2026-12-30T15:59:01+00:00"),
            RuntimeIdentityObs("rt-2", "lithium", "timeclock", "timeclock", "aaaaaaa", "2026-12-30T15:59:00+00:00", "2026-12-30T15:59:01+00:00"),
        )
        probes = (
            ObserverProbeObs("pr-1", "cesium", "nebula-srv", "nebula-srv", "pass", "2026-12-30T15:59:00+00:00", "2026-12-30T15:59:01+00:00"),
            ObserverProbeObs("pr-2", "lithium", "timeclock", "timeclock", "pass", "2026-12-30T15:59:30+00:00", "2026-12-30T15:59:31+00:00"),
        )
        return FleetRolloutSnapshot((rel,), specs, targets, receipts, runtimes, probes)

    def test_or03_synthetic_positive_and_all_negative_patches(self) -> None:
        positive = {
            "age": 60,
            "ttl": 60,
            "probe": "pass",
            "probed": "i",
            "running": "A",
            "approved": "A",
            "deployed": "A",
            "instance": "i",
        }
        self.assertEqual(evaluate_or03_raw_predicate(positive, self.frame).verdict, Verdict.SUPPORTED)

        for patch in ({"running": "B"}, {"probe": "fail"}, {"age": 61}, {"probed": "other"}, {"age": -1}):
            patched = dict(positive)
            patched.update(patch)
            self.assertEqual(evaluate_or03_raw_predicate(patched, self.frame).verdict, Verdict.REFUTED, msg=str(patch))

    def test_nx04_synthetic_positive_and_all_negative_patches(self) -> None:
        positive = {"adverse": 0, "unknown": 0, "required": 2, "verified": 2, "policyAllows": 1}
        self.assertEqual(evaluate_nx04_raw_predicate(positive, self.frame).verdict, Verdict.SUPPORTED)

        for patch in ({"required": 0, "verified": 0}, {"unknown": 1, "verified": 1}, {"adverse": 1}, {"policyAllows": 0}):
            patched = dict(positive)
            patched.update(patch)
            self.assertEqual(evaluate_nx04_raw_predicate(patched, self.frame).verdict, Verdict.REFUTED, msg=str(patch))

    def test_or03_boundary_later_failure_recovery_mismatch_and_unavailable_controls(self) -> None:
        snap = self._healthy_two_host_snapshot()
        # Boundary age == ttl (60s) -> SUPPORTED
        ok = evaluate_or03_instance(snap, self.frame, release_id="rel-1", host="cesium", service="nebula-srv", instance="nebula-srv", policy=self.policy)
        self.assertEqual(ok.path_b_verdict, Verdict.SUPPORTED)
        self.assertEqual(ok.observation_class, "healthy")
        self.assertIsNone(ok.key_difference)
        self.assertTrue(replay_frozen_receipt(ok.receipt).matches)

        # Later authoritative probe failure supersedes earlier pass for unchanged SHA -> REFUTED
        later_fail = FleetRolloutSnapshot(
            snap.releases, snap.service_specs, snap.topology_targets, snap.receipts, snap.runtime_observations,
            snap.probe_observations + (ObserverProbeObs("pr-fail", "cesium", "nebula-srv", "nebula-srv", "fail", "2026-12-30T15:59:45+00:00", "2026-12-30T15:59:46+00:00"),),
        )
        res_fail = evaluate_or03_instance(later_fail, self.frame, release_id="rel-1", host="cesium", service="nebula-srv", instance="nebula-srv", policy=self.policy)
        self.assertEqual(res_fail.path_b_verdict, Verdict.REFUTED)
        self.assertEqual(res_fail.observation_class, "unhealthy_service")

        # Recovery: newer pass supersedes prior failure -> SUPPORTED
        recovered = FleetRolloutSnapshot(
            later_fail.releases, later_fail.service_specs, later_fail.topology_targets, later_fail.receipts, later_fail.runtime_observations,
            later_fail.probe_observations + (ObserverProbeObs("pr-rec", "cesium", "nebula-srv", "nebula-srv", "pass", "2026-12-30T15:59:55+00:00", "2026-12-30T15:59:56+00:00"),),
        )
        res_rec = evaluate_or03_instance(recovered, self.frame, release_id="rel-1", host="cesium", service="nebula-srv", instance="nebula-srv", policy=self.policy)
        self.assertEqual(res_rec.path_b_verdict, Verdict.SUPPORTED)

        # Fresh runtime revision mismatch -> REFUTED
        mismatch = FleetRolloutSnapshot(
            snap.releases, snap.service_specs, snap.topology_targets, snap.receipts,
            (RuntimeIdentityObs("rt-bad", "cesium", "nebula-srv", "nebula-srv", "bbbbbbb", "2026-12-30T15:59:50+00:00", "2026-12-30T15:59:51+00:00"),),
            snap.probe_observations,
        )
        res_mm = evaluate_or03_instance(mismatch, self.frame, release_id="rel-1", host="cesium", service="nebula-srv", instance="nebula-srv", policy=self.policy)
        self.assertEqual(res_mm.path_b_verdict, Verdict.REFUTED)
        self.assertEqual(res_mm.observation_class, "revision_mismatch")

        # DNS outage at observer -> UNDETERMINED (unavailable_observation, NOT unhealthy)
        dns_err = FleetRolloutSnapshot(
            snap.releases, snap.service_specs, snap.topology_targets, snap.receipts, snap.runtime_observations,
            (ObserverProbeObs("pr-dns", "cesium", "nebula-srv", "nebula-srv", "dns_error", "2026-12-30T15:59:50+00:00", "2026-12-30T15:59:51+00:00"),),
        )
        res_dns = evaluate_or03_instance(dns_err, self.frame, release_id="rel-1", host="cesium", service="nebula-srv", instance="nebula-srv", policy=self.policy)
        self.assertEqual(res_dns.path_b_verdict, Verdict.UNDETERMINED)
        self.assertEqual(res_dns.observation_class, "unavailable_observation")

        # Stale probe (age = 61 > ttl 60) -> UNDETERMINED (stale_observation)
        stale = FleetRolloutSnapshot(
            snap.releases, snap.service_specs, snap.topology_targets, snap.receipts, snap.runtime_observations,
            (ObserverProbeObs("pr-old", "cesium", "nebula-srv", "nebula-srv", "pass", "2026-12-30T15:58:59+00:00", "2026-12-30T15:59:00+00:00"),),
        )
        res_stale = evaluate_or03_instance(stale, self.frame, release_id="rel-1", host="cesium", service="nebula-srv", instance="nebula-srv", policy=self.policy)
        self.assertEqual(res_stale.path_b_verdict, Verdict.UNDETERMINED)
        self.assertEqual(res_stale.observation_class, "stale_observation")

        # Dry-run receipt & missing runtime identity -> UNDETERMINED
        dry_run = FleetRolloutSnapshot(
            snap.releases, snap.service_specs, snap.topology_targets,
            (DeployReceiptRow("rc-dry", "rel-1", "cesium", "nebula-srv", 1, "aaaaaaa", "pass", "2026-12-30T15:55:00+00:00", "2026-12-30T15:55:01+00:00", is_dry_run=True),),
            (), snap.probe_observations,
        )
        res_dry = evaluate_or03_instance(dry_run, self.frame, release_id="rel-1", host="cesium", service="nebula-srv", instance="nebula-srv", policy=self.policy)
        self.assertEqual(res_dry.path_b_verdict, Verdict.UNDETERMINED)

        # Ambiguous timestamp tie with conflicting SHAs -> CONFLICTING
        tied = FleetRolloutSnapshot(
            snap.releases, snap.service_specs, snap.topology_targets, snap.receipts,
            (
                RuntimeIdentityObs("rt-a", "cesium", "nebula-srv", "nebula-srv", "aaaaaaa", "2026-12-30T15:59:50+00:00", "2026-12-30T15:59:51+00:00"),
                RuntimeIdentityObs("rt-b", "cesium", "nebula-srv", "nebula-srv", "ccccccc", "2026-12-30T15:59:50+00:00", "2026-12-30T15:59:51+00:00"),
            ),
            snap.probe_observations,
        )
        res_tie = evaluate_or03_instance(tied, self.frame, release_id="rel-1", host="cesium", service="nebula-srv", instance="nebula-srv", policy=self.policy)
        self.assertEqual(res_tie.path_b_verdict, Verdict.CONFLICTING)

    def test_nx04_wave_no_release_empty_wave_rollback_exemption_and_no_host_borrowing(self) -> None:
        # No release -> INAPPLICABLE (0 releases, 36 specs baseline)
        no_rel = FleetRolloutSnapshot((), (ServiceSpecRow("nebula-srv", 1),), (), (), (), ())
        rep_no = evaluate_nx04_wave(no_rel, self.frame, wave=1, policy=self.policy)
        self.assertEqual(rep_no.verdict, Verdict.INAPPLICABLE)
        self.assertFalse(rep_no.policy_allows)

        # Healthy wave 1: 2 targets pass, db-migrations accounted via explicit service exemption
        snap = self._healthy_two_host_snapshot()
        rep_ok = evaluate_nx04_wave(snap, self.frame, wave=1, policy=self.policy)
        self.assertEqual(rep_ok.verdict, Verdict.SUPPORTED)
        self.assertTrue(rep_ok.policy_allows)
        self.assertEqual(len(rep_ok.verified_ids), 2)
        self.assertIn("exempt:*/db-migrations/*", rep_ok.population.excluded_ids)
        self.assertIn("*/db-migrations/*", rep_ok.exempt_ids)
        self.assertEqual(rep_ok.key_differences, ())
        self.assertTrue(replay_frozen_receipt(rep_ok.nx04_receipt).matches)

        # Missing coverage is strictly distinct from explicit exemption (Architect 76eeb88c):
        # 1) Removing policy exemption on db-migrations -> missing_target:db-migrations blocks progression
        rep_unexempt = evaluate_nx04_wave(snap, self.frame, wave=1, policy=RolloutPolicy(probe_ttl_seconds=60))
        self.assertEqual(rep_unexempt.verdict, Verdict.UNDETERMINED)
        self.assertFalse(rep_unexempt.policy_allows)
        self.assertIn("missing_target:db-migrations", rep_unexempt.unobserved_ids)
        self.assertFalse(any(e.startswith("no_active_endpoint:") for e in rep_unexempt.population.excluded_ids))

        # 2) Disappearing endpoint (timeclock removed from topology_targets while enabled) -> UNDETERMINED, policy_allows=False
        disappeared = replace(snap, topology_targets=snap.topology_targets[:1])
        rep_disappeared = evaluate_nx04_wave(disappeared, self.frame, wave=1, policy=self.policy)
        self.assertEqual(rep_disappeared.verdict, Verdict.UNDETERMINED)
        self.assertFalse(rep_disappeared.policy_allows)
        self.assertIn("missing_target:timeclock", rep_disappeared.unobserved_ids)
        self.assertNotIn("no_active_endpoint:timeclock", rep_disappeared.population.excluded_ids)
        self.assertTrue(replay_frozen_receipt(rep_disappeared.nx04_receipt).matches)

        # 3) Extra enabled service spec with no endpoint -> UNDETERMINED, policy_allows=False
        extra_spec = replace(snap, service_specs=snap.service_specs + (ServiceSpecRow("extra", 1),))
        rep_extra = evaluate_nx04_wave(extra_spec, self.frame, wave=1, policy=self.policy)
        self.assertEqual(rep_extra.verdict, Verdict.UNDETERMINED)
        self.assertFalse(rep_extra.policy_allows)
        self.assertIn("missing_target:extra", rep_extra.unobserved_ids)
        self.assertNotIn("no_active_endpoint:extra", rep_extra.population.excluded_ids)

        # Wave 2 has enabled spec conduit-ui with 0 endpoints -> missing coverage holds progression (UNDETERMINED)
        rep_w2 = evaluate_nx04_wave(snap, self.frame, wave=2, policy=self.policy)
        self.assertEqual(rep_w2.verdict, Verdict.UNDETERMINED)
        self.assertFalse(rep_w2.policy_allows)
        self.assertEqual(rep_w2.unobserved_ids, ("missing_target:conduit-ui",))

        # Truly empty wave (wave 3 has 0 enabled specs) -> REFUTED, never vacuously passes
        rep_empty = evaluate_nx04_wave(snap, self.frame, wave=3, policy=self.policy)
        self.assertEqual(rep_empty.verdict, Verdict.REFUTED)
        self.assertFalse(rep_empty.policy_allows)

        # Never borrow another host's receipt: remove lithium's receipt -> lithium unobserved -> policy_allows=False
        no_lithium_rc = FleetRolloutSnapshot(
            snap.releases, snap.service_specs, snap.topology_targets, (snap.receipts[0],), snap.runtime_observations, snap.probe_observations
        )
        rep_hold = evaluate_nx04_wave(no_lithium_rc, self.frame, wave=1, policy=self.policy)
        self.assertEqual(rep_hold.verdict, Verdict.UNDETERMINED)
        self.assertFalse(rep_hold.policy_allows)
        self.assertEqual(rep_hold.unobserved_ids, ("lithium/timeclock/timeclock",))

        # Approved exemption on lithium allows wave progression with required=1, verified=1
        exempt_policy = RolloutPolicy(
            probe_ttl_seconds=60,
            exemptions=self.policy.exemptions + (
                ExemptionRule("lithium", "timeclock", "operator", "2026-12-31T00:00:00+00:00", "maintenance"),
            ),
        )
        rep_ex = evaluate_nx04_wave(no_lithium_rc, self.frame, wave=1, policy=exempt_policy)
        self.assertEqual(rep_ex.verdict, Verdict.SUPPORTED)
        self.assertTrue(rep_ex.policy_allows)
        self.assertIn("lithium/timeclock/timeclock", rep_ex.exempt_ids)

        # Rollback is a distinct release; prior release receipts do NOT satisfy rollback targets
        rb = ReleaseRow(
            release_id="rel-rollback-2",
            release_key="2026-12-30-rb",
            repository="markpippins/nexus",
            desired_sha="aaaaaaa",
            state="running",
            approved_by="operator",
            approved_at="2026-12-30T15:58:00+00:00",
            rollback_of_release_id="rel-1",
            created_at="2026-12-30T15:58:00+00:00",
        )
        rb_snap = FleetRolloutSnapshot(snap.releases + (rb,), snap.service_specs, snap.topology_targets, snap.receipts, snap.runtime_observations, snap.probe_observations)
        rep_rb = evaluate_nx04_wave(rb_snap, self.frame, wave=1, policy=self.policy, release_id="rel-rollback-2")
        self.assertEqual(rep_rb.verdict, Verdict.UNDETERMINED)
        self.assertFalse(rep_rb.policy_allows)
        self.assertEqual(len(rep_rb.unobserved_ids), 2)

    def test_selective_perturbation_and_cli_smoke(self) -> None:
        snap = self._healthy_two_host_snapshot()

        def fail_cesium(old: FleetRolloutSnapshot) -> FleetRolloutSnapshot:
            return FleetRolloutSnapshot(
                old.releases, old.service_specs, old.topology_targets, old.receipts, old.runtime_observations,
                (ObserverProbeObs("pr-1-bad", "cesium", "nebula-srv", "nebula-srv", "fail", "2026-12-30T15:59:50+00:00", "2026-12-30T15:59:51+00:00"), old.probe_observations[1]),
            )

        pert = perturb_single_witness(
            snap, self.frame, wave=1, policy=self.policy, target_key="cesium/nebula-srv/nebula-srv", mutator=fail_cesium
        )
        self.assertTrue(pert.dependent_invalidated)
        self.assertTrue(pert.independent_unchanged)

        # Operator & Throttler shared projection + CLI smoke (with explicit policy exemption for db-migrations)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout.json"
            p.write_text(
                json.dumps(
                    {
                        "releases": [asdict(x) for x in snap.releases],
                        "service_specs": [asdict(x) for x in snap.service_specs if x.service_name != "db-migrations"],
                        "topology_targets": [asdict(x) for x in snap.topology_targets],
                        "receipts": [asdict(x) for x in snap.receipts],
                        "runtime_observations": [asdict(x) for x in snap.runtime_observations],
                        "probe_observations": [asdict(x) for x in snap.probe_observations],
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(main(["--snapshot-json", str(p), "--wave", "1", "--ttl", "60", "--valid-at", "2026-12-30T16:00:00+00:00", "--recorded-cutoff", "2026-12-30T16:05:00+00:00", "--replay-check", "--json"]), 0)


if __name__ == "__main__":
    unittest.main()
