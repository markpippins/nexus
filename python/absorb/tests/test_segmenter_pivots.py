import sys
import types
import unittest

from absorb.docklang import compile_docklang
from absorb.segmenter import annotate_title_pivots

try:
    from absorb.runner import insert_segment
except ModuleNotFoundError as exc:
    if exc.name != "psycopg2":
        raise
    psycopg2 = types.ModuleType("psycopg2")
    psycopg2.connect = lambda *args, **kwargs: None
    psycopg2.InterfaceError = type("InterfaceError", (Exception,), {})
    psycopg2.OperationalError = type("OperationalError", (Exception,), {})
    extras = types.ModuleType("psycopg2.extras")
    extras.RealDictCursor = object
    psycopg2.extras = extras
    sys.modules["psycopg2"] = psycopg2
    sys.modules["psycopg2.extras"] = extras
    sys.modules.pop("absorb.runner", None)
    from absorb.runner import insert_segment


class FakeCursor:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params):
        self.calls.append((sql, params))


class TestTitlePivots(unittest.TestCase):
    def test_aligned_and_mid_thread_pivot(self):
        turns = [
            {"index": 0, "role": "user", "content_md": "design the importer"},
            {"index": 1, "role": "assistant", "content_md": "Here is the importer design."},
            {"index": 2, "role": "user", "content_md": "Now explain the recipe substitutions."},
        ]
        segments = [
            {"segment_index": 0, "start_turn": 0, "end_turn": 1, "is_filler": [False, False]},
            {"segment_index": 1, "start_turn": 2, "end_turn": 2, "is_filler": [False]},
        ]
        result = annotate_title_pivots("Design importer", turns, segments)
        self.assertGreater(result[0]["title_overlap"], 0.08)
        self.assertFalse(result[0]["pivot_from_title"])
        self.assertEqual(result[1]["title_overlap"], 0.0)
        self.assertTrue(result[1]["pivot_from_title"])

    def test_filler_exclusion_empty_title_and_turn_range(self):
        turns = [
            {"index": 0, "role": "assistant", "content_md": "yes"},
            {"index": 1, "role": "user", "content_md": "new topic"},
        ]
        segments = [{"segment_index": 0, "start_turn": 0, "end_turn": 1,
                     "is_filler": [True, False]}]
        result = annotate_title_pivots("yes", turns, segments)
        self.assertEqual(result[0]["title_overlap"], 0.0)
        self.assertEqual(result[0]["turn_range"], [0, 1])
        self.assertFalse(result[0]["pivot_from_title"])
        empty = annotate_title_pivots("", turns, segments)
        self.assertFalse(empty[0]["pivot_from_title"])
        self.assertEqual(empty[0]["title_overlap"], 0.0)
        self.assertEqual(segments[0].get("title_overlap"), None)

    def test_docklang_provenance_is_additive(self):
        doc = {"title": "Topic", "turns": [
            {"index": 0, "role": "user", "content_md": "new material"},
        ]}
        dock = compile_docklang(doc, [{
            "segment_index": 0, "start_turn": 0, "end_turn": 0,
            "turn_count": 1, "heading": "New", "is_filler": [False],
            "pivot_from_title": True, "title_overlap": 0.0, "turn_range": [0, 0],
        }])
        provenance = dock["discourse_units"][0]["provenance"]
        self.assertTrue(provenance["pivot_from_title"])
        self.assertEqual(provenance["title_overlap"], 0.0)
        self.assertEqual(provenance["turn_range"], [0, 0])

    def test_runner_segment_insert_persists_is_filler(self):
        cursor = FakeCursor()
        insert_segment(cursor, "doc-1", {
            "segment_index": 2, "start_turn": 3, "end_turn": 4,
            "boundary_reason": "topic_drift", "heading": "Topic",
            "is_filler": [True, False],
        })
        sql, params = cursor.calls[0]
        self.assertIn("is_filler", sql)
        self.assertEqual(params[-1], [True, False])


if __name__ == "__main__":
    unittest.main()
