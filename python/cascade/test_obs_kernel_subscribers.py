#!/usr/bin/env python3
"""Hermetic tests for the cascade obs_subscriber and kernel_subscriber loops."""
from __future__ import annotations

import datetime
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cascade import kernel_subscriber as ks  # noqa: E402
from cascade import obs_subscriber as obs  # noqa: E402


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((sql, params))

    def fetchall(self):
        return list(self.conn.fetch_queue.pop(0)) if self.conn.fetch_queue else []


class _FakeConn:
    def __init__(self, fetch_queue):
        self.fetch_queue = list(fetch_queue)
        self.executed = []
        self.closed = False
        self.isolation = None

    def set_isolation_level(self, level):
        self.isolation = level

    def cursor(self, cursor_factory=None):
        return _FakeCursor(self)

    def close(self):
        self.closed = True


def _install_psycopg2(conn):
    pg = types.ModuleType("psycopg2")
    pg.connect = lambda *a, **k: conn
    pg_ext = types.ModuleType("psycopg2.extensions")
    pg_ext.ISOLATION_LEVEL_AUTOCOMMIT = 0
    pg_extras = types.ModuleType("psycopg2.extras")
    pg_extras.RealDictCursor = object
    pg.extensions = pg_ext
    pg.extras = pg_extras
    return {"psycopg2": pg, "psycopg2.extensions": pg_ext, "psycopg2.extras": pg_extras}


def _install_fake_nats(calls, failures, *, raise_on_publish=False):
    pub = types.ModuleType("nats_publisher")

    def enqueue_publish(subject, envelope):
        if raise_on_publish:
            raise RuntimeError("enqueue failed")
        calls.append((subject, envelope))

    pub.enqueue_publish = enqueue_publish
    pub.publish_failure_event = lambda *a, **k: failures.append((a, k))
    pub.start_nats_sidecar = lambda url: calls.append(("start", url))
    pub.stop_nats_sidecar = lambda: calls.append(("stop", None))

    class CanonicalEnvelope:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class Classification:
        INTERNAL = "INTERNAL"

    env_pkg = types.ModuleType("nats_envelope")
    env_mod = types.ModuleType("nats_envelope.envelope")
    env_mod.CanonicalEnvelope = CanonicalEnvelope
    env_mod.Classification = Classification
    env_pkg.envelope = env_mod
    return {
        "nats_publisher": pub,
        "nats_envelope": env_pkg,
        "nats_envelope.envelope": env_mod,
    }


class _SubscriberBase(unittest.TestCase):
    module = None

    def setUp(self):
        self._saved_modules = {k: sys.modules.get(k) for k in (
            "nats_publisher", "nats_envelope", "nats_envelope.envelope",
            "psycopg2", "psycopg2.extensions", "psycopg2.extras",
        )}
        self._tmp = tempfile.TemporaryDirectory()
        self._saved_offset = self.module.OFFSET_FILE
        self._saved_running = self.module._running
        self._saved_nats_url = self.module.NATS_URL
        self._saved_poll = self.module.POLL_INTERVAL
        self.module.OFFSET_FILE = os.path.join(self._tmp.name, "offset.json")
        self.module._running = True
        self.module.NATS_URL = None
        self.module.POLL_INTERVAL = 0.0

    def tearDown(self):
        self.module.OFFSET_FILE = self._saved_offset
        self.module._running = self._saved_running
        self.module.NATS_URL = self._saved_nats_url
        self.module.POLL_INTERVAL = self._saved_poll
        for k, v in self._saved_modules.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        self._tmp.cleanup()


