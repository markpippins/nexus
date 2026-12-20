"""write_queue_reconciler contract tests — write-queue reconciliation.

Covers the pure classification/parsing logic of write_queue_reconciler.py
(no live NATS/DB required; DB interactions use a fake):

  - _unwrap handles both CanonicalEnvelope-wrapped and bare WriteQueueEntry
  - _classify detects non-replay outcomes:
      duplicate_submission, missing_capability, stale_version
  - clean entries classify as result (safe to apply)
  - _apply records to the applied table (idempotent on writeId)
"""
import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(__file__))

import write_queue_reconciler as wqr


class FakeDb:
    """Minimal fake psycopg2 connection: records _apply inserts."""

    def __init__(self):
        self.applied = []
        self.outbox = []
        self.updates = []
        self.last_sql = ""
        self.statements = []
        self.transactions = []
        self.versioned = True
        self.updated_rows = 1
        self.inserted_events = 1
        self.replay_row = (None, None, False, None, None)
        # Pre-existence verdict for the reconciler's to_regclass assert
        # (True = canonical DDL provisioned the staging table).
        self.applied_table_exists = True

    def cursor(self):
        return FakeCursor(self)

    def set_session(self, **settings):
        self.settings = settings

    def __enter__(self):
        self.transactions.append("begin")
        return self

    def __exit__(self, exc_type, *_):
        self.transactions.append("rollback" if exc_type else "commit")

    def close(self):
        pass


class FakeCursor:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=None):
        self.db.last_sql = sql
        self.db.statements.append((sql, params))
        if "INSERT INTO" in sql and "write_queue_applied" in sql:
            self.db.applied.append(params)
        if "INSERT INTO" in sql and "keychain_event_outbox" in sql:
            self.db.outbox.append(params)
            self.rowcount = self.db.inserted_events
        if "UPDATE" in sql and "write_queue_applied" in sql:
            self.db.updates.append(params)
            self.rowcount = self.db.updated_rows

    def close(self):
        pass

    def fetchone(self):
        if "pg_attribute" in self.db.last_sql:
            return (1,) if self.db.versioned else None
        if "AS same_intent" in self.db.last_sql:
            return self.db.replay_row
        if "to_regclass" in self.db.last_sql:
            return ("t",) if self.db.applied_table_exists else (None,)
        return ("0",)


class _Ctx:
    """Reset module state between tests (env capability, _seen)."""

    def __enter__(self):
        self.old_cap = os.environ.get("WRITE_QUEUE_CAPABILITY")
        os.environ["WRITE_QUEUE_CAPABILITY"] = "nexus.storage.canonical"
        wqr._seen.clear()
        return self

    def __exit__(self, *a):
        if self.old_cap is None:
            os.environ.pop("WRITE_QUEUE_CAPABILITY", None)
        else:
            os.environ["WRITE_QUEUE_CAPABILITY"] = self.old_cap
        wqr._seen.clear()


BASE_INTENT = {
    "writeId": "tr-1",
    "target": "solscript.proposition",
    "verb": "transition-entity",
    "payload": {"proposition_id": "p-1"},
    "schemaVersion": "1",
    "baseVersion": "0",
    "requiredCapability": "nexus.storage.canonical",
}


class TestUnwrap(unittest.TestCase):

    def test_bare_write_queue_entry(self):
        with _Ctx():
            entry, subj = wqr._unwrap({"intent": BASE_INTENT, "correlationId": "c-1"})
            self.assertEqual(entry["intent"]["writeId"], "tr-1")
            self.assertEqual(subj, "")

    def test_canonical_envelope_wrapped(self):
        with _Ctx():
            data = {
                "event_id": "evt-1", "event_type": "WriteQueueEntry",
                "subject": "nexus.write-queue.v1.solscript.proposition.transition-entity",
                "payload": {"intent": BASE_INTENT, "correlationId": "c-1"},
            }
            entry, subj = wqr._unwrap(data)
            self.assertEqual(entry["intent"]["writeId"], "tr-1")
            self.assertTrue(subj.startswith("nexus.write-queue"))

    def test_non_entry_ignored(self):
        with _Ctx():
            self.assertIsNone(wqr._unwrap({"event_type": "SomethingElse", "payload": {}}))


