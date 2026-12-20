"""Offline regression tests for choice eligibility and the ST.03 ballot."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import promotion_cards as cards
import reemit_cards
import stage1_shortlist as first
import stage3_execute as execute
from promotion_common import candidate_set_identity

CID = "2161c6da-d687-42e3-8bab-5a37ab7ef8ae"
ROW = {"id": CID, "title": "Example", "compilation_readiness": 0.7}


def response(questions):
    return 200, {"id": CID, "open_questions": questions}


class Eligibility(unittest.TestCase):
    def test_standard_map_requires_resolved_subsystem_and_never_approves(self):
        systems = [{"id": "a", "name": "Real", "subsystems": [{"id": "b", "name": "Valid"}]}]
        for name, expected in [("Missing", None), ("Valid", "b")]:
            row = dict(ROW)
            manifest = {"thread_id": "standard", "candidates": [row]}
            comment = {"id": "c", "author": {"name": "operator"},
                       "body": f"MAP 2161c6da -> Real :: {name}"}
            with self.subTest(name=name), patch.object(execute, "thread_comments", return_value=[comment]):
                self.assertFalse(execute.parse_verdicts(manifest, systems)[0])
                self.assertEqual(row.get("subsystemId"), expected)

    def test_shared_choices_and_counts(self):
        for raw, expected in [([], 0), ("[]", 0), (["q"], 1), ('["a","b"]', 2),
                              (None, None), ("", None), ("bad", None), ({}, None)]:
            with self.subTest(raw=raw), patch.object(cards, "get", return_value=response(raw)):
                self.assertEqual(cards.open_question_count(CID), expected)
                text = first.render_decision_cards([ROW])
                self.assertEqual(text, reemit_cards.render_manifest_cards(
                    {"candidates": [dict(ROW, promoted=False)]}))
                self.assertEqual(": Sandbox" in text, expected == 0)
                self.assertNotIn(": Requirement", text)
                self.assertNotIn("Approve as mapped", text)
                self.assertIn(": Strike", text)
                self.assertIn("Other for 2161c6da", text)

    def test_id_bound_requirement(self):
        with patch.object(cards, "get", return_value=response(["q"])):
            row = dict(ROW, system_name="A", subsystem_name="B", mapped_confirmed=True)
            self.assertNotIn(": Requirement", cards.render_card(row))
            for key in ("system_id", "systemId"):
                text = cards.render_card(dict(row, **{key: "abc"}))
                self.assertIn(": Requirement", text)
                self.assertNotIn(": Sandbox", text)

    def test_missing_evidence_cannot_enable_or_scaffold(self):
        for reply in [(503, {}), (200, None), (200, {"id": CID}),
                      (200, {"id": "other", "open_questions": []}), response(["new"])]:
            with self.subTest(reply=reply), tempfile.TemporaryDirectory() as temp, \
                    patch.object(cards, "get", return_value=reply), \
                    patch.object(execute, "SANDBOX_ROOT", Path(temp)):
                self.assertNotIn(": Sandbox", cards.render_card(ROW))
                self.assertEqual(execute.scaffold_sandbox(ROW)[0], "failed")
                self.assertFalse(list(Path(temp).iterdir()))

    def test_recheck_at_execution(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(execute, "SANDBOX_ROOT", Path(temp)), \
                patch.object(cards, "get", side_effect=[response([]), response(["new"]), response([])]):
            self.assertIn(": Sandbox", cards.render_card(ROW))
            self.assertEqual(execute.scaffold_sandbox(ROW)[0], "failed")
            self.assertFalse(list(Path(temp).iterdir()))
            self.assertEqual(execute.scaffold_sandbox(ROW)[0], "sandboxed")

    def test_do_not_render_superseded_or_terminal(self):
        self.assertEqual(reemit_cards.render_manifest_cards(
            {"candidates": [ROW], "superseded_by": "other"}), "")
        self.assertEqual(cards.render_decision_cards(
            [dict(ROW, promoted=True), dict(ROW, struck=True)]), "")


class Reemission(unittest.TestCase):
    def test_only_successful_open_batch_is_saved(self):
        row = dict(ROW, proposed_target="Pending :: Mapping")
        active = {"batch_id": "new", "thread_id": "active", "candidates": [row]}
        old = dict(active, batch_id="old", superseded_by="new")
        batches = [old, dict(active, executed=True), dict(active, reemitted=True), active]
        with patch.object(reemit_cards, "load_manifests", return_value=batches), \
                patch.object(reemit_cards, "get", return_value=(200, {})), \
                patch.object(cards, "get", return_value=response(["unresolved"])), \
                patch.object(reemit_cards, "forum_comment", side_effect=[(503, {}), (201, {})]) as post, \
                patch.object(reemit_cards, "save_manifest") as save, \
                patch.object(reemit_cards, "agent_record") as record:
            reemit_cards.main()
            save.assert_not_called()
            record.assert_not_called()
            self.assertNotIn("reemitted", active)
            reemit_cards.main()
            reemit_cards.main()  # Already re-emitted, no further post.
            self.assertEqual(post.call_count, 2)
            thread, body = post.call_args.args
            self.assertEqual(thread, "active")
            self.assertIn("suggested: Pending :: Mapping", body)
            self.assertNotIn("2161c6da: Requirement", body)
            self.assertNotIn("2161c6da: Sandbox", body)
            self.assertTrue(active["reemitted"])
            save.assert_called_once_with("new", active)
            record.assert_called_once()


class Ballot(unittest.TestCase):
    def setUp(self):
        self.manifest = {"thread_id": execute.ST03_THREAD, "batch_id": execute.ST03_BATCH,
                         "candidates": [dict(ROW)]}
        pin = patch.object(execute, "ST03_SET", candidate_set_identity([ROW]))
        pin.start()
        self.addCleanup(pin.stop)

    def test_pin_and_duplicate(self):
        self.assertEqual(execute.ballot_policy(self.manifest), "operator-only")
        for key, value in [("batch_id", "old"), ("thread_id", "other"),
                           ("superseded_by", "active"), ("candidates", []),
                           ("executed", True), ("set_identity", "stale")]:
            with self.subTest(key=key), patch.object(execute, "thread_comments") as reader:
                self.assertEqual(execute.parse_verdicts(dict(self.manifest, **{key: value}), []), ([], []))
                reader.assert_not_called()

    def select(self, choice, author="operator", model=None, systems=()):
        comment = {"id": "c", "author": {"name": author}, "model": model,
                   "body": "**Agreed selection:**\n- (x) " + choice}
        with patch.object(execute, "thread_comments", return_value=[comment]):
            return execute.parse_verdicts(self.manifest, systems)[0]

    def test_operator_only(self):
        choice = "2161c6da: Sandbox"
        self.assertFalse(self.select(choice, author="planner"))
        self.assertFalse(self.select(choice, model="some-agent"))
        self.assertFalse(self.select("2161c6da: Approve as mapped"))
        self.assertEqual(self.select(choice)[0]["approved_by"], "operator")

    def test_auto_flag_cannot_bypass_ballot(self):
        stale = dict(self.manifest, thread_id="other")
        with patch.object(execute, "gate_guard_check", return_value=(True, "")), \
                patch.object(execute, "load_manifests", return_value=[stale, self.manifest]), \
                patch.object(execute, "fetch_systems", return_value=[]), \
                patch.object(execute, "thread_comments", return_value=[]) as reader, \
                patch.object(execute, "save_manifest"), \
                patch.object(execute, "evaluate_candidate_ready") as auto, \
                patch("sys.argv", ["stage3_execute", "--allow-auto"]):
            execute.main()
            auto.assert_not_called()
            reader.assert_called_once_with(execute.ST03_THREAD)

    def test_exact_remap(self):
        choice = 'Other for 2161c6da — remap as "Real :: Missing"'
        systems = [{"id": "a", "name": "Real", "subsystems": [{"id": "b", "name": "Valid"}]}]
        self.assertFalse(self.select(choice, systems=systems))
        self.assertEqual(self.select(choice.replace("Missing", "Valid"), systems=systems)[0]["subsystemId"], "b")

    def test_no_cross_card_target(self):
        decisions = execute.parse_card_reply(
            '**Agreed selection:**\n- (x) Other for 2161c6da\n'
            '- (x) Other for 923be208 — remap as "Real :: Valid"')
        self.assertEqual(decisions, {"923be208": ("remap", "Real :: Valid")})


if __name__ == "__main__":
    unittest.main()