class ObsSubscriberTest(_SubscriberBase):
    module = obs

    def test_offset_and_signal_handler(self):
        obs.write_offset(7, ["a", "b"])
        self.assertEqual(obs.read_offset(), (7, ["a", "b"]))
        with open(obs.OFFSET_FILE, "w", encoding="utf-8") as fh:
            fh.write("broken")
        self.assertEqual(obs.read_offset(), (0, []))
        obs._running = True
        obs._signal_handler(15, None)
        self.assertFalse(obs._running)

    def test_source_row_payload_and_envelope(self):
        self.assertEqual(obs._source_for("peb.governance.created"), "peb")
        self.assertEqual(obs._source_for("vision.lifecycle.created"), "vision")
        self.assertEqual(obs._source_for("question.answered"), "open_questions")
        self.assertEqual(obs._source_for("other"), "unknown")
        ts = datetime.datetime(2026, 12, 15, tzinfo=datetime.timezone.utc)
        row = {
            "event_id": "e1", "event_type": "question.answered",
            "event_timestamp": ts, "payload": None,
            "aggregate_type": "question", "aggregate_id": "a1",
        }
        payload = obs._row_payload(row)
        self.assertEqual(payload["event_id"], "e1")
        self.assertIn("2026-12-15", payload["timestamp"])
        row2 = dict(row, event_timestamp="raw-ts", payload={"x": 1})
        self.assertEqual(obs._row_payload(row2)["timestamp"], "raw-ts")
        env = obs._build_envelope(payload, "open_questions", "question")
        self.assertEqual(env["source"], "open_questions")
        self.assertEqual(env["payload"]["aggregate_id"], "a1")

    def test_publish_row_success_and_skip(self):
        calls, failures = [], []
        sys.modules.update(_install_fake_nats(calls, failures))
        obs._publish_row({"event_id": "e1", "event_type": "unknown"})
        self.assertEqual(calls, [])
        row = {
            "event_id": "e1", "event_type": "question.answered",
            "event_timestamp": "t", "payload": {"aggregate_id": "a1"},
            "aggregate_type": "question", "causation_id": "c1",
        }
        obs._publish_row(row)
        self.assertEqual(calls[0][0], "nexus.open_questions.v1.answered")
        self.assertEqual(calls[0][1].kwargs["subject"], "nexus.open_questions.v1.answered")

    def test_publish_row_import_error_and_exception(self):
        sys.modules["nats_publisher"] = None
        sys.modules["nats_envelope"] = None
        sys.modules["nats_envelope.envelope"] = None
        row = {
            "event_id": "e1", "event_type": "peb.governance.created",
            "event_timestamp": "t", "payload": {}, "aggregate_type": "x",
        }
        obs._publish_row(row)
        calls, failures = [], []
        sys.modules.update(_install_fake_nats(calls, failures, raise_on_publish=True))
        obs._publish_row(row)

    def test_run_loop_polls_dedups_and_stops(self):
        conn = _FakeConn([[
            {"event_id": "dup", "event_type": "question.answered", "event_timestamp": "t",
             "payload": {}, "aggregate_type": "q", "sequence_number": 1},
            {"event_id": "e2", "event_type": "question.answered", "event_timestamp": "t",
             "payload": {}, "aggregate_type": "q", "sequence_number": 2},
            {"event_id": "e3", "event_type": "question.answered", "event_timestamp": "t",
             "payload": {}, "aggregate_type": "q", "sequence_number": 3},
        ]])
        sys.modules.update(_install_psycopg2(conn))
        obs.write_offset(0, ["dup"])
        seen = []

        def fake_publish(row):
            seen.append(row["event_id"])
            if row["event_id"] == "e2":
                raise RuntimeError("publish boom")
            obs._running = False

        saved_publish = obs._publish_row
        obs._publish_row = fake_publish
        try:
            obs.run_obs_subscriber()
        finally:
            obs._publish_row = saved_publish
        self.assertEqual(seen, ["e2", "e3"])
        self.assertTrue(conn.closed)
        self.assertEqual(obs.read_offset()[0], 3)

    def test_run_loop_empty_batch_and_nats_sidecar(self):
        conn = _FakeConn([[]])
        sys.modules.update(_install_psycopg2(conn))
        calls, failures = [], []
        sys.modules.update(_install_fake_nats(calls, failures))
        obs.NATS_URL = "nats://example"
        obs._running = True

        def fake_sleep(_s):
            obs._running = False

        with mock.patch.object(obs.time, "sleep", fake_sleep):
            obs.run_obs_subscriber()
        self.assertTrue(conn.closed)
        self.assertIn(("start", "nats://example"), calls)
        self.assertIn(("stop", None), calls)


