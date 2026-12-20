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

The reconnect retry is also covered hermetically (no database) so the Sonar
coverage report sees the poll loop. The live tests need PostgreSQL with
``duality.session_events`` (V113/V227); they skip when psycopg2 or the
database is unavailable.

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

# Live poller tests run against the shared CI PostgreSQL. A concurrent schema
# or index job on the runner can slow simple queries for tens of seconds; use a
# generous deadline so database load is not reported as a poller timeout.
_LIVE_DB_WAIT_S = float(
    os.getenv("CASCADE_POLL_TEST_WAIT_SECONDS", "120"),
)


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
#  Poller loop (hermetic — no database)
# ═══════════════════════════════════════════════════════════════════════

class _FakeConn:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self.closed = False
        self.rows = rows or []

    def close(self) -> None:
        self.closed = True

    def cursor(self, cursor_factory=None):
        conn = self

        class _Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params):
                conn.last_query = (sql, params)

            def fetchall(self):
                return list(conn.rows)

        return _Cursor()


class HermeticPollerLoopTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._saved = (
            its.OFFSET_FILE,
            its.DEAD_LETTER_FILE,
            its._shutdown,
            its.POLL_INTERVAL,
            its._POLL_RECONNECT_BASE_S,
            its._POLL_RECONNECT_MAX_S,
            its._POLL_ROW_RETRY_DELAY_S,
        )
        self._tmp = tempfile.TemporaryDirectory()
        its.OFFSET_FILE = os.path.join(self._tmp.name, "offset.json")
        its.DEAD_LETTER_FILE = os.path.join(self._tmp.name, "deadletter.json")
        its._shutdown = asyncio.Event()
        its.POLL_INTERVAL = 0.01
        its._POLL_RECONNECT_BASE_S = 0.02
        its._POLL_RECONNECT_MAX_S = 0.05
        its._POLL_ROW_RETRY_DELAY_S = 0.0

    async def asyncTearDown(self):
        (
            its.OFFSET_FILE,
            its.DEAD_LETTER_FILE,
            its._shutdown,
            its.POLL_INTERVAL,
            its._POLL_RECONNECT_BASE_S,
            its._POLL_RECONNECT_MAX_S,
            its._POLL_ROW_RETRY_DELAY_S,
        ) = self._saved
        self._tmp.cleanup()

    async def _stop(self, task: asyncio.Task) -> None:
        its._shutdown.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def test_retries_reconnect_with_backoff_after_failure(self):
        attempts: list[float] = []
        initial, replacement = _FakeConn(), _FakeConn()

        def flaky_connect():
            attempts.append(time.monotonic())
            if len(attempts) == 1:
                raise OSError("simulated reconnect failure")
            return replacement

        async def dispatch(nc, conn, thread_id, seq):
            return None

        poller = its._CascadeEventPoller(
            initial, object(), dispatch, connect=flaky_connect,
        )
        fetch_calls = 0

        def fake_fetch():
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                raise ConnectionError("poller connection is closed")
            return []

        poller._fetch = fake_fetch  # type: ignore[method-assign]
        task = asyncio.create_task(poller.run())
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if poller.reconnect_count >= 1 and fetch_calls >= 2:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(poller.reconnect_count, 1)
            self.assertGreaterEqual(
                len(attempts), 2, "poller did not retry after reconnect failure",
            )
            self.assertGreaterEqual(
                attempts[1] - attempts[0],
                its._POLL_RECONNECT_BASE_S * 0.5,
                "poller did not back off before retrying reconnect",
            )
            self.assertIs(poller.conn, replacement)
            self.assertTrue(initial.closed)
        finally:
            await self._stop(task)

    async def test_dispatches_row_and_persists_offset(self):
        conn = _FakeConn(rows=[{
            "event_id": "evt-1",
            "payload": json.dumps({"thread_id": "thread-1", "seq": 7}),
            "sequence_number": 11,
        }])
        dispatched: list[tuple[str, int]] = []

        async def dispatch(nc, c, thread_id, seq):
            dispatched.append((str(thread_id), int(seq)))

        poller = its._CascadeEventPoller(conn, object(), dispatch, last_sequence=3)
        initialized_rows = list(conn.rows)
        fetch_calls = 0

        def fetch_then_idle():
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                return initialized_rows
            return []

        poller._fetch = fetch_then_idle  # type: ignore[method-assign]
        task = asyncio.create_task(poller.run())
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if dispatched and os.path.exists(its.OFFSET_FILE):
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(dispatched, [("thread-1", 7)])
            self.assertEqual(poller.processed_count, 1)
            self.assertEqual(its.read_offset(), (11, ["evt-1"]))
            self.assertIn("evt-1", poller.processed_set)
        finally:
            await self._stop(task)

    async def test_fetch_with_closed_connection_is_connection_fault(self):
        poller = its._CascadeEventPoller(_FakeConn(), object(),
                                         lambda *a: asyncio.sleep(0))
        poller.close()
        with self.assertRaises(ConnectionError):
            poller._fetch()
        self.assertTrue(its._pg_connection_dead(ConnectionError("closed")))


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
        health = self.poller.health() if self.poller is not None else None
        raise AssertionError(
            f"timed out after {timeout}s waiting for {what}; poller={health}"
        )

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
            lambda: (self.thread_id, seq) in dispatched, _LIVE_DB_WAIT_S,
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
            and its.read_offset()[0] >= int(wake_seq), _LIVE_DB_WAIT_S,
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
            lambda: (self.thread_id, live_seq) in dispatched, _LIVE_DB_WAIT_S,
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
            lambda: (self.thread_id, missed_seq) in dispatched, _LIVE_DB_WAIT_S,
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
            lambda: (self.thread_id, after_seq) in dispatched, _LIVE_DB_WAIT_S,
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
            lambda: (self.thread_id, missed_seq) in dispatched, _LIVE_DB_WAIT_S,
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


