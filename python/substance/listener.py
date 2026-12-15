"""Cascade.events consumer for segment expiration cache invalidation.

W1 (plan 8261677): this listener no longer uses PostgreSQL LISTEN/NOTIFY.
When a segments_history row is superseded (expiration_dt changed from the
sentinel 9999-12-31 to now()), a DB trigger enqueues a ``segment.expired``
event onto the canonical ``cascade.events`` bus. This module polls that bus
from a persisted sequence offset and invalidates every affected cached
segment set so the next GET lazily rebuilds with current-valid rows.

Design:
- A dedicated asyncpg connection (NOT from the pool) polls cascade.events.
- The offset is persisted to disk (sequence + processed event_ids) so a
  restart catches up rather than silently dropping expirations.
- On connection loss the listener reconnects with a backoff. The Redis TTL
  on segment-set keys remains a safety net that bounds staleness.
"""

import asyncio
import json
import os
import uuid

import asyncpg

from .cache import invalidate_segset
from .config import get_settings

OFFSET_FILE = os.getenv(
    "CASCADE_OFFSET_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "listener.offset.json"),
)
POLL_INTERVAL = float(os.getenv("CASCADE_POLL_INTERVAL_SECONDS", "2.0"))
BATCH_SIZE = int(os.getenv("CASCADE_POLL_BATCH_SIZE", "200"))
SEEN_CAP = 5000


def _read_offset() -> tuple[int, set[str]]:
    try:
        with open(OFFSET_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            return int(data.get("last_sequence", 0)), set(
                data.get("processed_ids", [])
            )
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        return 0, set()


def _write_offset(last_sequence: int, processed: set[str]) -> None:
    tmp = f"{OFFSET_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "last_sequence": int(last_sequence),
                "processed_ids": sorted(processed)[-SEEN_CAP:],
            },
            fh,
        )
    os.replace(tmp, OFFSET_FILE)


async def _invalidate(payload: dict) -> None:
    set_ids = payload.get("segment_set_ids") or []
    seg_id = payload.get("segment_id", "?")
    invalidated = 0
    for ssid in set_ids:
        try:
            await invalidate_segset(uuid.UUID(ssid))
            invalidated += 1
        except Exception as exc:
            print(f"[listener] failed to invalidate {ssid}: {exc}")

    if invalidated:
        print(
            f"[listener] segment {seg_id} expired → "
            f"invalidated {invalidated}/{len(set_ids)} segset(s)"
        )


async def listen_segment_expirations() -> None:
    """Long-lived task: poll cascade.events, invalidate affected caches.

    Runs until cancelled. Reconnects automatically on connection loss.
    """
    settings = get_settings()
    reconnect_delay = 1.0
    last_sequence, processed = _read_offset()

    while True:
        conn: asyncpg.Connection | None = None
        try:
            conn = await asyncpg.connect(
                dsn=settings.postgres_dsn,
                # Dedicated connection — not from the main pool.
            )
            print(
                "[listener] connected — polling cascade.events for "
                f"segment.expired from sequence {last_sequence}"
            )

            while True:
                rows = await conn.fetch(
                    """
                    SELECT event_id, payload, sequence_number
                      FROM cascade.events
                     WHERE sequence_number > $1
                       AND event_type = 'segment.expired'
                     ORDER BY sequence_number
                     LIMIT $2
                    """,
                    last_sequence,
                    BATCH_SIZE,
                )
                for row in rows:
                    event_id = str(row["event_id"])
                    if event_id in processed:
                        last_sequence = int(row["sequence_number"])
                        continue
                    try:
                        payload = row["payload"]
                        if not isinstance(payload, dict):
                            payload = json.loads(payload)
                        await _invalidate(payload)
                    except json.JSONDecodeError:
                        print(f"[listener] malformed payload: {str(row['payload'])[:120]}")
                    except Exception as exc:
                        print(f"[listener] failed to process {event_id}: {exc}")
                    processed.add(event_id)
                    last_sequence = int(row["sequence_number"])

                if rows:
                    _write_offset(last_sequence, processed)
                await asyncio.sleep(POLL_INTERVAL)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            print(f"[listener] connection error: {exc} — reconnecting in {reconnect_delay:.0f}s")
            await asyncio.sleep(reconnect_delay)
            reconnect_delay = min(reconnect_delay * 1.5, 30.0)
        finally:
            reconnect_delay = 1.0
            if conn is not None:
                try:
                    await conn.close()
                except Exception:
                    pass
