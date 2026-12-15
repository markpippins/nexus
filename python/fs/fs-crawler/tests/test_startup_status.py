"""Tests for the startup service status read/write paths.

The S1192 refactor replaced repeated Redis literals with SYSTEM_STATUS_KEY and
the FIELD_* constants. These tests pin the values (so the writer and readers
cannot drift) and exercise the read/write paths against a fake Redis client.
"""

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from services import startup  # noqa: E402
from services.startup import StartupService  # noqa: E402


class FakeRedis:
    def __init__(self):
        self.hashes = {}
        self.values = {}
        self.deleted = []
        self.calls = []

    async def set(self, key, value):
        self.calls.append(("set", key))
        self.values[key] = value
        return True

    async def hset(self, key, field=None, value=None, mapping=None):
        self.calls.append(("hset", key, field, value, mapping))
        bucket = self.hashes.setdefault(key, {})
        if mapping:
            bucket.update(mapping)
        elif field is not None:
            bucket[field] = value
        return 1

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def keys(self, pattern):
        prefix = pattern.rstrip("*")
        return [key for key in self.hashes if key.startswith(prefix)]

    async def ttl(self, key):
        return -1

    async def delete(self, *keys):
        self.deleted.extend(keys)
        return len(keys)


class FakeCollection:
    def __init__(self, count):
        self.count = count

    async def count_documents(self, _query):
        return self.count


class FakeMongo:
    def __init__(self, files=0, directories=0):
        self.file_metadata = FakeCollection(files)
        self.directory_metadata = FakeCollection(directories)


def make_service(redis_client):
    service = StartupService()
    service.scanner_service = mock.AsyncMock()
    return service


class ConstantValueTest(unittest.TestCase):
    def test_key_and_field_values_are_unchanged(self):
        self.assertEqual(startup.SYSTEM_STATUS_KEY, "system:status")
        self.assertEqual(startup.FIELD_STATUS, "status")
        self.assertEqual(startup.FIELD_VERSION, "version")
        self.assertEqual(startup.FIELD_STARTUP_TIME, "startup_time")


class InitializeSystemStateTest(unittest.IsolatedAsyncioTestCase):
    async def test_writes_status_hash_under_the_constant_key(self):
        redis_client = FakeRedis()
        service = make_service(redis_client)

        with mock.patch.object(startup, "get_redis", return_value=redis_client):
            await service._initialize_system_state()

        status = redis_client.hashes["system:status"]
        self.assertEqual(status["status"], "running")
        self.assertEqual(status["version"], "2.0.0")
        self.assertIn("startup_time", status)
        self.assertIn("system:startup_time", redis_client.values)
        self.assertIn("system:config", redis_client.hashes)


class GetSystemStatusTest(unittest.IsolatedAsyncioTestCase):
    async def test_status_counts_running_scans_and_databases(self):
        redis_client = FakeRedis()
        redis_client.hashes["system:status"] = {
            "status": "running",
            "version": "2.0.0",
            "startup_time": (datetime.utcnow() - timedelta(seconds=30)).isoformat(),
        }
        redis_client.hashes["scan:state:running"] = {"status": "running"}
        redis_client.hashes["scan:state:done"] = {"status": "completed"}
        service = make_service(redis_client)
        mongo = FakeMongo(files=12, directories=3)

        with mock.patch.object(startup, "get_redis", return_value=redis_client), \
             mock.patch.object(startup, "get_mongodb", return_value=mongo):
            status = await service.get_system_status()

        self.assertEqual(status["system_status"], "running")
        self.assertEqual(status["version"], "2.0.0")
        self.assertEqual(status["active_scans"], 1)
        self.assertEqual(status["total_files_indexed"], 12)
        self.assertEqual(status["total_directories"], 3)
        self.assertGreaterEqual(status["uptime_seconds"], 29)

    async def test_unknown_status_when_hash_is_empty(self):
        redis_client = FakeRedis()
        service = make_service(redis_client)

        with mock.patch.object(startup, "get_redis", return_value=redis_client), \
             mock.patch.object(startup, "get_mongodb", return_value=FakeMongo()):
            status = await service.get_system_status()

        self.assertEqual(status["system_status"], "unknown")
        self.assertEqual(status["version"], "unknown")
        self.assertEqual(status["uptime_seconds"], 0)
        self.assertEqual(status["active_scans"], 0)


