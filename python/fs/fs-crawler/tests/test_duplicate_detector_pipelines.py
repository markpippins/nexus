"""Tests for the duplicate detector after the S1192 constant extraction.

The Mongo field and operator names now live in module constants. These tests
pin that the aggregation pipelines still send the same literal keys to Mongo,
and cover the resolution rules and statistics paths.
"""

import sys
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from services import duplicate_detector as dd  # noqa: E402
from services.duplicate_detector import DuplicateDetector  # noqa: E402


class FakeCursor:
    def __init__(self, docs):
        self.docs = list(docs)

    def __aiter__(self):
        async def gen():
            for doc in self.docs:
                yield doc

        return gen()

    async def to_list(self, _length):
        return list(self.docs)

    def limit(self, _count):
        return self


class FakeCollection:
    def __init__(self, groups=None, count=0, candidates=None):
        self.groups = groups or []
        self.count = count
        self.candidates = candidates or []
        self.pipelines = []
        self.find_calls = []
        self.count_queries = []

    def aggregate(self, pipeline):
        self.pipelines.append(pipeline)
        return FakeCursor(self.groups)

    def find(self, query, projection=None):
        self.find_calls.append((query, projection))
        return FakeCursor(self.candidates)

    async def count_documents(self, query):
        self.count_queries.append(query)
        return self.count


class FakeMongo:
    def __init__(self, collection):
        self.file_metadata = collection


def make_detector(collection):
    detector = DuplicateDetector()
    detector.mongodb = FakeMongo(collection)
    detector.redis_client = object()
    return detector


class ConstantValuesTest(unittest.TestCase):
    def test_mongo_literals_are_unchanged(self):
        self.assertEqual(dd.FIELD_ID, "_id")
        self.assertEqual(dd.FIELD_FILES, "files")
        self.assertEqual(dd.FIELD_COUNT, "count")
        self.assertEqual(dd.FIELD_PATH_TYPE, "path_type")
        self.assertEqual(dd.FIELD_QUALITY_SCORE, "quality_score")
        self.assertEqual(dd.FIELD_FILE_ID, "file_id")
        self.assertEqual(dd.FIELD_FILE_SIZE, "file_size")
        self.assertEqual(dd.FIELD_DELETION_CANDIDATE, "deletion_candidate")
        self.assertEqual(dd.FIELD_DELETION_CANDIDATES, "deletion_candidates")
        self.assertEqual(dd.PATH_TYPE_MISC, "misc")
        self.assertEqual(dd.OP_MATCH, "$match")
        self.assertEqual(dd.OP_GROUP, "$group")
        self.assertEqual(dd.OP_SUM, "$sum")
        self.assertEqual(dd.OP_EXISTS, "$exists")
        self.assertEqual(dd.OP_NE, "$ne")
        self.assertEqual(dd.OP_GT, "$gt")
        self.assertEqual(dd.STAT_GROUPS_PROCESSED, "groups_processed")
        self.assertEqual(dd.STAT_FILES_MARKED, "files_marked_for_deletion")
        self.assertEqual(dd.STAT_BEST_QUALITY_MARKED, "best_quality_marked")


class FingerprintPipelineTest(unittest.IsolatedAsyncioTestCase):
    async def test_pipeline_keeps_its_shape_and_maps_groups(self):
        collection = FakeCollection(
            groups=[{"_id": "fp-1", "count": 2, "files": [{"file_id": "a"}]}]
        )
        detector = make_detector(collection)

        groups = await detector.find_duplicates_by_fingerprint(limit=5)

        pipeline = collection.pipelines[0]
        self.assertEqual(pipeline[0], {"$match": {
            "file_category": "audio",
            "audio_fingerprint": {"$exists": True, "$ne": None},
        }})
        self.assertIn("$group", pipeline[1])
        self.assertEqual(pipeline[1]["$group"]["_id"], "$audio_fingerprint")
        self.assertEqual(pipeline[1]["$group"]["count"], {"$sum": 1})
        self.assertEqual(pipeline[2], {"$match": {"count": {"$gt": 1}}})
        self.assertEqual(pipeline[3], {"$limit": 5})
        self.assertEqual(
            groups, [{"fingerprint": "fp-1", "file_count": 2, "files": [{"file_id": "a"}]}]
        )


class ContentHashPipelineTest(unittest.IsolatedAsyncioTestCase):
    async def test_pipeline_matches_on_content_hash(self):
        collection = FakeCollection(
            groups=[{"_id": "hash-1", "count": 3, "files": []}]
        )
        detector = make_detector(collection)

        groups = await detector.find_duplicates_by_content_hash(limit=10)

        pipeline = collection.pipelines[0]
        self.assertEqual(pipeline[0], {"$match": {"content_hash": {"$exists": True, "$ne": ""}}})
        self.assertEqual(pipeline[1]["$group"]["_id"], "$content_hash")
        self.assertEqual(pipeline[3], {"$limit": 10})
        self.assertEqual(groups[0]["content_hash"], "hash-1")


