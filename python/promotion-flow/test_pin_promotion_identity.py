"""Regression tests for the confirmed W6.04 promotion identity labels.

The transitioned triplet is binding for gate evidence:
- contract  governance-admission-envelope@v1
- evaluator governed-admission-evaluator@w4.06+g1
- law       doctrine-corpus+witnessed-run-classifier@w3.06+f0

These tests prove the canonical labels/digests, append-only pin behavior, and
fail-closed validation (missing or mismatched historical pins are surfaced and
never silently rewritten).
"""
import hashlib
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import pin_promotion_identity as identity

CONFIRMED = {
    "contract": ("governance-admission-envelope", "v1", "be5c95b96ad6f6fb"),
    "evaluator": ("governed-admission-evaluator", "w4.06+g1", "bfeae320ad11141f"),
    "law": ("doctrine-corpus+witnessed-run-classifier", "w3.06+f0", "5f5610df48e33c7d"),
}


def canonical_pin(canon):
    return {member: identity._member_identity(canon[member]) for member in CONFIRMED}


def independent_digest(files):
    digest = hashlib.sha256()
    for rel in files:
        with open(os.path.join(identity.NEXUS_ROOT, rel), "rb") as handle:
            digest.update(handle.read())
        digest.update(b"\x00")
    return digest.hexdigest()


class CanonicalTripletTests(unittest.TestCase):
    def test_confirmed_labels_and_digests(self):
        canon = identity.canonical_triplet()
        self.assertEqual(set(canon), set(CONFIRMED))
        for member, (name, version, prefix) in CONFIRMED.items():
            with self.subTest(member=member):
                self.assertEqual(canon[member]["name"], name)
                self.assertEqual(canon[member]["version"], version)
                self.assertEqual(canon[member]["sources"], getattr(identity, f"{member.upper()}_FILES"))
                self.assertEqual(len(canon[member]["digest"]), 64)
                self.assertTrue(canon[member]["digest"].startswith(prefix))
                self.assertEqual(canon[member]["digest"], independent_digest(canon[member]["sources"]))

    def test_missing_identity_source_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(identity, "NEXUS_ROOT", temp):
            with self.assertRaises(FileNotFoundError):
                identity._sha256_files(["missing.ts"])


class ValidateTests(unittest.TestCase):
    def setUp(self):
        self.canon = identity.canonical_triplet()
        self.pin = canonical_pin(self.canon)

    def test_accepts_canonical_pin(self):
        manifests = [{"batch_id": "b1", "identity_pin": self.pin}]
        self.assertEqual(identity.validate(manifests, self.canon), ([], []))

    def test_missing_pin_is_surfaced(self):
        manifests = [{"batch_id": "legacy"}]
        errors, missing = identity.validate(manifests, self.canon)
        self.assertEqual(errors, [])
        self.assertEqual(missing, ["legacy"])

    def test_each_member_mismatch_is_surfaced_without_rewrite(self):
        for member in CONFIRMED:
            with self.subTest(member=member):
                bad = dict(self.pin)
                changed = dict(self.pin[member])
                changed["version"] = "wrong+label"
                bad[member] = changed
                manifest = {"batch_id": "hist", "identity_pin": bad}
                before = dict(manifest["identity_pin"])
                errors, missing = identity.validate([manifest], self.canon)
                self.assertEqual(missing, [])
                self.assertEqual(len(errors), 1)
                self.assertIn("hist: " + member + " mismatch", errors[0])
                self.assertEqual(manifest["identity_pin"], before)

    def test_historical_advisory_pins_stay_fail_closed(self):
        historical = {
            "batch_id": "old",
            "identity_pin": {
                "contract": self.pin["contract"],
                "evaluator": dict(self.pin["evaluator"], version="w4.06+advisory"),
                "law": dict(self.pin["law"], version="w3.06+advisory"),
            },
        }
        errors, missing = identity.validate([historical], self.canon)
        self.assertEqual(missing, [])
        self.assertEqual(len(errors), 2)
        self.assertEqual(historical["identity_pin"]["evaluator"]["version"], "w4.06+advisory")
        self.assertEqual(historical["identity_pin"]["law"]["version"], "w3.06+advisory")


class MainBehaviorTests(unittest.TestCase):
    def _run(self, argv):
        output = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(output):
            code = identity.main()
        return code, output.getvalue()

    def test_dry_run_never_writes(self):
        manifests = [{"batch_id": "b1"}]
        with patch.object(identity, "load_manifests", return_value=manifests), \
                patch.object(identity, "save_manifest", side_effect=AssertionError("write")), \
                patch.object(identity, "agent_record") as record:
            code, output = self._run(["pin_promotion_identity.py"])
        self.assertEqual(code, 0)
        self.assertIn("DRY RUN", output)
        self.assertEqual(len(manifests), 1)
        self.assertNotIn("identity_pin", manifests[0])
        record.assert_not_called()

    def test_apply_is_append_only_and_idempotent(self):
        canon = identity.canonical_triplet()
        historical_pin = {
            "pinned_at": "old",
            "contract": dict(identity._member_identity(canon["contract"])),
            "evaluator": dict(identity._member_identity(canon["evaluator"]), version="w4.06+advisory"),
            "law": dict(identity._member_identity(canon["law"]), version="w3.06+advisory"),
        }
        historical = {"batch_id": "hist", "identity_pin": historical_pin}
        fresh = {"batch_id": "fresh"}
        manifests = [historical, fresh]
        saved = []
        records = []
        with patch.object(identity, "load_manifests", return_value=manifests), \
                patch.object(identity, "save_manifest", side_effect=lambda bid, m: saved.append((bid, m))), \
                patch.object(identity, "agent_record", side_effect=lambda title, body, tags: records.append((title, body, tags))), \
                patch.object(identity, "now_iso", return_value="2026-12-20T00:00:00+00:00"):
            code, output = self._run(["pin_promotion_identity.py", "--apply"])
        self.assertEqual(code, 0)
        self.assertIn("applied: 1 manifest(s) pinned", output)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0][0], "fresh")
        self.assertEqual(historical["identity_pin"], historical_pin)
        self.assertEqual(fresh["identity_pin"]["evaluator"], identity._member_identity(canon["evaluator"]))
        self.assertEqual(fresh["identity_pin"]["law"], identity._member_identity(canon["law"]))
        self.assertEqual(len(records), 1)
        self.assertIn("to:dba", records[0][2])

        saved.clear()
        with patch.object(identity, "load_manifests", return_value=manifests), \
                patch.object(identity, "save_manifest", side_effect=lambda bid, m: saved.append((bid, m))), \
                patch.object(identity, "agent_record"):
            code, output = self._run(["pin_promotion_identity.py", "--apply"])
        self.assertEqual(code, 0)
        self.assertIn("applied: 0 manifest(s) pinned", output)
        self.assertEqual(saved, [])

    def test_missing_source_returns_two(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(identity, "NEXUS_ROOT", temp), \
                patch.object(identity, "load_manifests", return_value=[]):
            code, output = self._run(["pin_promotion_identity.py"])
        self.assertEqual(code, 2)
        self.assertIn("ERROR:", output)


if __name__ == "__main__":
    unittest.main()