class TestClassify(unittest.TestCase):

    def test_clean_intent_is_result(self):
        with _Ctx():
            outcome, detail = wqr._classify(dict(BASE_INTENT), None, "tr-1")
            self.assertEqual(outcome, wqr.RESULT)

    def test_missing_capability(self):
        with _Ctx():
            intent = dict(BASE_INTENT)
            intent["requiredCapability"] = "some.other.capability"
            outcome, detail = wqr._classify(intent, None, "tr-2")
            self.assertEqual(outcome, wqr.MISSING_CAPABILITY)

    def test_duplicate_submission(self):
        with _Ctx():
            wqr._seen.add("tr-3")
            outcome, detail = wqr._classify(dict(BASE_INTENT), None, "tr-3")
            self.assertEqual(outcome, wqr.DUPLICATE_SUBMISSION)

    def test_stale_version(self):
        with _Ctx():
            # DB reports target version "5", intent based on "0" → stale
            db = FakeDb()
            db.fetchone_result = ("5",)  # not used; see below
            # Patch _current_target_version to return "5"
            orig = wqr._current_target_version
            wqr._current_target_version = lambda db, t: "5"
            try:
                outcome, detail = wqr._classify(dict(BASE_INTENT), db, "tr-4")
                self.assertEqual(outcome, wqr.STALE_VERSION)
            finally:
                wqr._current_target_version = orig


class TestDurableReplay(unittest.TestCase):
    def test_no_subscription_without_durable_database(self):
        import asyncio

        postgres, nats = MagicMock(), MagicMock()
        postgres.connect.side_effect = ConnectionError("postgres offline")
        with patch.dict(sys.modules, {"psycopg2": postgres, "nats": nats,
                                      "nats.js": MagicMock(), "nats.js.api": MagicMock()}):
            with self.assertRaisesRegex(ConnectionError, "postgres offline"):
                asyncio.run(wqr.run_reconciler())
        nats.connect.assert_not_called()

    def test_terminal_decisions_are_duplicates_after_restart(self):
        with _Ctx():
            db = FakeDb()
            for decision in ("committed", "refused", "rejected"):
                with self.subTest(decision=decision):
                    db.replay_row = ("tr-1", decision, True, "transition_entity", decision)
                    outcome, detail = wqr._classify(BASE_INTENT, db, "tr-1")
                    self.assertEqual(outcome, wqr.DUPLICATE_SUBMISSION)
                    self.assertIn(decision, detail)

    def test_different_content_wins_over_seen_cache(self):
        with _Ctx():
            db = FakeDb()
            wqr._remember("tr-1")
            db.replay_row = ("tr-1", "refused", False, "transition_entity", "refused")
            for fields in ({"verb": "other"}, {"target": "other"}, {"payload": {"changed": True}}):
                outcome, _ = wqr._classify(dict(BASE_INTENT, **fields), db, "tr-1")
                self.assertEqual(outcome, wqr.CONFLICTING_MUTATION)

    def test_pending_without_event_bypasses_cache(self):
        with _Ctx():
            db = FakeDb()
            db.replay_row = ("tr-1", "pending", True, None, None)
            wqr._remember("tr-1")
            intent = dict(BASE_INTENT, baseVersion=None)
            self.assertEqual(wqr._classify(intent, db, "tr-1")[0], wqr.RESULT)

    def test_inconsistent_evidence_cannot_trigger_a_second_decision(self):
        with _Ctx():
            db = FakeDb()
            for row in [
                ("tr-1", "pending", True, "transition_entity", "refused"),
                ("tr-1", "committed", True, None, None),
                (None, None, False, "transition_entity", "refused"),
                ("tr-1", "refused", True, "transition_entity", "committed"),
                ("tr-1", "refused", True, "other", "refused"),
            ]:
                with self.subTest(row=row):
                    db.replay_row = row
                    self.assertEqual(wqr._classify(BASE_INTENT, db, "tr-1")[0], wqr.CONFLICTING_MUTATION)

    def test_capability_precedes_lookup_and_errors_reach_nak_handler(self):
        with _Ctx():
            db = MagicMock()
            db.cursor.return_value.execute.side_effect = RuntimeError("lookup failed")
            denied = dict(BASE_INTENT, requiredCapability="other")
            self.assertEqual(wqr._classify(denied, db, "tr-1")[0], wqr.MISSING_CAPABILITY)
            db.cursor.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "lookup failed"):
                wqr._classify(BASE_INTENT, db, "tr-1")
            db.cursor.return_value.close.assert_called_once()


