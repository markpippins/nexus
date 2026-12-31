import datetime as dt
import json
import logging
import uuid
from typing import Any, Optional

import redis.asyncio as redis

from .config import get_settings

logger = logging.getLogger(__name__)

_client: Optional[redis.Redis] = None


def get_client() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.from_url(get_settings().redis_url, decode_responses=True)
    return _client


def _segset_key(segment_set_id: uuid.UUID | str) -> str:
    return f"nexus:segset:{segment_set_id}"


def _domain_index_key(domain_type: str, domain_id: uuid.UUID | str) -> str:
    return f"nexus:{domain_type}:{domain_id}:segsets"


class _JSONEncoder(json.JSONEncoder):
    def default(self, o: Any) -> Any:
        if isinstance(o, uuid.UUID):
            return str(o)
        if isinstance(o, (dt.datetime, dt.date)):
            return o.isoformat()
        return super().default(o)


# Redis is a best-effort cache in front of Postgres (plan 8261684): every
# operation degrades to a miss / no-op on Redis errors instead of failing the
# request, matching typescript/substance-srv/src/cache.ts.


async def get_segset(segment_set_id: uuid.UUID) -> Optional[dict]:
    key = _segset_key(segment_set_id)
    try:
        raw = await get_client().get(key)
    except Exception as exc:  # noqa: BLE001 — cache is best-effort
        logger.warning("redis get failed for %s: %s", key, exc)
        return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        logger.warning("discarding unparseable cache entry %s: %s", key, exc)
        return None


async def set_segset(segment_set_id: uuid.UUID, payload: dict) -> None:
    key = _segset_key(segment_set_id)
    ttl = get_settings().redis_ttl_seconds
    try:
        await get_client().set(key, json.dumps(payload, cls=_JSONEncoder), ex=ttl)
    except Exception as exc:  # noqa: BLE001 — cache is best-effort
        logger.warning("redis set failed for %s: %s", key, exc)


async def _best_effort_delete(key: str) -> None:
    try:
        await get_client().delete(key)
    except Exception as exc:  # noqa: BLE001 — cache is best-effort
        logger.warning("redis delete failed for %s: %s", key, exc)


async def invalidate_segset(segment_set_id: uuid.UUID) -> None:
    await _best_effort_delete(_segset_key(segment_set_id))


async def invalidate_domain_index(domain_type: str, domain_id: uuid.UUID) -> None:
    await _best_effort_delete(_domain_index_key(domain_type, domain_id))
