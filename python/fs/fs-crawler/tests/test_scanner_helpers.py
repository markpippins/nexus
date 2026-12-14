"""Tests for the scanner helpers extracted in the Sonar S3776 refactor.

These cover the seams the refactor created (scan-state normalization, progress
math, JSON decoding, resume-state selection, supported-file filtering) plus the
two public read paths that now delegate to them. No Redis and no MongoDB are
contacted: the fake client below answers the same calls the service makes.
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from services.scanner import ScannerService  # noqa: E402


class FakeRedis:
    """Minimal async stand-in for the Redis calls scanner.py makes."""

    def __init__(self, data=None):
        self.data = data or {}
        self.calls = []

    async def keys(self, pattern):
        self.calls.append(("keys", pattern))
        return list(self.data.keys())

    async def hgetall(self, key):
        self.calls.append(("hgetall", key))
        return dict(self.data.get(key, {}))

    async def hset(self, key, field=None, value=None, mapping=None):
        self.calls.append(("hset", key, field, value, mapping))
        bucket = self.data.setdefault(key, {})
        if mapping:
            bucket.update(mapping)
        elif field is not None:
            bucket[field] = value
        return 1

    async def hget(self, key, field, default=None):
        self.calls.append(("hget", key, field))
        return self.data.get(key, {}).get(field, default)

    async def expire(self, key, seconds):
        self.calls.append(("expire", key, seconds))
        return 1

    async def delete(self, *keys):
        self.calls.append(("delete", keys))
        for key in keys:
            self.data.pop(key, None)
        return len(keys)


def make_service(redis_client=None):
    service = ScannerService()
    # Pre-set both clients: _init_clients() would otherwise call the real
    # get_redis()/get_mongodb(), which raise when nothing is connected.
    service.mongodb = object()
    if redis_client is not None:
        service.redis_client = redis_client
    return service


class ParseScanStateTest(unittest.TestCase):
    def test_coerces_counters_and_json_fields(self):
        service = make_service()
        raw = {
            "files_processed": "7",
            "completed_files": json.dumps(["a.mp3", "b.mp3"]),
            "remaining_queue": json.dumps(["c.mp3"]),
            "status": "running",
        }

        state = service._parse_scan_state(raw)

        self.assertEqual(state["files_processed"], 7)
        self.assertEqual(state["completed_files"], ["a.mp3", "b.mp3"])
        self.assertEqual(state["remaining_queue"], ["c.mp3"])
        self.assertAlmostEqual(state["progress_percentage"], 233.33, places=2)
        self.assertTrue(state["is_active"])
        self.assertEqual(state["current_file"], "")
        self.assertEqual(state["current_directory"], "")

    def test_invalid_counter_falls_back_to_zero(self):
        service = make_service()
        state = service._parse_scan_state({"files_processed": "not-a-number"})
        self.assertEqual(state["files_processed"], 0)
        self.assertEqual(state["progress_percentage"], 0)

    def test_invalid_json_fields_fall_back_to_empty_lists(self):
        service = make_service()
        state = service._parse_scan_state(
            {"completed_files": "{not json", "remaining_queue": None}
        )
        self.assertEqual(state["completed_files"], [])
        self.assertEqual(state["remaining_queue"], [])

    def test_pending_is_active_and_completed_is_not(self):
        service = make_service()
        self.assertTrue(service._parse_scan_state({"status": "pending"})["is_active"])
        self.assertFalse(service._parse_scan_state({"status": "completed"})["is_active"])
        self.assertFalse(service._parse_scan_state({})["is_active"])

    def test_existing_current_pointers_are_kept(self):
        service = make_service()
        state = service._parse_scan_state(
            {"current_file": "/media/x.mp3", "current_directory": "/media"}
        )
        self.assertEqual(state["current_file"], "/media/x.mp3")
        self.assertEqual(state["current_directory"], "/media")


class ProgressPercentageTest(unittest.TestCase):
    def test_zero_expected_files_is_zero(self):
        self.assertEqual(ScannerService._progress_percentage({}), 0)
        self.assertEqual(
            ScannerService._progress_percentage({"completed_files": [], "remaining_queue": []}),
            0,
        )

    def test_ratio_is_rounded_to_two_places(self):
        state = {
            "files_processed": 1,
            "completed_files": ["a", "b", "c"],
            "remaining_queue": ["d", "e", "f"],
        }
        self.assertAlmostEqual(ScannerService._progress_percentage(state), 16.67, places=2)


class JsonListTest(unittest.TestCase):
    def test_decodes_a_list(self):
        self.assertEqual(ScannerService._decode_json_list('["a", "b"]'), ["a", "b"])

    def test_invalid_json_returns_none(self):
        self.assertIsNone(ScannerService._decode_json_list("{oops"))

    def test_scalar_json_is_returned_as_is(self):
        # Only the JSONDecodeError path is special-cased; a scalar decodes fine.
        self.assertEqual(ScannerService._decode_json_list("3"), 3)


class ResumeQueueTest(unittest.TestCase):
    def test_saved_queue_is_returned(self):
        service = make_service()
        queue = service._resume_file_queue({"remaining_queue": '["/a.mp3"]'})
        self.assertEqual(queue, ["/a.mp3"])

    def test_empty_queue_means_rebuild(self):
        service = make_service()
        self.assertIsNone(service._resume_file_queue({"remaining_queue": "[]"}))
        self.assertIsNone(service._resume_file_queue({}))

    def test_unparseable_queue_means_rebuild(self):
        service = make_service()
        self.assertIsNone(service._resume_file_queue({"remaining_queue": "nope"}))


class CompletedFilesTest(unittest.TestCase):
    def test_not_resuming_has_no_completed_set(self):
        service = make_service()
        self.assertEqual(service._completed_files({"resume": False}), set())

    def test_resuming_returns_the_stored_set(self):
        service = make_service()
        state = {"resume": True, "completed_files": '["/a.mp3", "/b.mp3"]'}
        self.assertEqual(service._completed_files(state), {"/a.mp3", "/b.mp3"})

    def test_unparseable_completed_files_is_empty(self):
        service = make_service()
        state = {"resume": True, "completed_files": "null"}
        self.assertEqual(service._completed_files(state), set())


class SupportedFilesTest(unittest.TestCase):
    def test_filters_completed_and_unsupported(self):
        service = make_service()
        files = ["keep.mp3", "done.mp3", "notes.docx.bak", "cover.jpg"]
        result = service._supported_files_in("/media", files, {"/media/done.mp3"})
        self.assertEqual(result, ["/media/keep.mp3", "/media/cover.jpg"])

    def test_uses_the_requested_root(self):
        service = make_service()
        self.assertEqual(
            service._supported_files_in("/music/album", ["x.flac"], set()),
            [os.path.join("/music/album", "x.flac")],
        )


class GetScanStatusTest(unittest.IsolatedAsyncioTestCase):
    async def test_mixed_scans_are_split_into_active_and_inactive(self):
        redis_client = FakeRedis(
            {
                "scan:state:1": {
                    "status": "running",
                    "files_processed": "2",
                    "completed_files": '["a"]',
                    "remaining_queue": '["b"]',
                },
                "scan:state:2": {"status": "completed", "files_processed": "5"},
            }
        )
        service = make_service(redis_client)

        status = await service.get_scan_status()

        self.assertEqual(status["total_scans"], 2)
        self.assertEqual(status["active_scans"], 1)
        self.assertEqual(status["inactive_scans"], 1)
        self.assertEqual(status["active_scan_details"][0]["status"], "running")

    async def test_empty_redis_reports_no_scans(self):
        service = make_service(FakeRedis({}))
        status = await service.get_scan_status()
        self.assertEqual(status["total_scans"], 0)
        self.assertEqual(status["scans"], [])

    async def test_blank_hash_is_ignored(self):
        redis_client = FakeRedis({"scan:state:1": {}})
        service = make_service(redis_client)
        status = await service.get_scan_status()
        self.assertEqual(status["total_scans"], 0)


class BuildResumableQueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_resume_returns_the_saved_queue_without_walking(self):
        service = make_service(FakeRedis({}))

        async def fail_walk(*_args, **_kwargs):
            raise AssertionError("os.walk must not run when resuming")

        original_walk = os.walk
        os.walk = fail_walk
        try:
            queue = await service._build_resumable_file_queue(
                "/never", {"resume": True, "remaining_queue": '["/saved.mp3"]'}
            )
        finally:
            os.walk = original_walk

        self.assertEqual(queue, ["/saved.mp3"])

    async def test_walk_collects_supported_files_and_skips_completed(self):
        service = make_service(FakeRedis({}))
        processed = []

        async def record_directory(path):
            # Checked here: the temp tree is gone by the time we assert.
            self.assertTrue(os.path.isdir(path), path)
            processed.append(path)

        service._process_directory = record_directory

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "one.mp3").write_bytes(b"x")
            Path(tmp, "two.txt").write_text("x")
            Path(tmp, "skip.log").write_text("x")
            Path(tmp, "album").mkdir()
            Path(tmp, "album", "three.jpg").write_bytes(b"x")

            queue = await service._build_resumable_file_queue(
                tmp,
                {
                    "resume": True,
                    "completed_files": json.dumps([str(Path(tmp, "one.mp3"))]),
                },
            )

        self.assertEqual(
            sorted(os.path.relpath(path, tmp) for path in queue),
            ["album/three.jpg", "two.txt"],
        )
        self.assertTrue(processed)


class StateLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_new_scan_state_is_written_when_absent(self):
        redis_client = FakeRedis({})
        service = make_service(redis_client)

        state = await service._get_or_create_scan_state("/media", deep_scan=True)

        self.assertEqual(state["status"], "running")
        self.assertEqual(state["deep_scan"], "True")
        self.assertTrue(any(call[0] == "hset" for call in redis_client.calls))

    async def test_running_state_is_resumed(self):
        redis_client = FakeRedis({"scan:state:0": {"status": "running"}})
        service = make_service(redis_client)
        service._redis = _fixed_prefix_redis(redis_client)

        state = await service._get_or_create_scan_state("/media", deep_scan=False)

        # The fake ignores the hash suffix, so the running row is found.
        self.assertTrue(state["resume"])

    async def test_mark_file_completed_appends_and_trims(self):
        redis_client = FakeRedis({"scan:state:1": {"completed_files": "[]"}})
        service = make_service(redis_client)

        await service._mark_file_completed("scan:state:1", "/media/a.mp3")

        stored = json.loads(redis_client.data["scan:state:1"]["completed_files"])
        self.assertEqual(stored, ["/media/a.mp3"])

    async def test_mark_file_completed_tolerates_bad_state(self):
        redis_client = FakeRedis({"scan:state:1": {"completed_files": "oops"}})
        service = make_service(redis_client)

        await service._mark_file_completed("scan:state:1", "/media/a.mp3")
        # An unparseable list is logged and leaves the state untouched.
        self.assertEqual(redis_client.data["scan:state:1"]["completed_files"], "oops")

    async def test_checkpoint_stores_progress_and_queue(self):
        redis_client = FakeRedis({})
        service = make_service(redis_client)

        await service._update_scan_checkpoint("scan:state:1", 4, ["/a", "/b"])

        bucket = redis_client.data["scan:state:1"]
        self.assertEqual(bucket["files_processed"], 4)
        self.assertEqual(json.loads(bucket["remaining_queue"]), ["/a", "/b"])

    async def test_complete_and_failed_states_set_status_and_ttl(self):
        redis_client = FakeRedis({})
        service = make_service(redis_client)

        await service._complete_scan("scan:state:1", 9)
        await service._mark_scan_failed("scan:state:2", "boom")

        self.assertEqual(redis_client.data["scan:state:1"]["status"], "completed")
        self.assertEqual(redis_client.data["scan:state:2"]["status"], "failed")
        expirations = {call[0]: call for call in redis_client.calls if call[0] == "expire"}
        self.assertIn("expire", expirations)

    async def test_stop_all_scans_only_cancels_running(self):
        redis_client = FakeRedis(
            {
                "scan:state:1": {"status": "running"},
                "scan:state:2": {"status": "completed"},
            }
        )
        service = make_service(redis_client)

        stopped = await service.stop_all_scans()

        self.assertEqual(stopped, 1)
        self.assertEqual(redis_client.data["scan:state:1"]["status"], "cancelled")
        self.assertEqual(redis_client.data["scan:state:2"]["status"], "completed")

    async def test_cleanup_deletes_old_and_malformed_states(self):
        redis_client = FakeRedis(
            {
                "scan:state:old": {"started_at": "2020-01-01T00:00:00"},
                "scan:state:bad": {"started_at": "not-a-date"},
                "scan:state:new": {"started_at": datetime.utcnow().isoformat()},
            }
        )
        service = make_service(redis_client)

        cleaned = await service.cleanup_old_scan_states(max_age_days=30)

        self.assertEqual(cleaned, 2)
        self.assertNotIn("scan:state:old", redis_client.data)
        self.assertIn("scan:state:new", redis_client.data)

    async def test_resume_failed_scans_counts_live_running_scans(self):
        redis_client = FakeRedis(
            {
                "scan:state:1": {"status": "running", "path": "/media"},
                "scan:state:2": {"status": "running", "path": "/missing"},
                "scan:state:3": {"status": "completed", "path": "/media"},
            }
        )
        service = make_service(redis_client)
        scheduled = []

        async def record_scan(root_path, deep_scan):
            scheduled.append((root_path, deep_scan))
            return None

        service.scan_path = record_scan
        original_create_task = __import__("asyncio").create_task

        def create_task(coro):
            scheduled.append("task")
            coro.close()
            return None

        import asyncio

        asyncio.create_task = create_task
        try:
            resumed = await service.resume_failed_scans()
        finally:
            asyncio.create_task = original_create_task

        self.assertEqual(resumed, 1)
        self.assertIn("task", scheduled)

    async def test_batch_processing_counts_successes(self):
        redis_client = FakeRedis({})
        service = make_service(redis_client)

        async def process(path):
            return path.endswith("ok.mp3")

        service._process_single_file = process

        processed = await service._process_file_batch_with_checkpoints(
            ["/a/ok.mp3", "/a/bad.mp3"], "scan:state:1"
        )

        self.assertEqual(processed, 1)


def _fixed_prefix_redis(redis_client):
    """Scanner _redis wrapper that ignores the computed key suffix."""

    async def call(method, *args, default=None, **kwargs):
        if method == "hgetall":
            data = redis_client.data
            return dict(next(iter(data.values()))) if data else {}
        return await getattr(redis_client, method)(*args, **kwargs)

    return call


if __name__ == "__main__":
    unittest.main()