class TestApply(unittest.TestCase):

    def test_generic_intent_stages_and_applies(self):
        with _Ctx():
            db = FakeDb()
            # Generic target/verb → staging-only path (safe no-op apply)
            intent = dict(BASE_INTENT)
            intent["target"] = "some.other.surface"
            intent["verb"] = "upsert"
            ok, detail = wqr._apply(intent, db)
            self.assertTrue(ok)
            self.assertEqual(len(db.applied), 1, "staging row recorded")
            self.assertIn("staged", detail)
            # idempotent: re-apply is a no-op at the DB level (ON CONFLICT)
            ok2, _ = wqr._apply(intent, db)
            self.assertTrue(ok2)

    def test_transition_entity_requires_entity_and_transition(self):
        with _Ctx():
            db = FakeDb()
            # BASE_INTENT targets transition-entity but lacks entityId/transitionId
            ok, detail = wqr._apply(dict(BASE_INTENT), db)
            self.assertFalse(ok)
            self.assertIn("missing entityId/transitionId", detail)

    def test_transition_entity_applies_real_mutation(self):
        with _Ctx():
            db = FakeDb()
            intent = dict(BASE_INTENT)
            intent["writeId"] = "tr-e2e"
            intent["correlationId"] = "corr-e2e"
            intent["payload"] = {
                "entityId": "ent-1",
                "transitionId": "trans-1",
            }

            # Patch the interpreter to a committed outcome
            import types
            class _FakeInterp:
                last_transition_event = {"event_id": "evt-x"}
                def transition_entity(self, entity_id, transition_id, **kw):
                    return True, [{"rule_id": "r1", "passed": True}]

            import unittest.mock as um
            with um.patch("SOLScript.solscript.interpreter.ResolutionInterpreter",
                          return_value=_FakeInterp()):
                ok, detail = wqr._apply(intent, db)
            self.assertTrue(ok)
            self.assertIn("committed", detail)
            self.assertEqual(len(db.outbox), 1, "KeychainEvent recorded to outbox")
            # outbox outcome = committed
            self.assertEqual(db.outbox[0][3], "committed")
            # audit staging updated
            self.assertTrue(db.updates)