class OrderedCapTest(unittest.TestCase):
    """Test that processed event ids are ordered and capped to SEEN_CAP."""

    def test_ordered_cap_drops_oldest_keeps_newest_in_order(self):
        """With SEEN_CAP=3, writing ["a","b","c","d"] caps to newest 3 in order [b,c,d]."""
        saved_file, saved_cap = its.OFFSET_FILE, its.SEEN_CAP
        with tempfile.TemporaryDirectory() as tmp:
            try:
                its.OFFSET_FILE = os.path.join(tmp, "offset.json")
                its.SEEN_CAP = 3
                its.write_offset(0, ["a", "b", "c", "d"])
                _, ids = its.read_offset()
                self.assertEqual(ids, ["b", "c", "d"])
            finally:
                its.OFFSET_FILE, its.SEEN_CAP = saved_file, saved_cap

    def test_ordered_cap_with_SEEN_CAP_5_keeps_newest_5(self):
        """With SEEN_CAP=5, writing ["a","b","c","d","e","f"] caps to newest 5 [b,c,d,e,f]."""
        saved_file, saved_cap = its.OFFSET_FILE, its.SEEN_CAP
        with tempfile.TemporaryDirectory() as tmp:
            try:
                its.OFFSET_FILE = os.path.join(tmp, "offset.json")
                its.SEEN_CAP = 5
                its.write_offset(0, ["a", "b", "c", "d", "e", "f"])
                _, ids = its.read_offset()
                self.assertEqual(ids, ["b", "c", "d", "e", "f"])
            finally:
                its.OFFSET_FILE, its.SEEN_CAP = saved_file, saved_cap


class CrashSafeCursorTest(HermeticPollerLoopTest):
    """Test that cursor is persisted after each row."""

    async def test_cursor_persisted_after_row1_before_row2(self):
        conn = _FakeConn(rows=[
            {"event_id": "evt-1", "payload": json.dumps({"thread_id": "thread-1", "seq": 7}), "sequence_number": 11},
            {"event_id": "evt-2", "payload": json.dumps({"thread_id": "thread-2", "seq": 8}), "sequence_number": 12},
        ])
        dispatched: list[tuple[str, int]] = []
        observed_during_row2: list[tuple[int, list[str]]] = []

        async def dispatch(nc, c, thread_id, seq):
            dispatched.append((str(thread_id), int(seq)))
            if thread_id == "thread-2":
                observed_during_row2.append(its.read_offset())

        poller = its._CascadeEventPoller(conn, object(), dispatch, last_sequence=3)
        initialized_rows = list(conn.rows)
        fetch_calls = 0

        def fetch_then_idle():
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                return initialized_rows
            return []

        poller._fetch = fetch_then_idle  # type: ignore[method-assign]
        task = asyncio.create_task(poller.run())
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if len(dispatched) >= 2 and os.path.exists(its.OFFSET_FILE):
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(dispatched, [("thread-1", 7), ("thread-2", 8)])
            self.assertTrue(observed_during_row2, "row 2 dispatch did not run")
            self.assertEqual(
                observed_during_row2[0], (11, ["evt-1"]),
                "row 1 cursor must be on disk before row 2 is dispatched",
            )
            self.assertEqual(its.read_offset()[0], 12)
        finally:
            await self._stop(task)

    def test_in_memory_cap_drops_oldest_and_bounds_membership(self):
        saved_cap = its.SEEN_CAP
        try:
            its.SEEN_CAP = 3
            poller = its._CascadeEventPoller(
                _FakeConn(), object(), lambda *a: None,
                processed_ids=["a", "b"],
            )
            poller._remember_processed("c")
            poller._remember_processed("d")
            self.assertEqual(poller._processed_ids(), ["b", "c", "d"])
            self.assertNotIn("a", poller.processed_set)
            self.assertIn("d", poller.processed_set)
        finally:
            its.SEEN_CAP = saved_cap



