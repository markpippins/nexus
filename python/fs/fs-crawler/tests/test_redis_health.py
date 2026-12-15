"""Focused tests for ensure_redis_healthy / get_redis_healthy.

These pin the contract main.py's /health endpoint and StartupService rely on:
reuse a healthy client, replace a stale one, never rebuild concurrently, and
degrade to False/None instead of raising when Redis stays unreachable.
"""

import sys
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

import redis.exceptions  # noqa: E402

import database  # noqa: E402


class FakeRedis:
    def __init__(self, fail=False):
        self.fail = fail
        self.closed = False

    async def ping(self):
        if self.fail:
            raise redis.exceptions.ConnectionError("redis down")
        return True

    async def close(self):
        self.closed = True


class EnsureRedisHealthyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig_client = database.redis_client
        self._orig_factory = database._new_redis_client
        self._orig_guard = database._redis_reconnecting

    def tearDown(self):
        database.redis_client = self._orig_client
        database._new_redis_client = self._orig_factory
        database._redis_reconnecting = self._orig_guard

    async def test_uninitialized_client_returns_false(self):
        database.redis_client = None
        self.assertFalse(await database.ensure_redis_healthy())

    async def test_healthy_client_is_reused(self):
        client = FakeRedis()
        database.redis_client = client

        def must_not_rebuild():
            raise AssertionError("healthy client must not be rebuilt")

        database._new_redis_client = must_not_rebuild
        self.assertTrue(await database.ensure_redis_healthy())
        self.assertIs(database.redis_client, client)
        self.assertFalse(client.closed)

    async def test_unhealthy_client_is_replaced(self):
        stale = FakeRedis(fail=True)
        fresh = FakeRedis()
        database.redis_client = stale
        database._new_redis_client = lambda: fresh

        self.assertTrue(await database.ensure_redis_healthy())
        self.assertIs(database.redis_client, fresh)
        self.assertTrue(stale.closed)

    async def test_failed_reconnect_keeps_client_and_clears_guard(self):
        stale = FakeRedis(fail=True)
        database.redis_client = stale
        database._new_redis_client = lambda: FakeRedis(fail=True)

        self.assertFalse(await database.ensure_redis_healthy())
        self.assertIs(database.redis_client, stale)
        self.assertFalse(stale.closed)
        self.assertFalse(database._redis_reconnecting)

    async def test_get_redis_healthy_returns_client_or_none(self):
        client = FakeRedis()
        database.redis_client = client
        self.assertIs(await database.get_redis_healthy(), client)

        database.redis_client = FakeRedis(fail=True)
        database._new_redis_client = lambda: FakeRedis(fail=True)
        self.assertIsNone(await database.get_redis_healthy())


if __name__ == "__main__":
    unittest.main()