class TestHydration(unittest.TestCase):
    """Governed-transition interpreter hydration (startup seed loading).

    The reconciler hydrates once via hydrate_interpreter(); with no usable
    governed surfaces (entities + state transitions) it stays unhydrated and
    _apply_transition_entity decides on a fresh empty interpreter — the
    deterministic entity-not-found rejection, durably recorded.
    """

    def _reset(self):
        wqr._HYDRATED_INTERPRETER = None
        wqr._HYDRATION_ATTEMPTED = False

    def setUp(self):
        self._reset()

    def tearDown(self):
        self._reset()

    def test_get_interpreter_hydrated_wins(self):
        sentinel = object()
        wqr._HYDRATED_INTERPRETER = sentinel
        self.assertIs(wqr._get_interpreter(), sentinel)

    def test_get_interpreter_unhydrated_is_fresh(self):
        a = wqr._get_interpreter()
        b = wqr._get_interpreter()
        self.assertIsNot(a, b, "unhydrated path must hand out fresh empty interpreters")

    def test_hydrate_without_dsn_is_false(self):
        import asyncio
        self.assertFalse(asyncio.run(wqr.hydrate_interpreter(None)))
        self.assertTrue(wqr._HYDRATION_ATTEMPTED)
        self.assertIsNone(wqr._HYDRATED_INTERPRETER)

    def _patch_asyncpg(self, pool):
        import types, unittest.mock as um
        fake = types.SimpleNamespace()
        async def _create_pool(*a, **kw):
            return pool
        fake.create_pool = _create_pool
        return um.patch.dict("sys.modules", {"asyncpg": fake})

    def test_hydrate_empty_store_stays_unhydrated(self):
        """Schema-only store (no entities/transitions) → unhydrated verdict."""
        import asyncio, types, unittest.mock as um

        class _FakePool:
            async def close(self):
                pass

        class _FakeLoader:
            def __init__(self, interp, pool):
                self.interp = interp
            async def load_all(self):
                pass  # store carries no seed rows

        with self._patch_asyncpg(_FakePool()), \
                um.patch("SOLScript.solscript.database_loader.DatabaseLoader", _FakeLoader):
            ok = asyncio.run(wqr.hydrate_interpreter("postgres://x"))
        self.assertFalse(ok, "empty store must not hydrate")
        self.assertIsNone(wqr._HYDRATED_INTERPRETER)

    def test_hydrate_with_seed_data_enables_governed_path(self):
        """Entities + transitions present → hydrated; _apply uses it."""
        import asyncio, types, unittest.mock as um

        class _FakePool:
            async def close(self):
                pass

        class _FakeLoader:
            def __init__(self, interp, pool):
                self.interp = interp
            async def load_all(self):
                self.interp.entities["e-1"] = object()
                self.interp.state_transitions["t-1"] = object()

        with self._patch_asyncpg(_FakePool()), \
                um.patch("SOLScript.solscript.database_loader.DatabaseLoader", _FakeLoader):
            ok = asyncio.run(wqr.hydrate_interpreter("postgres://x"))
        self.assertTrue(ok)
        self.assertIsNotNone(wqr._HYDRATED_INTERPRETER)

        # The governed apply path must decide against the HYDRATED instance.
        class _HydratedInterp:
            last_transition_event = {"event_id": "evt-h"}
            def transition_entity(self, entity_id, transition_id, **kw):
                return True, [{"rule_id": "r1", "passed": True}]

        wqr._HYDRATED_INTERPRETER = _HydratedInterp()
        db = FakeDb()
        intent = dict(BASE_INTENT)
        intent["writeId"] = "tr-hyd"
        intent["correlationId"] = "corr-hyd"
        intent["payload"] = {"entityId": "e-1", "transitionId": "t-1"}
        ok, detail = wqr._apply(intent, db)
        self.assertTrue(ok)
        self.assertIn("committed", detail)
        self.assertEqual(len(db.outbox), 1, "KeychainEvent to outbox")

    def test_governed_refusal_is_a_result_not_partial_application(self):
        """Contract (typespec/v1/write-queue): a DECIDED refusal finished the
        reconciliation — outcome result — it is NOT partial_application
        ("only part of the mutation applied"). Empirically misclassified on
        the first live governed arc, 2026-09-25.
        """
        import unittest.mock as um

        class _RefusingInterp:
            last_transition_event = {"event_id": "evt-r"}
            def transition_entity(self, entity_id, transition_id, **kw):
                return False, [{"rule_id": "r1", "passed": False}]

        with _Ctx(), um.patch("SOLScript.solscript.interpreter.ResolutionInterpreter",
                              return_value=_RefusingInterp()):
            db = FakeDb()
            intent = dict(BASE_INTENT)
            intent["writeId"] = "tr-refuse"
            intent["payload"] = {"entityId": "e-1", "transitionId": "t-1"}
            ok, detail = wqr._apply(intent, db)
        self.assertTrue(ok, "refused is a decided, completed reconciliation")
        self.assertIn("refused", detail)
        self.assertEqual(len(db.outbox), 1, "refusal KeychainEvent durably recorded")
        self.assertEqual(db.outbox[0][3], "refused")


