#!/usr/bin/env python3
"""Regression tests — the V227 cascade.events polling transport.

V227 replaced the PG LISTEN transport on ``duality_session_events`` with a
durable ``cascade.events`` poll in the interactive turn subscriber. These tests
pin the replacement path:

  - ``read_offset`` / ``write_offset`` persist the cascade.events cursor and
    processed event ids, and tolerate a missing or invalid offset file;
  - ``_pg_connection_dead`` classifies connection faults (reconnect) apart
    from statement errors (do not reconnect);
  - a live session event enqueues a ``duality.session.*`` wakeup that the
    poller dispatches and records in the offset file;
  - a backend killed mid-stream is replaced by a fresh connection and an
    event inserted during the outage is still dispatched from the cursor;
  - a failed reconnect attempt is retried with backoff instead of stopping
    the poller on a closed connection.

The live tests need PostgreSQL with ``duality.session_events`` (V113/V227);
they skip when psycopg2 or the database is unavailable.

Run: python3 -m pytest python/cascade/test_interactive_turn_subscriber_cascade_poll.py -v
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import tempfile
import time
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cascade import interactive_turn_subscriber as its  # noqa: E402

try:
    import psycopg2
    import psycopg2.extensions
except ImportError:  # pragma: no cover — exercised on hosts without psycopg2
    psycopg2 = None


def _pg_available() -> bool:
    if psycopg2 is None:
        return False
    try:
        conn = psycopg2.connect(its.DATABASE_URL, connect_timeout=3)
    except Exception:
        return False
    conn.close()
    return True


_PG_AVAILABLE = _pg_available()


# ═══════════════════════════════════════════════════════════════════════
#  Offset persistence + fault classification (no database needed)
# ═══════════════════════════════════════════════════════════════════════

class OffsetFileTest(unittest.TestCase):
    def test_missing_or_invalid_offset_is_empty(self):
        saved = its.OFFSET_FILE
        with tempfile.TemporaryDirectory() as tmp:
            try:
                its.OFFSET_FILE = os.path.join(tmp, "missing.json")
                self.assertEqual(its.read_offset(), (0, []))
                with open(its.OFFSET_FILE, "w", encoding="utf-8") as fh:
                    fh.write("not-json")
                self.assertEqual(its.read_offset(), (0, []))
            finally:
                its.OFFSET_FILE = saved

    def test_write_offset_round_trip_and_cap(self):
        saved_file, saved_cap = its.OFFSET_FILE, its.SEEN_CAP
        with tempfile.TemporaryDirectory() as tmp:
            try:
                its.OFFSET_FILE = os.path.join(tmp, "offset.json")
                its.SEEN_CAP = 3
                its.write_offset(42, ["a", "b", "c", "d"])
                self.assertEqual(its.read_offset(), (42, ["b", "c", "d"]))
            finally:
                its.OFFSET_FILE, its.SEEN_CAP = saved_file, saved_cap


class ConnectionFaultClassificationTest(unittest.TestCase):
    def test_connection_faults_are_reconnectable(self):
        self.assertTrue(its._pg_connection_dead(OSError(9, "Bad file descriptor")))
        self.assertTrue(its._pg_connection_dead(
            ValueError("file descriptor cannot be a negative integer")))
        if psycopg2 is not None:
            self.assertTrue(its._pg_connection_dead(
                psycopg2.InterfaceError("connection already closed")))
            self.assertTrue(its._pg_connection_dead(
                psycopg2.OperationalError(
                    "server closed the connection unexpectedly")))

    def test_statement_errors_do_not_trigger_reconnect(self):
        fake_operational = type(
            "OperationalError", (Exception,), {"__module__": "psycopg2"},
        )
        err = fake_operational('column "nope" does not exist')
        err.pgcode = "42703"  # UndefinedColumn
        self.assertFalse(its._pg_connection_dead(err))
        self.assertFalse(its._pg_connection_dead(RuntimeError("unrelated")))


# ═══════════════════════════════════════════════════════════════════════
#  Live cascade.events polling (live PostgreSQL)
# ═══════════════════════════════════════════════════════════════════════

@unittest.skipUnless(_PG_AVAILABLE, "needs psycopg2 + a live nexus database")
class CascadeEventPollerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved_app_name = its.PG_APPLICATION_NAME
        self._saved_offset_file = its.OFFSET_FILE
        self._saved_shutdown = its._shutdown
        self._saved_interval = its.POLL_INTERVAL
        self._saved_backoff = its._POLL_RECONNECT_BASE_S
        its.PG_APPLICATION_NAME = f"its-cascade-test-{uuid.uuid4().hex[:10]}"
        its._shutdown = asyncio.Event()
        self._tmp = tempfile.TemporaryDirectory()
        its.OFFSET_FILE = os.path.join(self._tmp.name, "offset.json")
        its.POLL_INTERVAL = 0.1
        its._POLL_RECONNECT_BASE_S = 0.1

        self.prefix = f"cascade-poll-test:{uuid.uuid4().hex}:"
        self.thread_id = str(uuid.uuid4())
        self.consumer = psycopg2.connect(
            its.DATABASE_URL, application_name="its-cascade-test-inserter",
        )
        self.consumer.set_isolation_level(
            psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT,
        )
        self.poller: its._CascadeEventPoller | None = None
        self.task: asyncio.Task | None = None

    async def asyncTearDown(self):
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
        if self.poller is not None:
            self.poller.close()
        with self.consumer.cursor() as cur:
            cur.execute(
                "DELETE FROM cascade.events WHERE payload->>'event_key' LIKE %s",
                (self.prefix + "%",),
            )
            cur.execute(
                "DELETE FROM duality.session_events WHERE event_key LIKE %s",
                (self.prefix + "%",),
            )
        self.consumer.close()
        its.PG_APPLICATION_NAME = self._saved_app_name
        its.OFFSET_FILE = self._saved_offset_file
        its._shutdown = self._saved_shutdown
        its.POLL_INTERVAL = self._saved_interval
        its._POLL_RECONNECT_BASE_S = self._saved_backoff
        self._tmp.cleanup()

    # ── helpers ──

    def _max_cascade_sequence(self) -> int:
        with self.consumer.cursor() as cur:
            cur.execute("SELECT COALESCE(MAX(sequence_number), 0) FROM cascade.events")
            return int(cur.fetchone()[0])

    def _insert_event(self, label: str) -> tuple[int, str]:
        """Append one session event; the V227 trigger enqueues cascade.events."""
        event_key = f"{self.prefix}{label}:{uuid.uuid4().hex[:8]}"
        with self.consumer.cursor() as cur:
            cur.execute(
                """INSERT INTO duality.session_events
                     (thread_id, event_type, event_key, payload)
                   VALUES (%s::uuid, 'comment.created', %s, %s::jsonb)
                   RETURNING seq""",
                (
                    self.thread_id,
                    event_key,
                    json.dumps({
                        "role": "inspector",
                        "comment_id": str(uuid.uuid4()),
                        "forum_slug": "duality-sessions",
                    }),
                ),
            )
            return int(cur.fetchone()[0]), event_key

    def _cascade_row(self, event_key: str):
        with self.consumer.cursor() as cur:
            cur.execute(
                """SELECT event_id, event_type, payload, sequence_number
                     FROM cascade.events
                    WHERE payload->>'event_key' = %s
                    ORDER BY sequence_number DESC LIMIT 1""",
                (event_key,),
            )
            return cur.fetchone()

    async def _await(self, predicate, timeout: float, what: str) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.02)
        raise AssertionError(f"timed out after {timeout}s waiting for {what}")

    # ── tests ──

    async def test_polls_cascade_events_and_persists_offset(self):
        dispatched: list[tuple[str, int]] = []

        async def dispatch(nc, conn, thread_id, seq):
            dispatched.append((str(thread_id), int(seq)))

        start_seq = self._max_cascade_sequence()
        self.poller = its._CascadeEventPoller(
            its._connect_pg_poll(), object(), dispatch, last_sequence=start_seq,
        )
        self.task = asyncio.create_task(self.poller.run())

        seq, event_key = self._insert_event("live")
        await self._await(
            lambda: (self.thread_id, seq) in dispatched, 15,
            f"dispatch of session event seq {seq}",
        )

        row = self._cascade_row(event_key)
        self.assertIsNotNone(row, "V227 trigger did not enqueue cascade.events")
        event_id, event_type, payload, wake_seq = row
        if isinstance(payload, str):
            payload = json.loads(payload)
        self.assertEqual(event_type, "duality.session.comment.created")
        self.assertEqual(payload.get("thread_id"), self.thread_id)
        self.assertEqual(int(payload.get("seq")), seq)
        self.assertEqual(payload.get("event_key"), event_key)

        await self._await(
            lambda: os.path.exists(its.OFFSET_FILE)
            and its.read_offset()[0] >= int(wake_seq), 10,
            "offset cursor to reach the wakeup sequence",
        )
        last_sequence, processed_ids = its.read_offset()
        self.assertGreaterEqual(last_sequence, int(wake_seq))
        self.assertIn(str(event_id), processed_ids)
        self.assertGreaterEqual(self.poller.processed_count, 1)

    async def test_recovers_from_backend_killed_mid_stream(self):
        dispatched: list[tuple[str, int]] = []

        async def dispatch(nc, conn, thread_id, seq):
            dispatched.append((str(thread_id), int(seq)))

        start_seq = self._max_cascade_sequence()
        self.poller = its._CascadeEventPoller(
            its._connect_pg_poll(), object(), dispatch, last_sequence=start_seq,
        )
        self.task = asyncio.create_task(self.poller.run())

        # 1. Baseline: the live poll path dispatches a new session event.
        live_seq, _ = self._insert_event("before-kill")
        await self._await(
            lambda: (self.thread_id, live_seq) in dispatched, 15,
            f"live dispatch of seq {live_seq}",
        )

        # 2. Kill the poller's backend mid-stream.
        with self.poller.conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            dead_pid = int(cur.fetchone()[0])
        with self.consumer.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(%s)", (dead_pid,))
            self.assertTrue(
                cur.fetchone()[0], "pg_terminate_backend refused to kill",
            )

        # 3. Insert while the poll connection is dead. The wakeup stays in
        #    cascade.events; recovery can only come from the durable cursor.
        missed_seq, _ = self._insert_event("during-outage")
        await self._await(
            lambda: (self.thread_id, missed_seq) in dispatched, 30,
            f"catch-up dispatch of seq {missed_seq}",
        )
        self.assertEqual(
            self.poller.reconnect_count, 1,
            "expected exactly one reconnect after the kill",
        )

        # 4. The replacement connection is live, not just open.
        with self.poller.conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            new_pid = int(cur.fetchone()[0])
        self.assertNotEqual(new_pid, dead_pid, "poller is still on the killed backend")
        self.assertFalse(self.poller.conn.closed)

        after_seq, _ = self._insert_event("after-recovery")
        await self._await(
            lambda: (self.thread_id, after_seq) in dispatched, 15,
            f"live dispatch after reconnect (seq {after_seq})",
        )

    async def test_retries_reconnect_after_first_attempt_fails(self):
        dispatched: list[tuple[str, int]] = []

        async def dispatch(nc, conn, thread_id, seq):
            dispatched.append((str(thread_id), int(seq)))

        connect_attempts: list[float] = []

        def flaky_connect():
            connect_attempts.append(time.monotonic())
            if len(connect_attempts) == 1:
                raise OSError("simulated reconnect failure")
            return its._connect_pg_poll()

        start_seq = self._max_cascade_sequence()
        self.poller = its._CascadeEventPoller(
            its._connect_pg_poll(), object(), dispatch,
            last_sequence=start_seq, connect=flaky_connect,
        )
        self.task = asyncio.create_task(self.poller.run())

        # Kill the poller's backend so the next poll enters the reconnect path.
        with self.poller.conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            dead_pid = int(cur.fetchone()[0])
        with self.consumer.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(%s)", (dead_pid,))
            self.assertTrue(cur.fetchone()[0])

        missed_seq, _ = self._insert_event("reconnect-retry")
        await self._await(
            lambda: (self.thread_id, missed_seq) in dispatched, 30,
            f"dispatch after failed first reconnect (seq {missed_seq})",
        )

        self.assertGreaterEqual(
            len(connect_attempts), 2,
            "poller did not retry after the failed reconnect",
        )
        self.assertGreaterEqual(
            connect_attempts[1] - connect_attempts[0],
            its._POLL_RECONNECT_BASE_S * 0.5,
            "poller did not back off before retrying reconnect",
        )
        self.assertEqual(self.poller.reconnect_count, 1)
        self.assertIsNotNone(self.poller.conn)
        self.assertFalse(self.poller.conn.closed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
