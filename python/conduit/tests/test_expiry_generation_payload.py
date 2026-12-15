"""Expiry detection carries the generation identity its readers need.

W-B2 (plan 8261674): when a ticket generation expires, the
``transition.rejected`` event must say WHICH generation expired — plan, role,
positional generation and the expiry timestamp — and must state
``implies_completion: false`` so an expired generation is never read as a
completed one. Before this the payload carried only from/to status, and the
``expires_at`` value was psycopg2's datetime rather than the ISO-8601 string
the TypeScript emitter writes (the event payload is JSON-serialized).

Drives ``DBAdapter.detect_expired_tickets`` with a fake connection; the kernel
transition recorder is patched so the test asserts the payload contract, not
the INSERT text.
"""

import os
import sys
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from db_adapter import DBAdapter  # noqa: E402


class _Cursor:
    def __init__(self, rows=None, rowcount=0):
        self._rows = rows
        self.rowcount = rowcount

    def fetchall(self):
        return self._rows


class _ExpiryStore:
    """Connection fake honoring detect_expired_tickets' three statements."""

    def __init__(self, rows, rowcount=0):
        self.rows = rows
        self.rowcount = rowcount
        self.sql = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split()).lower()
        self.sql.append((normalized, params))
        if normalized.startswith("select t.id"):
            return _Cursor(rows=self.rows)
        if normalized.startswith("update tickets"):
            return _Cursor(rowcount=self.rowcount)
        if normalized.startswith("insert into kernel.transition_event"):
            return _Cursor()
        raise AssertionError(f"Unexpected SQL: {sql}")

    def commit(self):
        pass


class ExpiryGenerationPayloadTest(unittest.TestCase):
    def setUp(self):
        self.db = DBAdapter.__new__(DBAdapter)

    def _run(self, store):
        with patch.object(self.db, "_get_connection", return_value=store):
            with patch.object(self.db, "_record_kernel_transition") as record:
                count = self.db.detect_expired_tickets()
        return count, record

    def test_payload_names_the_generation_and_is_not_a_completion(self):
        expires = datetime(2026, 11, 18, 12, 30, tzinfo=timezone.utc)
        store = _ExpiryStore(rows=[("t-1", "claimed", "plan-1", "tester", expires, 3)], rowcount=1)
        count, record = self._run(store)

        self.assertEqual(count, 1)
        record.assert_called_once()
        kwargs = record.call_args.kwargs
        self.assertEqual(kwargs["aggregate_type"], "ticket")
        self.assertEqual(kwargs["aggregate_id"], "t-1")
        self.assertEqual(kwargs["event_type"], "transition.rejected")

        payload = kwargs["payload"]
        self.assertEqual(payload["plan_id"], "plan-1")
        self.assertEqual(payload["role"], "tester")
        self.assertEqual(payload["generation"], 3)
        self.assertEqual(payload["expires_at"], expires.isoformat())
        self.assertEqual(payload["from_status"], "claimed")
        self.assertEqual(payload["to_status"], "expired")
        self.assertEqual(payload["reason"], "expiry_detection")
        self.assertIs(payload["implies_completion"], False)

    def test_non_datetime_expiry_is_passed_through_verbatim(self):
        store = _ExpiryStore(rows=[("t-2", "open", "plan-2", "engineer", "2026-11-18T12:30:00Z", "2")])
        _count, record = self._run(store)
        payload = record.call_args.kwargs["payload"]
        self.assertEqual(payload["expires_at"], "2026-11-18T12:30:00Z")
        self.assertEqual(payload["generation"], 2)

    def test_no_expired_tickets_records_no_transition(self):
        count, record = self._run(_ExpiryStore(rows=[]))
        self.assertEqual(count, 0)
        record.assert_not_called()

    def test_null_affected_list_records_no_transition(self):
        count, record = self._run(_ExpiryStore(rows=None))
        self.assertEqual(count, 0)
        record.assert_not_called()

    def test_select_derives_generation_positionally_per_plan_and_role(self):
        store = _ExpiryStore(rows=[])
        self._run(store)
        select = store.sql[0][0]
        self.assertIn("count(*)", select)
        self.assertIn("g.plan_id = t.plan_id", select)
        self.assertIn("g.role = t.role", select)
        self.assertIn("(g.created_at, g.id) <= (t.created_at, t.id)", select)