class TestSubscriber(unittest.IsolatedAsyncioTestCase):
    """Drive the real subscription callback with offline transports."""

    def setUp(self):
        self.db = FakeDb()
        self.pg = MagicMock()
        self.pg.connect.return_value = self.db
        self.nc = AsyncMock()
        self.js = AsyncMock()
        self.nc.jetstream = MagicMock(return_value=self.js)
        self.nats = MagicMock(connect=AsyncMock(return_value=self.nc))
        self.api = MagicMock()

    @staticmethod
    def message(entry):
        raw = entry if isinstance(entry, bytes) else json.dumps(entry).encode()
        return AsyncMock(data=raw, subject=wqr.SUBJECT)

    async def consume(self, *messages):
        async def deliver():
            for msg in messages:
                await self.js.subscribe.await_args.kwargs["cb"](msg)

        drivers = {"psycopg2": self.pg, "nats": self.nats, "nats.js.api": self.api}
        with _Ctx(), patch.dict(sys.modules, drivers), patch.object(wqr, "hydrate_interpreter"), \
                patch.object(wqr, "_shutdown", AsyncMock(wait=AsyncMock(side_effect=deliver))):
            await wqr.run_reconciler()
        self.assertTrue(self.js.subscribe.await_args.kwargs["manual_ack"])
        self.assertEqual(self.api.ConsumerConfig.call_args.kwargs["ack_policy"], self.api.AckPolicy.EXPLICIT)
        self.js.subscribe.return_value.unsubscribe.assert_awaited_once()
        self.nc.drain.assert_awaited_once()

    def published(self):
        return [json.loads(call.args[1])["payload"] for call in self.nc.publish.await_args_list]

    async def test_database_required_before_subscription(self):
        self.pg.connect.side_effect = ConnectionError("offline")
        with self.assertRaises(ConnectionError):
            await self.consume()
        self.nats.connect.assert_not_awaited()

    async def test_lookup_failure_naks_then_redelivery_acks_durable_decision(self):
        self.db.replay_row = ("tr-1", "refused", True, "transition_entity", "refused")
        failed, retried = [self.message({"intent": BASE_INTENT}) for _ in range(2)]
        with patch.object(self.db, "cursor", side_effect=[ConnectionError("lookup"), FakeCursor(self.db)]), \
                patch.object(wqr, "_apply") as apply:
            await self.consume(failed, retried)
        failed.nak.assert_awaited_once()
        failed.ack.assert_not_awaited()
        retried.ack.assert_awaited_once()
        retried.nak.assert_not_awaited()
        apply.assert_not_called()
        self.assertEqual([p["outcome"] for p in self.published()], [wqr.DUPLICATE_SUBMISSION])
        self.assertIsNone(self.published()[0]["producedEventId"])

    async def test_conflict_acknowledged_without_mutation(self):
        self.db.replay_row = ("tr-1", "committed", False, "transition_entity", "committed")
        msg = self.message({"intent": BASE_INTENT})
        with patch.object(wqr, "_apply") as apply:
            await self.consume(msg)
        apply.assert_not_called()
        msg.ack.assert_awaited_once()
        self.assertEqual(self.published()[0]["outcome"], wqr.CONFLICTING_MUTATION)

    async def test_correlated_pending_delivery_uses_same_staging_and_outbox_key(self):
        self.js.consumer_info.side_effect = LookupError("new durable")
        self.db.replay_row = ("corr", "pending", True, None, None)
        intent = dict(BASE_INTENT, writeId=None, payload={"entityId": "e", "transitionId": "t"})
        msg = self.message({"payload": {"intent": intent, "correlationId": "corr"}})
        with patch.object(wqr, "_get_interpreter") as factory:
            factory.return_value.transition_entity.return_value = (False, [])
            factory.return_value.last_transition_event = {"outcome": "refused"}
            await self.consume(msg)
        msg.ack.assert_awaited_once()
        self.assertEqual(self.db.applied[0][0], "corr")
        self.assertEqual(self.db.outbox[0][1], "corr")
        event, = self.published()
        self.assertEqual((event["outcome"], event["writeId"], event["producedEventId"]),
                         (wqr.RESULT, "corr", "corr"))

    async def test_decision_locks_before_lookup_and_commits_before_ack(self):
        self.db.versioned = False
        msg = self.message({"intent": dict(BASE_INTENT, payload={"entityId": "e", "transitionId": "t"})})
        msg.ack.side_effect = lambda: self.assertEqual(self.db.transactions, ["begin", "commit"])
        await self.consume(msg)
        self.assertEqual(self.db.settings, {"isolation_level": "READ COMMITTED", "autocommit": False})
        statements = self.db.statements
        self.assertIn("pg_advisory_xact_lock", statements[0][0])
        self.assertEqual(statements[0][1], ("cascade.write_queue:tr-1",))
        self.assertIn("AS same_intent", statements[1][0])
        self.assertFalse(any("MAX(version)" in sql for sql, _ in statements))
        self.assertEqual(len(self.db.outbox), 1)
        msg.ack.assert_awaited_once()
        msg.nak.assert_not_awaited()

    async def test_suppressed_event_insert_cannot_finalize_or_ack(self):
        self.db.inserted_events = 0
        msg = self.message({"intent": dict(BASE_INTENT, payload={"entityId": "e", "transitionId": "t"})})
        await self.consume(msg)
        self.assertEqual(self.db.transactions, ["begin", "rollback"])
        self.assertEqual(self.db.updates, [])
        msg.nak.assert_awaited_once()
        msg.ack.assert_not_awaited()
        self.nc.publish.assert_not_awaited()

    async def test_failed_finalization_rolls_back_and_restores_interpreter_before_nak(self):
        from types import SimpleNamespace
        entity = SimpleNamespace(attributes={"state": "draft"})
        interpreter = MagicMock(entities={"e": entity}, last_transition_event=None)

        def transition(*args, **kwargs):
            entity.attributes["state"] = "approved"
            interpreter.last_transition_event = {"outcome": "committed"}
            return True, []

        interpreter.transition_entity.side_effect = transition
        self.db.updated_rows = 0
        msg = self.message({"intent": dict(BASE_INTENT, payload={"entityId": "e", "transitionId": "t"})})
        with patch.object(wqr, "_HYDRATED_INTERPRETER", interpreter):
            await self.consume(msg)
        interpreter.transition_entity.assert_called_once()
        self.assertEqual(self.db.transactions, ["begin", "rollback"])
        self.assertEqual(entity.attributes, {"state": "draft"})
        self.assertIsNone(interpreter.last_transition_event)
        self.assertEqual(len(self.db.outbox), 1)  # Attempted before the failing UPDATE.
        msg.nak.assert_awaited_once()
        msg.ack.assert_not_awaited()
        self.nc.publish.assert_not_awaited()

    async def test_invalid_entries_terminate_without_redelivery(self):
        messages = [self.message(entry) for entry in (b"{", {}, {"intent": {}})]
        await self.consume(*messages)
        for msg in messages:
            msg.term.assert_awaited_once()
            msg.ack.assert_not_awaited()
            msg.nak.assert_not_awaited()
        self.nc.publish.assert_not_awaited()


