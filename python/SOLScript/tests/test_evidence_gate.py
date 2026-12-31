"""Hermetic unit tests for ``solscript.evidence_gate``."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from solscript import Disposition, ResolutionInterpreter
from solscript.evidence_gate import (
    PopulationWitness,
    ProofFrame,
    ProofReceipt,
    SourceRecordRef,
    Verdict,
    build_conjunction_proposition,
    evaluate_evidence_gate,
    parse_iso_timestamp,
)
from solscript.models import Expression, ExpressionKind, Proposition, Rule, RuleType, Severity


class EvidenceGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frame = ProofFrame(
            spec_key="NX-03",
            spec_revision="1",
            subject_id="subj-1",
            valid_at="2026-12-30T15:26:00+00:00",
            recorded_cutoff="2026-12-30T16:00:00+00:00",
            observer="planner",
            source_ids=("src-1",),
            representation_ids=("rep-1",),
        )

    def test_disposition_unchanged_and_verdict_distinct(self) -> None:
        self.assertEqual(
            [d.value for d in Disposition],
            ["Asserted", "Disputed", "Rejected", "Pending", "Proposed", "Stale", "Retracted"],
        )
        self.assertEqual(
            {v.value for v in Verdict},
            {"SUPPORTED", "REFUTED", "UNDETERMINED", "INAPPLICABLE", "CONFLICTING", "EVALUATION_FAILURE"},
        )

    def test_frame_validation_and_half_open_hindsight(self) -> None:
        self.assertIsNone(self.frame.validate())
        self.assertIsNotNone(ProofFrame("", "1", "s", self.frame.valid_at, self.frame.recorded_cutoff, "obs").validate())
        self.assertIsNotNone(ProofFrame("T", "1", "s", "not-a-date", self.frame.recorded_cutoff, "obs").validate())
        self.assertIsNotNone(ProofFrame("T", "1", "s", self.frame.valid_at, "bad-cutoff", "obs").validate())

        # Inside [valid_from, valid_until) and recorded_at <= recorded_cutoff
        self.assertTrue(
            self.frame.is_valid_in_frame(
                "2026-12-30T15:26:00+00:00",
                "2026-12-30T15:27:00+00:00",
                "2026-12-30T16:00:00+00:00",
            )
        )
        # Half-open upper bound excludes valid_at == valid_until
        self.assertFalse(
            self.frame.is_valid_in_frame(
                "2026-12-30T00:00:00+00:00",
                "2026-12-30T15:26:00+00:00",
                "2026-12-30T15:00:00+00:00",
            )
        )
        # Rejects hindsight (recorded_at > recorded_cutoff)
        self.assertFalse(
            self.frame.is_valid_in_frame(
                "2026-12-30T00:00:00+00:00",
                "infinity",
                "2026-12-30T16:00:01+00:00",
            )
        )
        # Rejects superseded recorded_until <= recorded_cutoff
        self.assertFalse(
            self.frame.is_valid_in_frame(
                "2026-12-30T00:00:00+00:00",
                None,
                "2026-12-30T10:00:00+00:00",
                "2026-12-30T16:00:00+00:00",
            )
        )
        # Datetime input parsing
        dt = parse_iso_timestamp(datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc))
        self.assertIsNotNone(dt)
        self.assertIsNone(parse_iso_timestamp("infinity"))

    def test_receipt_digest_determinism_and_population_metrics(self) -> None:
        pop = PopulationWitness(4, ("a", "b"), ("c",), ("d",), False)
        self.assertEqual(pop.included_count, 2)
        self.assertEqual(pop.excluded_count, 1)
        self.assertEqual(pop.unresolved_count, 1)
        self.assertAlmostEqual(pop.coverage_ratio, 0.5)
        self.assertEqual(PopulationWitness(0).coverage_ratio, 0.0)

        ref = SourceRecordRef("resolution.work_request", "r1", "v1", "abc")
        r1 = ProofReceipt("T", "1", "s", self.frame, source_refs=(ref,), population=pop, frozen_inputs={"b": 2, "a": 1})
        r2 = ProofReceipt("T", "1", "s", self.frame, source_refs=(ref,), population=pop, frozen_inputs={"a": 1, "b": 2})
        self.assertEqual(r1.read_set_digest, r2.read_set_digest)
        as_dict = r1.to_dict()
        self.assertEqual(as_dict["read_set_digest"], r1.read_set_digest)
        self.assertEqual(as_dict["verdict"], Verdict.UNDETERMINED.value)

    def test_shared_controls_precedence(self) -> None:
        interp = ResolutionInterpreter()
        # Reader error -> EVALUATION_FAILURE
        r_err = evaluate_evidence_gate(interp, None, self.frame, reader_error="db_timeout")
        self.assertEqual(r_err.verdict, Verdict.EVALUATION_FAILURE)

        # Soft rule -> EVALUATION_FAILURE (no soft rule may supply proof)
        soft_prop = Proposition(
            id="p-soft",
            title="soft",
            description=None,
            asset_concept_id="c",
            subject_entity_id="s",
            disposition=Disposition.PENDING,
            assertions=[
                Rule(
                    id="r-soft",
                    name="soft_rule",
                    rule_type=RuleType.INVARIANT,
                    expression=Expression(id="e1", kind=ExpressionKind.LITERAL, return_type="boolean", literal_value=True),
                    severity=Severity.SOFT,
                )
            ],
        )
        self.assertEqual(evaluate_evidence_gate(interp, soft_prop, self.frame).verdict, Verdict.EVALUATION_FAILURE)

        # Invalid frame / inapplicable -> INAPPLICABLE
        bad_frame = ProofFrame("", "1", "s", self.frame.valid_at, self.frame.recorded_cutoff, "obs")
        self.assertEqual(evaluate_evidence_gate(interp, None, bad_frame).verdict, Verdict.INAPPLICABLE)
        self.assertEqual(
            evaluate_evidence_gate(interp, None, self.frame, inapplicable_reason="no_release").verdict,
            Verdict.INAPPLICABLE,
        )

        # Authoritative conflict -> CONFLICTING
        r_conf = evaluate_evidence_gate(interp, None, self.frame, authoritative_conflicts=("witness-a vs witness-b",))
        self.assertEqual(r_conf.verdict, Verdict.CONFLICTING)
        self.assertEqual(r_conf.contrary_evidence, ("witness-a vs witness-b",))

        # Zero assertions or missing subject -> UNDETERMINED (never vacuous truth)
        empty_prop = build_conjunction_proposition(
            interp, concept_name="Empty", subject_id="subj-1", attributes={"x": 1}, predicate_triples=()
        )
        self.assertEqual(evaluate_evidence_gate(interp, empty_prop, self.frame).verdict, Verdict.UNDETERMINED)

        missing_subj_prop = build_conjunction_proposition(
            interp, concept_name="Missing", subject_id="ghost", attributes={"x": 1}, predicate_triples=[("x", "=", 1)]
        )
        del interp.entities["ghost"]
        self.assertEqual(evaluate_evidence_gate(interp, missing_subj_prop, self.frame).verdict, Verdict.UNDETERMINED)

    def test_frame_context_mismatch_yields_inapplicable(self) -> None:
        interp = ResolutionInterpreter()
        prop = build_conjunction_proposition(
            interp,
            concept_name="FramedCheck",
            subject_id="subj-1",
            attributes={"x": 1},
            predicate_triples=[("x", "=", 1)],
            frame_context={"env": "prod"},
        )
        ok = evaluate_evidence_gate(
            interp, prop, self.frame, population=PopulationWitness(1, ("subj-1",)), context={"env": "prod"}
        )
        self.assertEqual(ok.verdict, Verdict.SUPPORTED)

        wrong = evaluate_evidence_gate(
            interp, prop, self.frame, population=PopulationWitness(1, ("subj-1",)), context={"env": "staging"}
        )
        self.assertEqual(wrong.verdict, Verdict.INAPPLICABLE)

    def test_conjunction_counterexample_vs_missing_operand_and_empty_negative(self) -> None:
        interp = ResolutionInterpreter()
        # Missing operand alone -> UNDETERMINED (never REFUTED)
        prop_missing = build_conjunction_proposition(
            interp,
            concept_name="Partial",
            subject_id="p1",
            attributes={"a": 1, "b": None},
            predicate_triples=[("a", "=", 1), ("b", "=", 1)],
        )
        res_missing = evaluate_evidence_gate(interp, prop_missing, self.frame, population=PopulationWitness(1, ("p1",)))
        self.assertEqual(res_missing.verdict, Verdict.UNDETERMINED)

        # Decisive counterexample + missing operand -> REFUTED
        prop_refuted = build_conjunction_proposition(
            interp,
            concept_name="PartialRefuted",
            subject_id="p2",
            attributes={"a": 0, "b": None},
            predicate_triples=[("a", "=", 1), ("b", "=", 1)],
        )
        res_refuted = evaluate_evidence_gate(interp, prop_refuted, self.frame, population=PopulationWitness(1, ("p2",)))
        self.assertEqual(res_refuted.verdict, Verdict.REFUTED)

        # Empty population: withheld by default, allowed ONLY for explicit_negative_claim with complete scope
        prop_abs = build_conjunction_proposition(
            interp,
            concept_name="Absence",
            subject_id="p3",
            attributes={"count": 0},
            predicate_triples=[("count", "=", 0)],
        )
        self.assertEqual(
            evaluate_evidence_gate(interp, prop_abs, self.frame, population=PopulationWitness(0)).verdict,
            Verdict.UNDETERMINED,
        )
        self.assertEqual(
            evaluate_evidence_gate(
                interp, prop_abs, self.frame, population=PopulationWitness(0, (), (), (), True), explicit_negative_claim=True
            ).verdict,
            Verdict.SUPPORTED,
        )

    def test_rhs_attribute_ref_and_unsupported_operator(self) -> None:
        interp = ResolutionInterpreter()
        prop = build_conjunction_proposition(
            interp,
            concept_name="Compare",
            subject_id="cmp-1",
            attributes={"lhs": 5, "rhs": 5},
            predicate_triples=[("lhs", "=", "$rhs"), ("lhs", ">=", 5), ("lhs", "<=", 5), ("lhs", "<>", 4)],
        )
        res = evaluate_evidence_gate(interp, prop, self.frame, population=PopulationWitness(1, ("cmp-1",)))
        self.assertEqual(res.verdict, Verdict.SUPPORTED)
        with self.assertRaises(ValueError):
            build_conjunction_proposition(
                interp, concept_name="BadOp", subject_id="b1", attributes={"a": 1}, predicate_triples=[("a", "~=", 1)]
            )


if __name__ == "__main__":
    unittest.main()