class ShouldDeleteFileTest(unittest.IsolatedAsyncioTestCase):
    def test_much_lower_quality_is_deleted(self):
        detector = make_detector(FakeCollection())
        best = {"quality_score": 500, "path_type": "album"}
        candidate = {"quality_score": 100, "path_type": "album"}

        should_delete, reason = self._run(detector, best, candidate)

        self.assertTrue(should_delete)
        self.assertIn("score diff", reason)

    def test_moderate_gap_deletes_only_from_less_organized_path(self):
        detector = make_detector(FakeCollection())
        best = {"quality_score": 300, "path_type": "album"}
        candidate = {"quality_score": 200, "path_type": "misc"}

        should_delete, _ = self._run(detector, best, candidate)

        self.assertTrue(should_delete)

    def test_moderate_gap_in_album_path_is_kept(self):
        detector = make_detector(FakeCollection())
        best = {"quality_score": 300, "path_type": "album"}
        candidate = {"quality_score": 200, "path_type": "album"}

        should_delete, _ = self._run(detector, best, candidate)

        self.assertFalse(should_delete)

    def test_similar_quality_prefers_the_better_path(self):
        detector = make_detector(FakeCollection())
        best = {"quality_score": 300, "path_type": "album"}
        candidate = {"quality_score": 280, "path_type": "misc"}

        should_delete, reason = self._run(detector, best, candidate)

        self.assertTrue(should_delete)
        self.assertIn("less preferred path", reason)

    def test_similar_quality_same_path_is_kept(self):
        detector = make_detector(FakeCollection())
        best = {"quality_score": 300, "path_type": "misc"}
        candidate = {"quality_score": 280, "path_type": "misc"}

        should_delete, reason = self._run(detector, best, candidate)

        self.assertFalse(should_delete)
        self.assertIn("No deletion criteria", reason)

    @staticmethod
    def _run(detector, best, candidate):
        import asyncio

        return asyncio.run(detector._should_delete_file(best, candidate))


class ResolveGroupTest(unittest.IsolatedAsyncioTestCase):
    async def test_best_file_is_kept_and_inferior_candidates_are_listed(self):
        detector = make_detector(FakeCollection())
        group = {
            "fingerprint": "fp",
            "files": [
                {"file_id": "low", "quality_score": 100, "path_type": "misc", "file_size": 1},
                {"file_id": "high", "quality_score": 500, "path_type": "album", "file_size": 10},
            ],
        }

        resolution = await detector.resolve_duplicate_group(group)

        self.assertEqual(resolution["best_file"]["file_id"], "high")
        self.assertEqual(len(resolution["inferior_files"]), 1)
        self.assertEqual(
            [file["file_id"] for file in resolution["deletion_candidates"]], ["low"]
        )
        self.assertTrue(resolution["reasons"])


class ProcessDuplicatesTest(unittest.IsolatedAsyncioTestCase):
    async def test_statistics_count_groups_and_candidates(self):
        detector = make_detector(FakeCollection())
        group = {
            "fingerprint": "fp",
            "files": [
                {"file_id": "low", "quality_score": 100, "path_type": "misc", "file_size": 1},
                {"file_id": "high", "quality_score": 500, "path_type": "album", "file_size": 10},
            ],
        }

        async def by_fingerprint(_limit):
            return [group]

        async def by_hash(_limit):
            return []

        detector.find_duplicates_by_fingerprint = by_fingerprint
        detector.find_duplicates_by_content_hash = by_hash

        stats = await detector.process_all_duplicates(batch_size=10)

        self.assertEqual(stats["groups_processed"], 1)
        self.assertEqual(stats["files_marked_for_deletion"], 1)
        self.assertEqual(stats["best_quality_marked"], 0)


class StatisticsAndCandidatesTest(unittest.IsolatedAsyncioTestCase):
    async def test_duplicate_statistics_reads_counts(self):
        collection = FakeCollection(groups=[{"groups": 4, "total_files": 9}], count=2)
        detector = make_detector(collection)

        stats = await detector.get_duplicate_statistics()

        self.assertEqual(stats["duplicate_groups"], 4)
        self.assertEqual(stats["duplicate_files"], 9)
        self.assertEqual(stats["deletion_candidates"], 2)
        self.assertEqual(stats["best_quality_files"], 2)
        self.assertEqual(collection.pipelines[0][0], {"$match": {"audio_fingerprint": {"$exists": True, "$ne": None}}})

    async def test_duplicate_statistics_empty_pipeline_result(self):
        detector = make_detector(FakeCollection(groups=[]))

        stats = await detector.get_duplicate_statistics()

        self.assertEqual(stats["duplicate_groups"], 0)
        self.assertEqual(stats["duplicate_files"], 0)

    async def test_deletion_candidates_query_uses_the_constant(self):
        collection = FakeCollection(candidates=[{"absolute_path": "/x.mp3"}])
        detector = make_detector(collection)

        candidates = await detector.get_deletion_candidates(limit=5)

        self.assertEqual(candidates, [{"absolute_path": "/x.mp3"}])
        query, projection = collection.find_calls[0]
        self.assertEqual(query, {"deletion_candidate": True})
        self.assertEqual(projection["file_size"], 1)


if __name__ == "__main__":
    unittest.main()
