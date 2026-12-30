import hashlib
import sys
import types
import unittest
import inspect
from unittest.mock import MagicMock, patch

# Keep these tests hermetic on developer machines without the optional DB
# driver; production imports the real package.
if "psycopg2" not in sys.modules:
    psycopg2 = types.ModuleType("psycopg2")
    psycopg2.connect = MagicMock()
    extras = types.ModuleType("psycopg2.extras")
    extras.RealDictCursor = object
    extras.Json = lambda value: value
    psycopg2.extras = extras
    sys.modules["psycopg2"] = psycopg2
    sys.modules["psycopg2.extras"] = extras

from epistemologist import db, extractor
from epistemologist.grounding import (
    build_brainfood_slice, canonical_slice_fingerprint, source_text_sha256,
    validate_brainfood_slice, verify_quote_in_source,
)


class GroundingTests(unittest.TestCase):
    def test_quote_verification(self):
        source = "Alpha\n  beta; gamma"
        exact = verify_quote_in_source("Alpha\n  beta", source)
        self.assertEqual(exact["match_kind"], "exact")
        self.assertTrue(exact["grounded"])
        normalized = verify_quote_in_source("Alpha beta", source)
        self.assertEqual(normalized["match_kind"], "normalized")
        self.assertFalse(verify_quote_in_source("invented", source)["grounded"])
        self.assertFalse(verify_quote_in_source(" \t\n", source)["grounded"])
        self.assertEqual(normalized["source_hash"], source_text_sha256(source))

    def test_slice_bounds_fingerprint_and_verified_time(self):
        result = build_brainfood_slice(
            slice_version=1, status="recorded", recorded_at="2026-12-29T00:00:00Z",
            source_refs=[{"authority": "a", "namespace": "n", "record_id": "r"}],
            vocabulary_version="1.0.0",
            verified_source_timestamps=["2026-12-28T00:00:00Z", "2026-12-27T00:00:00Z"],
        )
        self.assertEqual(result["valid_from"], "2026-12-27T00:00:00Z")
        self.assertEqual(result["fingerprint"], canonical_slice_fingerprint(result))
        self.assertEqual(validate_brainfood_slice(result), [])
        unknown = build_brainfood_slice(
            slice_version=1, status="draft", recorded_at="2026-12-29T00:00:00Z",
            source_refs=[], vocabulary_version="1.0.0")
        self.assertIsNone(unknown["valid_from"])
        self.assertEqual(validate_brainfood_slice(unknown), [])

    def test_slice_rejects_excess_refs_and_content(self):
        with self.assertRaises(ValueError):
            build_brainfood_slice(
                slice_version=1, status="draft", recorded_at="2026-12-29T00:00:00Z",
                source_refs=[{"authority": "a", "namespace": "n", "record_id": str(i)} for i in range(65)],
                vocabulary_version="1.0.0")

    @patch.object(extractor.db, "create_concept_relationship")
    def test_persist_refuses_missing_and_ungrounded_quotes(self, create_rel):
        extracted = {"relationships": [{"from_concept": "A", "to_concept": "B", "type": "supports", "confidence": .8}]}
        result = extractor._persist_extraction(extracted, "obs", [], [{"name": "supports"}], "ev", source_text="source")
        self.assertEqual(result["relationships"], 0)
        create_rel.assert_not_called()

    @patch.object(extractor.db, "link_evidence_to_statement")
    @patch.object(extractor.db, "create_evidence_item", return_value={"id": "e"})
    @patch.object(extractor.db, "create_concept_relationship", return_value={"id": "r"})
    @patch.object(extractor.db, "create_concept", side_effect=lambda name, description, is_proposal=False: {"id": name})
    def test_persistes_grounded_quote_with_source_hash(self, create_concept, create_rel, create_ev, link):
        source = "A relates to B."
        extracted = {"relationships": [{"from_concept": "A", "to_concept": "B", "type": "supports", "confidence": .8, "evidence_excerpt": "A relates to B."}]}
        fake_prop = MagicMock()
        fake_prop.__enter__.return_value = (MagicMock(), MagicMock())
        with patch.object(extractor.db, "proposition_transaction", return_value=fake_prop), patch.object(extractor.db, "mint_proposition", return_value={"id": "p"}), patch.object(extractor.db, "frame_proposition_for_backend"), patch.object(extractor.db, "link_evidence_to_proposition"):
            extractor._persist_extraction(extracted, "obs", [], [{"name": "supports"}], "ev", source_text=source)
        self.assertEqual(create_ev.call_args.kwargs["source_hash"], source_text_sha256(source))
        self.assertNotIn("--[", create_ev.call_args.kwargs["excerpt"])

    def test_db_contracts(self):
        source = inspect.getsource(db.create_concept)
        self.assertIn("COALESCE(NULLIF(resolution.concept.description, ''), EXCLUDED.description)", source)
        with patch.object(db, "_connect") as connect:
            cur = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cur.fetchall.return_value = []
            db.fetch_source_observations(asset_kinds=("transcript",))
            self.assertEqual(cur.execute.call_args.args[1][0], ["transcript"])


if __name__ == "__main__":
    unittest.main()
