"""Hermetic tests for the python/rover Sonar-debt fix (plan 0017).

Background: the auto-bootstrapped plan "Sonar gate debt — nexus/rover
(4 findings, 1 BLOCKER)" pointed at four live findings in python/rover:

- BLOCKER python:S3516  agenda_matcher.py:668 — CLI main() always returned 0
- CRITICAL python:S3776 agenda_matcher.py:381 — match_intent_to_agenda had
  cognitive complexity 27 (limit 15)
- CRITICAL python:S1192 event_emitter.py:414 — "rover.planner" repeated 5 times
- HOTSPOT  python:S4792 agenda_matcher.py:672 — the CLI reconfigured the
  root logger

This suite pins the fixes without a database, an embedding server or a
network: the matcher's database and embedding seams are patched at the
module boundary.

What is pinned:
- score → outcome: a score at or above the threshold matches; below it the
  caller gets a new agenda or a skip according to allow_new
- scoring: the highest similarity wins, the cross-system penalty subtracts
  0.15, agendas without a centroid are skipped, and no agendas means skip
- input loading: the fast path touches no record, a missing record yields no
  agendas
- fast path without a precomputed embedding: returns new/skip with a warning
  instead of the old NameError (skip_fetch referenced `ir` before assignment)
- the planner source is declared once and the CLI never configures the root
  logger or returns a constant status

Run:
  python3 -m pytest bin/tests/test_rover_agenda_matcher.py -v
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ROVER_DIR = os.path.join(REPO_ROOT, "python", "rover")

if ROVER_DIR not in sys.path:
    sys.path.insert(0, ROVER_DIR)


def _install_stubs():
    """Keep the guard runnable in the CI guards env (pytest/setuptools/pyyaml).

    agenda_matcher imports embed_util (numpy + the tiered embed client) and
    event_emitter imports psycopg2. None of that is used by these tests, and
    the guards job does not install them, so stand in for them.
    """
    if "embed_util" not in sys.modules:
        stub = types.ModuleType("embed_util")

        def _unavailable(*_args, **_kwargs):
            raise RuntimeError("embed_util is stubbed in tests")

        stub.embed_texts = _unavailable
        stub.cosine_similarity_matrix = _unavailable
        sys.modules["embed_util"] = stub

    for name, attrs in (("psycopg2", {}), ("numpy", {"ndarray": object})):
        try:
            __import__(name)
        except ImportError:
            module = types.ModuleType(name)
            for key, value in attrs.items():
                setattr(module, key, value)
            sys.modules[name] = module


_install_stubs()


def _load(name):
    path = os.path.join(ROVER_DIR, f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


emitter = _load("event_emitter")
matcher = _load("agenda_matcher")


class OutcomeTest(unittest.TestCase):
    def test_score_at_threshold_matches(self):
        best = matcher.AgendaMatch(agenda_id="a" * 8, score=0.6)
        out = matcher._decide_match(best, threshold=0.6, allow_new=True)
        self.assertEqual(out.agenda_id, "a" * 8)
        self.assertFalse(out.is_new)
        self.assertFalse(out.skip)

    def test_below_threshold_with_allow_new_creates(self):
        best = matcher.AgendaMatch(agenda_id="a" * 8, score=0.59)
        out = matcher._decide_match(best, threshold=0.6, allow_new=True)
        self.assertTrue(out.is_new)
        self.assertEqual(out.score, 0.59)

    def test_below_threshold_without_allow_new_skips(self):
        best = matcher.AgendaMatch(agenda_id="a" * 8, score=0.59)
        out = matcher._decide_match(best, threshold=0.6, allow_new=False)
        self.assertTrue(out.skip)

    def test_no_agenda_id_never_matches_even_at_high_score(self):
        best = matcher.AgendaMatch(agenda_id=None, score=0.99)
        out = matcher._decide_match(best, threshold=0.6, allow_new=False)
        self.assertTrue(out.skip)


class ScoringTest(unittest.TestCase):
    def test_highest_similarity_wins(self):
        agendas = [{"id": "aaaa1111"}, {"id": "bbbb2222"}]
        seq = iter([0.4, 0.8])
        with mock.patch.object(matcher, "_get_or_compute_centroid", return_value=(object(), "sys-a")), \
             mock.patch.object(matcher, "_compute_centroid_similarity", side_effect=lambda *_: next(seq)):
            best = matcher._best_agenda_match(object(), "sys-a", agendas, trust_cache=True)
        self.assertEqual(best.agenda_id, "bbbb2222")
        self.assertEqual(best.score, 0.8)

    def test_cross_system_penalty_subtracts(self):
        with mock.patch.object(matcher, "_get_or_compute_centroid", return_value=(object(), "sys-b")), \
             mock.patch.object(matcher, "_compute_centroid_similarity", return_value=0.9):
            best = matcher._best_agenda_match(
                object(), "sys-a", [{"id": "cccc3333"}], trust_cache=True
            )
        self.assertAlmostEqual(best.score, 0.75, places=4)

    def test_penalty_not_applied_without_system(self):
        with mock.patch.object(matcher, "_get_or_compute_centroid", return_value=(object(), "sys-b")), \
             mock.patch.object(matcher, "_compute_centroid_similarity", return_value=0.9):
            best = matcher._best_agenda_match(
                object(), None, [{"id": "cccc3333"}], trust_cache=True
            )
        self.assertAlmostEqual(best.score, 0.9, places=4)

    def test_centroid_miss_is_skipped(self):
        with mock.patch.object(matcher, "_get_or_compute_centroid", return_value=(None, None)), \
             mock.patch.object(matcher, "_compute_centroid_similarity") as sim:
            best = matcher._best_agenda_match(
                object(), None, [{"id": "dddd4444"}], trust_cache=True
            )
        sim.assert_not_called()
        self.assertTrue(best.skip)
        self.assertEqual(best.score, 0.0)

    def test_empty_agenda_list_is_skip(self):
        best = matcher._best_agenda_match(object(), None, [], trust_cache=True)
        self.assertTrue(best.skip)


class InputTest(unittest.TestCase):
    def test_fast_path_reads_no_record(self):
        with mock.patch.object(matcher, "fetch_intent_record") as fetch, \
             mock.patch.object(matcher, "_get_open_agendas", return_value=[{"id": "x"}]):
            ir, system, agendas = matcher._resolve_match_inputs("ir-1", skip_fetch=True)
        fetch.assert_not_called()
        self.assertIsNone(ir)
        self.assertIsNone(system)
        self.assertEqual(agendas, [{"id": "x"}])

    def test_missing_record_yields_no_agendas(self):
        with mock.patch.object(matcher, "fetch_intent_record", return_value=None), \
             mock.patch.object(matcher, "fetch_open_agendas") as fetch:
            ir, system, agendas = matcher._resolve_match_inputs("ir-1", skip_fetch=False)
        fetch.assert_not_called()
        self.assertIsNone(ir)
        self.assertEqual(agendas, [])

    def test_record_supplies_system(self):
        with mock.patch.object(matcher, "fetch_intent_record", return_value={"system_id": "sys-a"}), \
             mock.patch.object(matcher, "fetch_open_agendas", return_value=[{"id": "x"}]):
            ir, system, agendas = matcher._resolve_match_inputs("ir-1", skip_fetch=False)
        self.assertEqual(system, "sys-a")
        self.assertEqual(agendas, [{"id": "x"}])


class CliTest(unittest.TestCase):
    def test_dry_run_configures_own_logger_and_writes_nothing(self):
        saved_handlers = list(matcher.log.handlers)
        saved_level = matcher.log.level
        matcher.log.handlers.clear()
        try:
            with mock.patch.object(
                matcher,
                "match_intent_to_agenda",
                return_value=matcher.AgendaMatch(agenda_id="aaaa1111", score=0.9),
            ) as match, mock.patch.object(matcher, "create_agenda") as create, \
                 mock.patch.object(matcher, "add_item_to_agenda") as add, \
                 mock.patch.object(sys, "argv", ["agenda_matcher.py", "ir-1", "--dry-run"]):
                self.assertIsNone(matcher.main())
            match.assert_called_once_with("ir-1", threshold=0.6, allow_new=False)
            create.assert_not_called()
            add.assert_not_called()
            self.assertEqual(len(matcher.log.handlers), 1)
            self.assertEqual(matcher.log.level, __import__("logging").DEBUG)
        finally:
            matcher.log.handlers[:] = saved_handlers
            matcher.log.setLevel(saved_level)


class MatchFlowTest(unittest.TestCase):
    def test_fast_path_without_embedding_does_not_crash(self):
        """S3516 fix: skip_fetch used to read `ir` before it was assigned."""
        with mock.patch.object(matcher, "_get_open_agendas", return_value=[{"id": "aaaa1111"}]):
            out = matcher.match_intent_to_agenda("ir-1", skip_fetch=True)
        self.assertTrue(out.is_new)

    def test_fast_path_without_embedding_honours_allow_new_false(self):
        with mock.patch.object(matcher, "_get_open_agendas", return_value=[{"id": "aaaa1111"}]):
            out = matcher.match_intent_to_agenda("ir-1", skip_fetch=True, allow_new=False)
        self.assertTrue(out.skip)

    def test_missing_record_skips(self):
        with mock.patch.object(matcher, "fetch_intent_record", return_value=None):
            out = matcher.match_intent_to_agenda("ir-1")
        self.assertTrue(out.skip)

    def test_no_open_agendas_creates_when_allowed(self):
        with mock.patch.object(matcher, "fetch_intent_record", return_value={"system_id": "s"}), \
             mock.patch.object(matcher, "fetch_open_agendas", return_value=[]):
            out = matcher.match_intent_to_agenda("ir-1", allow_new=True)
        self.assertTrue(out.is_new)

    def test_no_open_agendas_skips_when_not_allowed(self):
        with mock.patch.object(matcher, "fetch_intent_record", return_value={"system_id": "s"}), \
             mock.patch.object(matcher, "fetch_open_agendas", return_value=[]):
            out = matcher.match_intent_to_agenda("ir-1", allow_new=False)
        self.assertTrue(out.skip)

    def test_embedding_failure_creates_when_allowed(self):
        with mock.patch.object(matcher, "fetch_intent_record", return_value={"system_id": "s"}), \
             mock.patch.object(matcher, "fetch_open_agendas", return_value=[{"id": "aaaa1111"}]), \
             mock.patch.object(matcher, "embed_texts", side_effect=RuntimeError("ollama down")):
            out = matcher.match_intent_to_agenda("ir-1", allow_new=True)
        self.assertTrue(out.is_new)

    def test_precomputed_embedding_matches(self):
        with mock.patch.object(matcher, "fetch_intent_record", return_value={"system_id": "s"}), \
             mock.patch.object(matcher, "fetch_open_agendas", return_value=[{"id": "aaaa1111"}]), \
             mock.patch.object(matcher, "_get_or_compute_centroid", return_value=(object(), "s")), \
             mock.patch.object(matcher, "_compute_centroid_similarity", return_value=0.9):
            out = matcher.match_intent_to_agenda("ir-1", precomputed_emb=object())
        self.assertEqual(out.agenda_id, "aaaa1111")
        self.assertEqual(out.score, 0.9)


class SourceShapeTest(unittest.TestCase):
    """The smell fixes themselves stay fixed."""

    def test_planner_literal_declared_once(self):
        with open(os.path.join(ROVER_DIR, "event_emitter.py"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertEqual(source.count('"rover.planner"'), 1)
        self.assertEqual(emitter.PLANNER_SOURCE, "rover.planner")

    def test_cli_does_not_configure_root_logger(self):
        with open(os.path.join(ROVER_DIR, "agenda_matcher.py"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn("logging.basicConfig", source)

    def test_cli_has_no_constant_return(self):
        with open(os.path.join(ROVER_DIR, "agenda_matcher.py"), encoding="utf-8") as fh:
            source = fh.read()
        self.assertNotIn("return 0\n", source)


if __name__ == "__main__":
    unittest.main()
