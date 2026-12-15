"""Guards for the probe-receipt declaration rule (V225 emitter half).

Pinned promises:

  1. A receipt whose id (or payload correlation id) is in the probe namespace
     must declare ``payload.metadata.probe = true``.
  2. The declaration is accepted as JSON true and as the strings "true"/"TRUE",
     so it agrees with the V225 view, which compares lowercase text.
  3. A write that omits the declaration is refused BEFORE any SQL runs.
  4. Normal receipts are unaffected.
  5. Summary wording is not used: a receipt that says "probe" in its summary
     but uses a normal id is left alone. Wording is not a contract.

Hermetic: stub connection only. No database is touched.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from lilac import (  # noqa: E402
    LilacAdapter,
    LilacPersistenceError,
    declares_probe,
    probe_id,
    require_probe_declaration,
)


class _NoSqlConn:
    """A connection that fails the test if the guard lets a write through."""

    def cursor(self):  # pragma: no cover - only reached on a guard miss
        raise AssertionError("guard should have refused before touching the DB")


class ProbeDeclarationTests(unittest.TestCase):
    def test_probe_id_detected_from_source_id(self):
        self.assertEqual(
            probe_id("probe-receipt-issued-8261650-20261117T1852Z", {}),
            "probe-receipt-issued-8261650-20261117T1852Z",
        )
        self.assertEqual(
            probe_id("receipt-issued-probe-8261650-review-pass-20261117T1857Z", {}),
            "receipt-issued-probe-8261650-review-pass-20261117T1857Z",
        )

    def test_probe_id_detected_from_payload_correlation_id(self):
        payload = {"correlation_id": "PROBE-upper-case"}
        self.assertEqual(probe_id("6132a1f2-aaaa", payload), "PROBE-upper-case")

    def test_normal_receipt_is_not_a_probe(self):
        self.assertIsNone(probe_id("6132a1f2-b638-4cfc-a1a4-b3b9d4118629", {}))

    def test_summary_wording_is_not_a_contract(self):
        payload = {"summary": "Probe: receipt.issued verification"}
        self.assertIsNone(probe_id("6132a1f2-b638", payload))

    def test_declaration_forms(self):
        self.assertTrue(declares_probe({"metadata": {"probe": True}}))
        self.assertTrue(declares_probe({"metadata": {"probe": "true"}}))
        self.assertTrue(declares_probe({"metadata": {"probe": "TRUE"}}))
        self.assertFalse(declares_probe({"metadata": {"probe": False}}))
        self.assertFalse(declares_probe({"metadata": {"probe": "no"}}))
        self.assertFalse(declares_probe({}))

    def test_undeclared_probe_is_refused_by_the_helper(self):
        with self.assertRaises(LilacPersistenceError) as ctx:
            require_probe_declaration("probe-8261650-test", {"metadata": {}})
        self.assertIn("metadata.probe", str(ctx.exception))
        self.assertIn("V225", str(ctx.exception))

    def test_declared_probe_passes_the_helper(self):
        require_probe_declaration(
            "probe-8261650-test", {"metadata": {"probe": True}}
        )

    def test_adapter_refuses_before_any_sql(self):
        adapter = LilacAdapter(connection_factory=lambda: None)
        with self.assertRaises(LilacPersistenceError):
            adapter.insert_receipt(
                _NoSqlConn(),
                kind="block",
                source_receipt_id="probe-receipt-issued-8261650-20261210T000000Z",
                payload={"plan_id": "8261650", "summary": "Probe"},
            )

    def test_adapter_lets_a_declared_probe_reach_the_write(self):
        adapter = LilacAdapter(connection_factory=lambda: None)
        # The stub raises AssertionError when the guard lets the write start.
        with self.assertRaises(AssertionError) as ctx:
            adapter.insert_receipt(
                _NoSqlConn(),
                kind="block",
                source_receipt_id="probe-8261650-declared",
                payload={"plan_id": "8261650", "metadata": {"probe": True}},
            )
        self.assertIn("touching the DB", str(ctx.exception))

    def test_normal_receipt_reaches_the_write(self):
        adapter = LilacAdapter(connection_factory=lambda: None)
        with self.assertRaises(AssertionError) as ctx:
            adapter.insert_receipt(
                _NoSqlConn(),
                kind="review_pass",
                source_receipt_id="6132a1f2-b638-4cfc-a1a4-b3b9d4118629",
                payload={"plan_id": "8261650"},
            )
        self.assertIn("touching the DB", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