class UptimeTest(unittest.TestCase):
    def test_missing_timestamp_is_zero(self):
        self.assertEqual(StartupService()._calculate_uptime(None), 0)

    def test_invalid_timestamp_is_zero(self):
        self.assertEqual(StartupService()._calculate_uptime("not-a-date"), 0)

    def test_past_timestamp_is_positive(self):
        started = (datetime.utcnow() - timedelta(minutes=2)).isoformat()
        self.assertGreaterEqual(StartupService()._calculate_uptime(started), 119)


class LifecycleStepsTest(unittest.IsolatedAsyncioTestCase):
    async def test_validate_connections_tolerates_failures(self):
        service = make_service(FakeRedis())

        async def fake_session():
            raise RuntimeError("mysql down")

        with mock.patch.object(startup, "ensure_redis_healthy", return_value=False), \
             mock.patch.object(startup, "get_mongodb", side_effect=RuntimeError("mongo down")), \
             mock.patch.object(startup, "get_mysql_session", side_effect=fake_session):
            await service._validate_connections()

    async def test_resume_operations_swallows_scanner_errors(self):
        service = make_service(FakeRedis())
        service.scanner_service.resume_failed_scans.side_effect = RuntimeError("boom")

        await service._resume_interrupted_operations()

        service.scanner_service.resume_failed_scans.assert_awaited_once()

    async def test_cleanup_stale_data_runs_both_cleanups(self):
        service = make_service(FakeRedis())
        service.scanner_service.cleanup_old_scan_states.return_value = 2
        calls = []

        async def record_cleanup():
            calls.append("redis")

        service._cleanup_redis_keys = record_cleanup

        await service._cleanup_stale_data()

        service.scanner_service.cleanup_old_scan_states.assert_awaited_once()
        self.assertEqual(calls, ["redis"])

    async def test_cleanup_stale_data_tolerates_errors(self):
        service = make_service(FakeRedis())
        service.scanner_service.cleanup_old_scan_states.side_effect = RuntimeError("boom")

        async def record_cleanup():
            raise AssertionError("redis cleanup must not run after a failure")

        service._cleanup_redis_keys = record_cleanup

        await service._cleanup_stale_data()


class ShutdownAndCleanupTest(unittest.IsolatedAsyncioTestCase):
    async def test_graceful_shutdown_marks_the_status_field(self):
        redis_client = FakeRedis()
        service = make_service(redis_client)

        with mock.patch.object(startup, "get_redis", return_value=redis_client):
            await service.graceful_shutdown()

        self.assertEqual(
            redis_client.hashes["system:status"]["status"], "shutting_down"
        )

    async def test_cleanup_deletes_temp_keys_and_stale_locks(self):
        redis_client = FakeRedis()
        redis_client.hashes = {}
        redis_client.temp_keys = ["temp:a", "temp:b"]
        redis_client.lock_keys = ["lock:stale"]

        async def keys(pattern):
            if pattern == "temp:*":
                return redis_client.temp_keys
            if pattern == "lock:*":
                return redis_client.lock_keys
            return []

        redis_client.keys = keys
        service = make_service(redis_client)

        with mock.patch.object(startup, "get_redis", return_value=redis_client):
            await service._cleanup_redis_keys()

        self.assertEqual(
            sorted(redis_client.deleted), ["lock:stale", "temp:a", "temp:b"]
        )


if __name__ == "__main__":
    unittest.main()