class RetryAndDeadLetterTest(HermeticPollerLoopTest):
    async def test_dispatch_fails_once_then_succeeds(self):
        conn = _FakeConn(rows=[{
            "event_id": "evt-1",
            "payload": json.dumps({"thread_id": "thread-1", "seq": 7}),
            "sequence_number": 11,
        }])
        attempts = 0

        async def dispatch(nc, c, thread_id, seq):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("transient dispatch failure")

        poller = its._CascadeEventPoller(conn, object(), dispatch, last_sequence=3)
        initialized_rows = list(conn.rows)
        fetch_calls = 0

        def fetch_then_idle():
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                return initialized_rows
            return []

        poller._fetch = fetch_then_idle  # type: ignore[method-assign]
        task = asyncio.create_task(poller.run())
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if poller.processed_count == 1 and os.path.exists(its.OFFSET_FILE):
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(attempts, 2)
            self.assertEqual(poller.processed_count, 1)
            self.assertEqual(poller.dispatch_failures, 0)
            self.assertEqual(its.read_dead_letters(), [])
            self.assertEqual(its.read_offset(), (11, ["evt-1"]))
        finally:
            await self._stop(task)

    async def test_dispatch_fails_all_attempts_records_dead_letter(self):
        conn = _FakeConn(rows=[{
            "event_id": "evt-2",
            "payload": json.dumps({"thread_id": "thread-2", "seq": 8}),
            "sequence_number": 12,
        }])
        attempts = 0

        async def dispatch(nc, c, thread_id, seq):
            nonlocal attempts
            attempts += 1
            raise RuntimeError("permanent dispatch failure")

        poller = its._CascadeEventPoller(conn, object(), dispatch, last_sequence=3)
        initialized_rows = list(conn.rows)
        fetch_calls = 0

        def fetch_then_idle():
            nonlocal fetch_calls
            fetch_calls += 1
            if fetch_calls == 1:
                return initialized_rows
            return []

        poller._fetch = fetch_then_idle  # type: ignore[method-assign]
        task = asyncio.create_task(poller.run())
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if poller.dispatch_failures == 1 and os.path.exists(its.OFFSET_FILE):
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(attempts, its._POLL_ROW_MAX_ATTEMPTS)
            self.assertEqual(poller.dispatch_failures, 1)
            letters = its.read_dead_letters()
            self.assertEqual(len(letters), 1)
            self.assertEqual(letters[0]["event_id"], "evt-2")
            self.assertEqual(letters[0]["sequence_number"], 12)
            self.assertIn("permanent dispatch failure", letters[0]["error"])
            # Cursor still advances and the event is marked processed.
            self.assertEqual(its.read_offset()[0], 12)
            self.assertIn("evt-2", poller.processed_set)
        finally:
            await self._stop(task)

    def test_dead_letter_cap_keeps_newest_entries(self):
        saved = (its.DEAD_LETTER_FILE, its.DEAD_LETTER_CAP)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                its.DEAD_LETTER_FILE = os.path.join(tmp, "deadletter.json")
                its.DEAD_LETTER_CAP = 2
                for n in range(1, 4):
                    its._record_dead_letter(f"evt-{n}", n, "boom")
                letters = its.read_dead_letters()
                self.assertEqual([x["event_id"] for x in letters], ["evt-2", "evt-3"])
            finally:
                its.DEAD_LETTER_FILE, its.DEAD_LETTER_CAP = saved

    async def test_poll_errors_and_health_counters(self):
        conn = _FakeConn()
        calls = 0

        def flaky_fetch():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("statement failed")
            return []

        poller = its._CascadeEventPoller(conn, object(), lambda *a: None)
        poller._fetch = flaky_fetch  # type: ignore[method-assign]
        task = asyncio.create_task(poller.run())
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if poller.poll_errors >= 1 and calls >= 2:
                    break
                await asyncio.sleep(0.01)
            h = poller.health()
            self.assertEqual(
                set(h), {
                    "processed_count", "reconnect_count", "poll_errors",
                    "dispatch_failures", "last_sequence",
                },
            )
            self.assertGreaterEqual(h["poll_errors"], 1)
            self.assertEqual(h["processed_count"], 0)
        finally:
            await self._stop(task)


