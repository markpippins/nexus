#!/usr/bin/env python3
"""Regression tests — the PG LISTEN connection must survive a mid-stream kill.

The bug this pins down: ``poll_pg_notifications()`` caught the poll error,
slept one second and retried *the same dead connection* forever. psycopg2 does
not heal a connection whose backend has gone away, so on this host the daemon
logged ``connection already closed`` 72,356 times between 2026-11-29 and
2026-12-03 while every event inserted in that window was dropped.

Covers:

  - ``_pg_connection_dead`` classifies connection faults (reconnect) apart from
    statement errors (do not reconnect: that would be a reconnect storm)
  - a real backend killed mid-stream is replaced by a new connection
  - the event inserted WHILE nothing was listening is dispatched by the
    catch-up sweep — NOTIFY is fire-and-forget, so it is never re-delivered
  - the re-issued LISTEN actually works, by dispatching a later event live

The recovery test needs a live PostgreSQL carrying ``duality.session_events``
(V113); it skips when psycopg2 or the database is unavailable.

Run: python3 -m pytest python/cascade/test_interactive_turn_subscriber_reconnect.py -v
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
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
#  Fault classification (no database needed)
# ═══════════════════════════════════════════════════════════════════════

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
        # A statement error carries a pgcode and must be handled, not
        # reconnected on: reconnecting here would loop on every bad query.
        fake_operational = type(
            "OperationalError", (Exception,), {"__module__": "psycopg2"},
        )
        err = fake_operational("column \"nope\" does not exist")
        err.pgcode = "42703"  # UndefinedColumn
        self.assertFalse(its._pg_connection_dead(err))

        self.assertFalse(its._pg_connection_dead(RuntimeError("unrelated")))


# ═══════════════════════════════════════════════════════════════════════
#  Recovery from a killed backend (live PostgreSQL)
# ═══════════════════════════════════════════════════════════════════════

@unittest.skipUnless(_PG_AVAILABLE, "needs psycopg2 + a live nexus database")
class PgListenerReconnectTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved_app_name = its.PG_APPLICATION_NAME
        self._saved_shutdown = its._shutdown
        # Unique application_name: a test that terminates a backend must never
        # be able to target the live cascade-interactive-turn daemon.
        its.PG_APPLICATION_NAME = f"its-reconnect-test-{uuid.uuid4().hex[:10]}"
        its._shutdown = asyncio.Event()

        # Every row this test writes carries a unique key prefix so teardown
        # deletes exactly its own rows and nothing else from the log.
        self.prefix = f"reconnect-test:{uuid.uuid4().hex}:"
        self.thread_id = str(uuid.uuid4())
        self.consumer = psycopg2.connect(
            its.DATABASE_URL, application_name="its-reconnect-test-inserter",
        )
        self.consumer.set_isolation_level(
            psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT,
        )
        self.listener: its._PgListener | None = None
        self.task: asyncio.Task | None = None

    async def asyncTearDown(self):
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
        if self.listener is not None:
            self.listener.close()
        with self.consumer.cursor() as cur:
            cur.execute(
                "DELETE FROM duality.session_events WHERE event_key LIKE %s",
                (self.prefix + "%",),
            )
        self.consumer.close()
        its.PG_APPLICATION_NAME = self._saved_app_name
        its._shutdown = self._saved_shutdown

    # ── helpers ──

    def _insert_event(self, label: str) -> int:
        """Append one comment.created envelope and return its seq.

        Autocommit, so the V113 trigger NOTIFYs at once — exactly like the
        /messages endpoint.
        """
        with self.consumer.cursor() as cur:
            cur.execute(
                """INSERT INTO duality.session_events
                     (thread_id, event_type, event_key, payload)
                   VALUES (%s::uuid, 'comment.created', %s, %s::jsonb)
                   RETURNING seq""",
                (
                    self.thread_id,
                    f"{self.prefix}{label}",
                    json.dumps({
                        "role": "inspector",
                        "comment_id": str(uuid.uuid4()),
                        "forum_slug": "duality-sessions",
                    }),
                ),
            )
            return int(cur.fetchone()[0])

    async def _await(self, predicate, timeout: float, what: str) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.02)
        raise AssertionError(f"timed out after {timeout}s waiting for {what}")

    # ── the regression ──

    async def test_recovers_from_backend_killed_mid_stream(self):
        dispatched: list[int] = []

        async def dispatch(nc, conn, thread_id, seq):
            dispatched.append(int(seq))

        self.listener = its._PgListener(
            its._connect_pg_listen(), object(), dispatch,
        )
        self.listener.prime_watermark()
        self.task = asyncio.create_task(self.listener.run())

        # 1. Baseline: the live LISTEN path works.
        live_seq = self._insert_event("before-kill")
        await self._await(
            lambda: live_seq in dispatched, 15,
            f"live dispatch of seq {live_seq}",
        )

        # 2. Kill the LISTEN backend mid-stream, from another session.
        with self.listener.conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            dead_pid = int(cur.fetchone()[0])
        with self.consumer.cursor() as cur:
            cur.execute("SELECT pg_terminate_backend(%s)", (dead_pid,))
            self.assertTrue(
                cur.fetchone()[0], "pg_terminate_backend refused to kill",
            )

        # 3. Insert while nothing is listening. The backend is already gone,
        #    so this NOTIFY is delivered to no one: recovery can only come
        #    from the durable log.
        missed_seq = self._insert_event("during-outage")

        # 4. The catch-up sweep must deliver it.
        await self._await(
            lambda: missed_seq in dispatched, 30,
            f"catch-up dispatch of seq {missed_seq}",
        )
        self.assertEqual(
            self.listener.reconnect_count, 1,
            "expected exactly one reconnect after the kill",
        )
        self.assertGreaterEqual(
            self.listener.catchup_dispatched, 1,
            "event was not replayed from the log — the outage window was missed",
        )

        # 5. The re-issued LISTEN must be live, not just a fresh connection.
        after_seq = self._insert_event("after-recovery")
        await self._await(
            lambda: after_seq in dispatched, 15,
            f"live dispatch after reconnect (seq {after_seq})",
        )

        with self.listener.conn.cursor() as cur:
            cur.execute("SELECT pg_backend_pid()")
            new_pid = int(cur.fetchone()[0])
        self.assertNotEqual(
            new_pid, dead_pid, "listener is still on the killed backend",
        )
        self.assertFalse(self.listener.conn.closed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
