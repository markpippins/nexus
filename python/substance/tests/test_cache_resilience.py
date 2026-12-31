"""Redis-outage resilience for substance.cache (plan 8261684, Slice A).

Redis is a best-effort cache in front of Postgres: every cache operation must
degrade to a miss / no-op on Redis errors instead of failing the request.
"""

import asyncio
import json
import uuid
from unittest import mock

import pytest

from substance import cache


class _FailingClient:
    async def get(self, key):
        raise ConnectionError("redis down")

    async def set(self, key, value, ex=None):
        raise ConnectionError("redis down")

    async def delete(self, key):
        raise ConnectionError("redis down")


class _MemoryClient:
    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def settings():
    with mock.patch.object(cache, "get_settings") as gs:
        gs.return_value.redis_ttl_seconds = 60
        yield gs


def test_get_returns_none_when_redis_is_down(settings):
    with mock.patch.object(cache, "get_client", return_value=_FailingClient()):
        assert _run(cache.get_segset(uuid.uuid4())) is None


def test_set_and_invalidate_are_noops_when_redis_is_down(settings):
    sid = uuid.uuid4()
    with mock.patch.object(cache, "get_client", return_value=_FailingClient()):
        _run(cache.set_segset(sid, {"id": sid}))
        _run(cache.invalidate_segset(sid))
        _run(cache.invalidate_domain_index("document", sid))


def test_round_trip_when_redis_is_up(settings):
    client = _MemoryClient()
    sid = uuid.uuid4()
    with mock.patch.object(cache, "get_client", return_value=client):
        _run(cache.set_segset(sid, {"id": sid, "n": 1}))
        assert _run(cache.get_segset(sid)) == {"id": str(sid), "n": 1}
        _run(cache.invalidate_segset(sid))
        assert _run(cache.get_segset(sid)) is None


def test_unparseable_entry_is_treated_as_miss(settings):
    client = _MemoryClient()
    sid = uuid.uuid4()
    client.data[f"nexus:segset:{sid}"] = "{not json"
    with mock.patch.object(cache, "get_client", return_value=client):
        assert _run(cache.get_segset(sid)) is None


def test_invalidate_domain_index_deletes_key(settings):
    client = _MemoryClient()
    did = uuid.uuid4()
    client.data[f"nexus:document:{did}:segsets"] = json.dumps([1])
    with mock.patch.object(cache, "get_client", return_value=client):
        _run(cache.invalidate_domain_index("document", did))
    assert client.data == {}