class SingletonAndConnectTest(unittest.TestCase):
    class _Cursor:
        def __init__(self, value):
            self.value = value

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql):
            self.sql = sql

        def fetchone(self):
            return (self.value,)

    class _Conn:
        def __init__(self, value):
            self.value = value

        def cursor(self):
            return SingletonAndConnectTest._Cursor(self.value)

    def test_singleton_lock_acquired_and_refused(self):
        self.assertTrue(its._acquire_poller_singleton_lock(self._Conn(True)))
        self.assertFalse(its._acquire_poller_singleton_lock(self._Conn(False)))

    @unittest.skipUnless(psycopg2 is not None, "needs psycopg2 (Python package)")
    def test_connect_pg_poll_sets_timeouts_and_keepalives(self):
        captured: dict = {}
        orig = psycopg2.connect

        class _Fake:
            def set_isolation_level(self, level):
                self.level = level

        def fake_connect(dsn, **kwargs):
            captured["dsn"] = dsn
            captured.update(kwargs)
            return _Fake()

        psycopg2.connect = fake_connect
        try:
            its._connect_pg_poll()
        finally:
            psycopg2.connect = orig
        self.assertEqual(captured["connect_timeout"], 10)
        self.assertEqual(captured["keepalives"], 1)
        self.assertEqual(captured["keepalives_idle"], 30)
        self.assertEqual(captured["keepalives_interval"], 10)
        self.assertEqual(captured["keepalives_count"], 5)


class CoverageEdgeTest(unittest.TestCase):
    def setUp(self):
        self._saved = (its.OFFSET_FILE, its.DEAD_LETTER_FILE, its.SEEN_CAP, its.DEAD_LETTER_CAP)
        self._tmp = tempfile.TemporaryDirectory()
        its.OFFSET_FILE = os.path.join(self._tmp.name, "offset.json")
        its.DEAD_LETTER_FILE = os.path.join(self._tmp.name, "deadletter.json")
        its.SEEN_CAP = 10
        its.DEAD_LETTER_CAP = 5

    def tearDown(self):
        its.OFFSET_FILE, its.DEAD_LETTER_FILE, its.SEEN_CAP, its.DEAD_LETTER_CAP = self._saved
        self._tmp.cleanup()

    def test_offset_handles_non_list_ids_and_duplicates(self):
        with open(its.OFFSET_FILE, "w", encoding="utf-8") as fh:
            json.dump({"last_sequence": 4, "processed_ids": {"a": 1}}, fh)
        self.assertEqual(its.read_offset(), (4, ["a"]))
        with open(its.OFFSET_FILE, "w", encoding="utf-8") as fh:
            json.dump({"last_sequence": 5, "processed_ids": ["a", "a", "b"]}, fh)
        self.assertEqual(its.read_offset(), (5, ["a", "b"]))
        its.write_offset(6, ["x", "x", "y"])
        self.assertEqual(its.read_offset(), (6, ["x", "y"]))

    def test_dead_letter_write_failure_is_swallowed(self):
        its.DEAD_LETTER_FILE = os.path.join(self._tmp.name, "missing-dir", "dl.json")
        its._record_dead_letter("evt-x", 9, "boom")
        self.assertEqual(its.read_dead_letters(), [])

    def test_processed_set_setter_and_duplicate_remember(self):
        conn = _FakeConn()
        poller = its._CascadeEventPoller(conn, object(), lambda *a: None, processed_ids=["a", "a", "b"])
        self.assertEqual(poller._processed_ids(), ["a", "b"])
        self.assertFalse(poller._remember_processed("a"))
        self.assertTrue(poller._remember_processed("c"))
        poller.processed_set = ["d", "e", "d"]
        self.assertEqual(poller._processed_ids(), ["d", "e"])
        poller.processed_set = []
        self.assertEqual(poller._processed_ids(), [])

    def test_maybe_log_health_emits_after_interval(self):
        poller = its._CascadeEventPoller(_FakeConn(), object(), lambda *a: None)
        saved_interval = its._HEALTH_LOG_INTERVAL_S
        try:
            its._HEALTH_LOG_INTERVAL_S = 0.0
            poller._last_health_log = time.monotonic() - 1.0
            poller._maybe_log_health()
            self.assertGreaterEqual(poller._last_health_log, time.monotonic() - 1.0)
        finally:
            its._HEALTH_LOG_INTERVAL_S = saved_interval

    def test_connect_import_error_raises(self):
        import builtins
        orig_import = builtins.__import__
        saved_psycopg2 = sys.modules.get("psycopg2")
        sys.modules["psycopg2"] = None  # type: ignore[assignment]
        try:
            def fake_import(name, *args, **kwargs):
                if name == "psycopg2":
                    raise ImportError("psycopg2 missing for test")
                return orig_import(name, *args, **kwargs)
            builtins.__import__ = fake_import
            with self.assertRaises(ImportError):
                its._connect_pg_poll()
        finally:
            builtins.__import__ = orig_import
            if saved_psycopg2 is None:
                sys.modules.pop("psycopg2", None)
            else:
                sys.modules["psycopg2"] = saved_psycopg2


class AsyncHarnessAndSessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_handle_session_event_fetches_in_thread(self):
        calls = []

        def fake_fetch(pg_conn, thread_id, seq):
            calls.append((thread_id, seq))
            return None

        saved = its._fetch_session_event
        its._fetch_session_event = fake_fetch
        try:
            await its._handle_session_event(object(), object(), "thread-1", 7)
        finally:
            its._fetch_session_event = saved
        self.assertEqual(calls, [("thread-1", 7)])

    async def test_process_row_cancellation_propagates(self):
        conn = _FakeConn()
        async def dispatch(nc, c, thread_id, seq):
            raise asyncio.CancelledError()
        poller = its._CascadeEventPoller(conn, object(), dispatch)
        row = {
            "event_id": "evt-cancel",
            "payload": json.dumps({"thread_id": "t", "seq": 1}),
            "sequence_number": 1,
        }
        with self.assertRaises(asyncio.CancelledError):
            await poller._process_row(row)

    async def test_invoke_agent_harness_polls_with_async_sleep(self):
        import io
        import urllib.request
        from unittest import mock as umock

        responses = [
            {"status": 202, "body": {"job_id": "job-1"}},
            "raise",
            {"status": 200, "body": {"job": {"state": "running", "stdout": ""}}},
            {"status": 200, "body": {"job": {"job_id": "job-1", "state": "completed", "exit_code": 0, "stdout": ""}}},
        ]
        seen = []

        class _Resp:
            def __init__(self, status, body):
                self.status = status
                self._body = json.dumps(body).encode()

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(req, timeout=None):
            if isinstance(req, str):
                seen.append(req)
            else:
                seen.append(req.full_url)
            item = responses.pop(0)
            if item == "raise":
                raise OSError("poll hiccup")
            return _Resp(item["status"], item["body"])

        async def fake_sleep(_seconds):
            return None

        with umock.patch.object(urllib.request, "urlopen", fake_urlopen), \
                umock.patch.object(its.asyncio, "sleep", fake_sleep):
            result = await its._invoke_agent_harness("engineer", "hello", timeout_ms=1000)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["job_id"], "job-1")
        self.assertTrue(any(url.endswith("/jobs/job-1") for url in seen))

    async def test_main_refuses_when_singleton_lock_unheld(self):
        import types
        saved_connect = its._connect_pg_poll
        saved_lock = its._acquire_poller_singleton_lock
        saved_nats = sys.modules.get("nats")
        saved_pg = sys.modules.get("psycopg2")
        saved_ext = sys.modules.get("psycopg2.extensions")
        saved_extras = sys.modules.get("psycopg2.extras")

        class _FakeConn:
            closed = False
            def close(self):
                self.closed = True

        conn = _FakeConn()
        its._connect_pg_poll = lambda: conn
        its._acquire_poller_singleton_lock = lambda c: False
        sys.modules.setdefault("nats", types.SimpleNamespace())
        sys.modules["psycopg2"] = types.SimpleNamespace()
        sys.modules["psycopg2.extensions"] = types.SimpleNamespace()
        sys.modules["psycopg2.extras"] = types.SimpleNamespace()
        try:
            await its.run_interactive_turn_subscriber()
        finally:
            its._connect_pg_poll = saved_connect
            its._acquire_poller_singleton_lock = saved_lock
            for name, val in (("nats", saved_nats), ("psycopg2", saved_pg),
                              ("psycopg2.extensions", saved_ext),
                              ("psycopg2.extras", saved_extras)):
                if val is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = val
        self.assertTrue(conn.closed)

if __name__ == "__main__":
    unittest.main(verbosity=2)