class TestStagingTableAssert(unittest.TestCase):
    """write_queue_applied pre-existence assert (tester inspection cbe83e25).

    The staging table is canonical DDL (nexus-ci-bootstrap.sql snapshot +
    production V-migrations). The reconciler used to self-provision with
    CREATE TABLE IF NOT EXISTS — masking snapshot drift behind an inferred
    local shape. It now asserts pre-existence and fails loudly.
    """

    def test_missing_table_fails_loudly(self):
        with _Ctx():
            db = FakeDb()
            db.applied_table_exists = False
            intent = dict(BASE_INTENT)
            intent["writeId"] = "tr-missing"
            with self.assertRaisesRegex(RuntimeError, "write_queue_applied.*self-provision"):
                wqr._apply(intent, db)
        self.assertEqual(db.applied, [], "no staging insert when the surface is absent")

    def test_present_table_stages_normally(self):
        with _Ctx():
            db = FakeDb()
            intent = dict(BASE_INTENT)
            intent["writeId"] = "tr-present"
            # Unmapped target: isolates the staging assert from the
            # governed interpreter path (covered by its own tests).
            intent["target"] = "ci.probe/touch"
            intent["verb"] = "touch"
            ok, detail = wqr._apply(intent, db)
        self.assertTrue(ok)
        self.assertEqual(len(db.applied), 1, "staging row recorded")

    def test_staging_never_creates_tables(self):
        """The CREATE TABLE IF NOT EXISTS drift-mask must stay gone."""
        import inspect
        src = inspect.getsource(wqr._stage_applied)
        self.assertNotIn("CREATE TABLE", src)


if __name__ == "__main__":
    unittest.main()