class KernelSubscriberTest(_SubscriberBase):
    module = ks

    def test_offset_signal_and_subject(self):
        ks.write_offset(9, ["x"])
        self.assertEqual(ks.read_offset(), (9, ["x"]))
        with open(ks.OFFSET_FILE, "w", encoding="utf-8") as fh:
            fh.write("[bad")
        self.assertEqual(ks.read_offset(), (0, []))
        ks._running = True
        ks._signal_handler(2, None)
        self.assertFalse(ks._running)
        self.assertEqual(
            ks._build_kernel_transition_subject("intent.created"),
            "nexus.kernel.v1.transition.intent.created",
        )

    def test_row_payload_and_envelope(self):
        ts = datetime.datetime(2026, 12, 15, tzinfo=datetime.timezone.utc)
        row = {
            "event_id": "k1", "payload": None, "aggregate_type": "wr",
            "aggregate_id": "w1", "actor_id": "actor-1",
            "event_timestamp": ts, "causation_id": "c1",
        }
        payload = ks._row_payload(row)
        self.assertEqual(payload["event_type"], "kernel.transition")
        self.assertEqual(payload["actor"], "actor-1")
        self.assertEqual(payload["causation_id"], "c1")
        env = ks._build_envelope(payload)
        self.assertEqual(env["source"], "kernel")
        row2 = dict(row, event_timestamp="raw", causation_id=None)
        self.assertEqual(ks._row_payload(row2)["timestamp"], "raw")

    def test_publish_row_normal_and_workrequest_guards(self):
        calls, failures = [], []
        sys.modules.update(_install_fake_nats(calls, failures))
        base = {
            "event_id": "k1", "event_timestamp": "t", "aggregate_type": "wr",
            "aggregate_id": "w1",
            "payload": {"event_type": "intent.created"},
        }
        ks._publish_row(base)
        self.assertEqual(calls[0][0], "nexus.kernel.v1.transition.intent.created")

        missing_corr = {
            "event_id": "k2", "event_timestamp": "t", "aggregate_type": "wr",
            "aggregate_id": "w1",
            "payload": {"event_type": "work_request.completed"},
        }
        ks._publish_row(missing_corr)
        self.assertEqual(len(failures), 1)
        missing_cause = {
            "event_id": "k3", "event_timestamp": "t", "aggregate_type": "wr",
            "aggregate_id": "w1",
            "payload": {"event_type": "work_request.completed", "correlation_id": "c1"},
        }
        ks._publish_row(missing_cause)
        self.assertEqual(len(failures), 2)
        ok = {
            "event_id": "k4", "event_timestamp": "t", "aggregate_type": "wr",
            "aggregate_id": "w1",
            "payload": {"event_type": "work_request.completed",
                        "correlation_id": "c1", "causation_id": "cause"},
        }
        ks._publish_row(ok)
        self.assertEqual(calls[-1][0], "nexus.kernel.v1.transition.work_request.completed")

    def test_publish_row_import_error_and_exception(self):
        sys.modules["nats_publisher"] = None
        sys.modules["nats_envelope"] = None
        sys.modules["nats_envelope.envelope"] = None
        ks._publish_row({
            "event_id": "k1", "event_timestamp": "t", "payload": {}, "aggregate_type": "x",
        })
        calls, failures = [], []
        sys.modules.update(_install_fake_nats(calls, failures, raise_on_publish=True))
        ks._publish_row({
            "event_id": "k2", "event_timestamp": "t", "payload": {}, "aggregate_type": "x",
        })

    def test_run_loop_polls_dedups_and_stops(self):
        conn = _FakeConn([[
            {"event_id": "dup", "event_type": ks.EVENT_TYPE, "event_timestamp": "t",
             "payload": {}, "aggregate_type": "k", "sequence_number": 1},
            {"event_id": "e2", "event_type": ks.EVENT_TYPE, "event_timestamp": "t",
             "payload": {}, "aggregate_type": "k", "sequence_number": 2},
            {"event_id": "e3", "event_type": ks.EVENT_TYPE, "event_timestamp": "t",
             "payload": {}, "aggregate_type": "k", "sequence_number": 3},
        ]])
        sys.modules.update(_install_psycopg2(conn))
        ks.write_offset(0, ["dup"])
        seen = []

        def fake_publish(row):
            seen.append(row["event_id"])
            if row["event_id"] == "e2":
                raise RuntimeError("publish boom")
            ks._running = False

        saved_publish = ks._publish_row
        ks._publish_row = fake_publish
        try:
            ks.run_kernel_subscriber()
        finally:
            ks._publish_row = saved_publish
        self.assertEqual(seen, ["e2", "e3"])
        self.assertTrue(conn.closed)
        self.assertEqual(ks.read_offset()[0], 3)

    def test_run_loop_empty_batch_and_nats_sidecar(self):
        conn = _FakeConn([[]])
        sys.modules.update(_install_psycopg2(conn))
        calls, failures = [], []
        sys.modules.update(_install_fake_nats(calls, failures))
        ks.NATS_URL = "nats://example"
        ks._running = True

        def fake_sleep(_s):
            ks._running = False

        with mock.patch.object(ks.time, "sleep", fake_sleep):
            ks.run_kernel_subscriber()
        self.assertTrue(conn.closed)
        self.assertIn(("start", "nats://example"), calls)
        self.assertIn(("stop", None), calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
