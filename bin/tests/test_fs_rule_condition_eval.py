"""Hermetic tests for the extracted fs-crawler rule condition logic.

Plan 0018 counts two CRITICAL python:S3776 findings in
app/services/rules_engine.py: ``_evaluate_condition`` (17 branches, depth 13)
and ``_get_condition_value`` (22 branches, depth 21). The decision logic moved
to app/services/rule_condition_eval.py, which has stdlib imports only, so this
suite runs in the guard tier with no motor, pydantic or fastapi.

The rules engine keeps the thin wrappers; this suite pins their contract:
- every operator keeps the exact previous semantics, including stringifying
  both sides for contains/starts_with and letting type errors escape to the
  wrapper that logs them
- case folding only touches str/str pairs and only when case_sensitive is off
- target extraction keeps every field mapping, the duplicate-count default of
  1, the is_best_quality default of False, and the 1-based quality rank

Run:
  python3 -m pytest bin/tests/test_fs_rule_condition_eval.py -v
"""

from __future__ import annotations

import importlib.util
import os
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MODULE_PATH = os.path.join(
    REPO_ROOT,
    "python",
    "fs",
    "fs-crawler",
    "app",
    "services",
    "rule_condition_eval.py",
)


def _load():
    spec = importlib.util.spec_from_file_location("rule_condition_eval", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


eval_mod = _load()


class CompareTest(unittest.TestCase):
    def test_equality(self):
        self.assertTrue(eval_mod.compare("equals", "a", "a"))
        self.assertFalse(eval_mod.compare("equals", "a", "b"))

    def test_inequality(self):
        self.assertTrue(eval_mod.compare("not_equals", "a", "b"))
        self.assertFalse(eval_mod.compare("not_equals", "a", "a"))

    def test_numeric_orderings(self):
        self.assertTrue(eval_mod.compare("greater_than", 320, 96))
        self.assertFalse(eval_mod.compare("greater_than", 96, 320))
        self.assertTrue(eval_mod.compare("less_than", 96, 320))
        self.assertTrue(eval_mod.compare("greater_equal", 96, 96))
        self.assertTrue(eval_mod.compare("less_equal", 96, 96))
        self.assertFalse(eval_mod.compare("less_equal", 97, 96))

    def test_contains_stringifies_both_sides(self):
        self.assertTrue(eval_mod.compare("contains", "audio/mpeg", "mpeg"))
        self.assertTrue(eval_mod.compare("contains", 12345, 234))
        self.assertFalse(eval_mod.compare("not_contains", "audio/mpeg", "mpeg"))

    def test_prefix_and_suffix(self):
        self.assertTrue(eval_mod.compare("starts_with", "/albums/x.flac", "/albums"))
        self.assertFalse(eval_mod.compare("starts_with", "/misc/x.mp3", "/albums"))
        self.assertTrue(eval_mod.compare("ends_with", "/misc/x.mp3", ".mp3"))
        self.assertFalse(eval_mod.compare("ends_with", "/misc/x.mp3", ".flac"))

    def test_membership(self):
        self.assertTrue(eval_mod.compare("in_list", "MP3", ["MP3", "AAC"]))
        self.assertFalse(eval_mod.compare("in_list", "FLAC", ["MP3", "AAC"]))
        self.assertTrue(eval_mod.compare("not_in_list", "FLAC", ["MP3", "AAC"]))

    def test_membership_type_error_escapes(self):
        # The rules engine wrapper catches this, logs, and returns False.
        with self.assertRaises(TypeError):
            eval_mod.compare("in_list", "MP3", None)

    def test_regex(self):
        self.assertTrue(eval_mod.compare("regex_match", "track_01.flac", r"^track_\d+"))
        self.assertFalse(eval_mod.compare("regex_match", "song.flac", r"^track_\d+"))

    def test_unknown_operator_is_not_a_match(self):
        self.assertFalse(eval_mod.compare("made_up", "a", "a"))

    def test_comparison_mismatch_type_error_escapes(self):
        with self.assertRaises(TypeError):
            eval_mod.compare("greater_than", "a", 1)


class FoldCaseTest(unittest.TestCase):
    def test_lowercases_string_pairs(self):
        self.assertEqual(eval_mod.fold_case("MP3", "mp3", False), ("mp3", "mp3"))

    def test_case_sensitive_pair_untouched(self):
        self.assertEqual(eval_mod.fold_case("MP3", "mp3", True), ("MP3", "mp3"))

    def test_mixed_types_untouched(self):
        self.assertEqual(eval_mod.fold_case("320", 320, False), ("320", 320))
        self.assertEqual(eval_mod.fold_case(320, 320, False), (320, 320))


class ExtractValueTest(unittest.TestCase):
    def test_file_fields(self):
        meta = {
            "absolute_path": "/albums/a.flac",
            "filename": "a.flac",
            "file_size": 1024,
            "file_extension": ".flac",
            "quality_score": 87.5,
            "path_type": "album",
        }
        self.assertEqual(eval_mod.extract_value("file_path", meta), "/albums/a.flac")
        self.assertEqual(eval_mod.extract_value("file_name", meta), "a.flac")
        self.assertEqual(eval_mod.extract_value("file_size", meta), 1024)
        self.assertEqual(eval_mod.extract_value("file_extension", meta), ".flac")
        self.assertEqual(eval_mod.extract_value("quality_score", meta), 87.5)
        self.assertEqual(eval_mod.extract_value("path_type", meta), "album")

    def test_audio_fields_read_nested_metadata(self):
        meta = {"metadata": {"bitrate": 320, "codec": "MP3", "artist": "A"}}
        self.assertEqual(eval_mod.extract_value("bitrate", meta), 320)
        self.assertEqual(eval_mod.extract_value("codec", meta), "MP3")
        self.assertEqual(eval_mod.extract_value("artist", meta), "A")
        self.assertIsNone(eval_mod.extract_value("sample_rate", meta))

    def test_missing_metadata_document_is_none_not_a_crash(self):
        self.assertIsNone(eval_mod.extract_value("title", {}))
        self.assertIsNone(eval_mod.extract_value("title", {"metadata": None}))

    def test_duplicate_count_defaults_to_one(self):
        self.assertEqual(eval_mod.extract_value("duplicate_count", {}, None), 1)
        self.assertEqual(eval_mod.extract_value("duplicate_count", {}, {}), 1)
        self.assertEqual(
            eval_mod.extract_value("duplicate_count", {}, {"file_count": 4}), 4
        )

    def test_is_best_quality_defaults_false(self):
        self.assertFalse(eval_mod.extract_value("is_best_quality", {}))
        self.assertTrue(eval_mod.extract_value("is_best_quality", {"is_best_quality": True}))

    def test_quality_rank_without_group_is_one(self):
        self.assertEqual(eval_mod.extract_value("quality_rank", {"_id": "a"}, None), 1)

    def test_quality_rank_orders_by_score(self):
        meta = {"_id": 7}
        group = {
            "file_count": 3,
            "files": [
                {"file_id": "7", "quality_score": 50},
                {"file_id": "8", "quality_score": 90},
                {"file_id": "9", "quality_score": 70},
            ],
        }
        self.assertEqual(eval_mod.extract_value("quality_rank", meta, group), 3)

    def test_quality_rank_best_file(self):
        meta = {"_id": "8"}
        group = {"files": [{"file_id": "8", "quality_score": 90}, {"file_id": "9", "quality_score": 10}]}
        self.assertEqual(eval_mod.extract_value("quality_rank", meta, group), 1)

    def test_quality_rank_unknown_file_is_one(self):
        meta = {"_id": "missing"}
        group = {"files": [{"file_id": "8", "quality_score": 90}]}
        self.assertEqual(eval_mod.extract_value("quality_rank", meta, group), 1)

    def test_library_targets_are_not_extracted(self):
        # LIBRARY_PATH / LIBRARY_NAME were never handled by the original
        # function either; they must keep returning None.
        self.assertIsNone(eval_mod.extract_value("library_path", {}))
        self.assertIsNone(eval_mod.extract_value("library_name", {}))

    def test_unknown_target_is_none(self):
        self.assertIsNone(eval_mod.extract_value("nonsense", {"absolute_path": "/x"}))


if __name__ == "__main__":
    unittest.main()
