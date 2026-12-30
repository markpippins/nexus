#!/usr/bin/env python3
"""Tests for bin/import_openai_export.py (official sharded ChatGPT export)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "bin"))

import import_openai_export as importer  # noqa: E402


def _msg(role: str, content_type: str, parts: list | None = None, **extra) -> dict:
    content = {"content_type": content_type}
    if parts is not None:
        content["parts"] = parts
    content.update(extra)
    return {"author": {"role": role}, "create_time": 1700000000.0, "content": content}


def _conversation(cid: str, title: str, turns: list[dict], *, branch: bool = False) -> dict:
    mapping: dict[str, dict] = {}
    parent = None
    for i, msg in enumerate(turns):
        node_id = f"n{i}"
        mapping[node_id] = {"id": node_id, "parent": parent, "message": msg}
        parent = node_id
    current = parent
    if branch:
        mapping["alt"] = {
            "id": "alt",
            "parent": parent,
            "message": _msg("assistant", "text", ["wrong branch"]),
        }
    return {
        "title": title,
        "conversation_id": cid,
        "id": cid,
        "create_time": 1700000000.0,
        "update_time": 1700000100.0,
        "current_node": current,
        "mapping": mapping,
    }


def _write_export(root: Path, conversations: list[dict], *, shard_count: int = 1) -> Path:
    conv = root / "Conversations"
    conv.mkdir(parents=True)
    shards = []
    for i in range(shard_count):
        name = f"conversations-{i:03d}.json"
        shards.append(name)
        chunk = conversations[i::shard_count] if shard_count > 1 else conversations
        (conv / name).write_text(json.dumps(chunk), encoding="utf-8")
    (conv / "export_manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "logical_files": {
                    "conversations.json": {"files": shards, "sharded": shard_count > 1}
                },
            }
        ),
        encoding="utf-8",
    )
    return root


class TestOfficialExportParsing(unittest.TestCase):
    def test_reads_manifest_shards_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_export(
                Path(tmp),
                [
                    _conversation("c1", "First", [_msg("user", "text", ["hello"])]),
                    _conversation("c2", "Second", [_msg("user", "text", ["world"])]),
                ],
                shard_count=2,
            )
            rows = list(importer.iter_conversations(str(root)))
            self.assertEqual([c["conversation_id"] for _, c in rows], ["c1", "c2"])
            self.assertEqual([s for s, _ in rows], ["conversations-000.json", "conversations-001.json"])

    def test_parse_follows_active_branch_and_extracts_multimodal(self):
        turns = [
            _msg("user", "text", ["question"]),
            _msg("assistant", "thoughts", thoughts=[{"summary": "hidden"}]),
            _msg("assistant", "reasoning_recap", content="Worked for 1s"),
            _msg(
                "assistant",
                "text",
                ["answer"],
            ),
            _msg(
                "user",
                "multimodal_text",
                [
                    {"content_type": "audio_transcription", "text": "spoken words"},
                    {"content_type": "image_asset_pointer", "asset_pointer": "sediment://abc"},
                ],
            ),
        ]
        conv = _conversation("c1", "Branch Test", turns, branch=True)
        doc = importer.parse_conversation(conv, "conversations-000.json")
        self.assertEqual([t["role"] for t in doc["turns"]], ["user", "assistant", "user"])
        self.assertEqual(doc["turns"][0]["content_md"], "question")
        self.assertEqual(doc["turns"][1]["content_md"], "answer")
        self.assertIn("spoken words", doc["turns"][2]["content_md"])
        self.assertIn("[Image: sediment://abc]", doc["turns"][2]["content_md"])
        self.assertEqual(doc["metadata"]["conversation_id"], "c1")

    def test_build_harvest_payload_matches_absorb_shape(self):
        with tempfile.TemporaryDirectory() as tmp:
            conv = _conversation(
                "c1",
                "Shape Test",
                [
                    _msg("user", "text", ["design the importer"]),
                    _msg("assistant", "text", ["Here is the design. In summary, three stages."]),
                ],
            )
            doc = importer.parse_conversation(conv, "conversations-000.json")
            payload, dock = importer.build_harvest_payload(doc, "conversations-000.json", Path(tmp))
            self.assertEqual(payload["model"], "absorb/openai-export-json")
            self.assertEqual(payload["sourceFilename"], "Shape Test")
            self.assertTrue(payload["sourcePath"].endswith("conversations-000.json#c1"))
            self.assertEqual(payload["metadata"]["conversation_id"], "c1")
            self.assertEqual(dock["turn_count"], 2)
            self.assertEqual(dock["metadata"]["absorb_profile_id"], "openai-export-json")
            self.assertIn("## User", payload["sourceText"])
            self.assertEqual(len(payload["sourceHash"]), 64)
            self.assertIn("pivot_from_title", dock["discourse_units"][0]["provenance"])

    def test_injectable_absorb_and_segment_set_writers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_export(
                Path(tmp),
                [_conversation("writer-id", "Writer Test", [
                    _msg("user", "text", ["original topic"]),
                    _msg("assistant", "text", ["answer"]),
                    _msg("user", "text", ["switch to recipes"]),
                ])],
            )
            apis = FakeApis(existing_harvests=[], existing_threads=[])
            absorbs = []
            sets = []
            with mock.patch.object(importer, "_get_json", apis.get), \
                 mock.patch.object(importer, "_post_json", apis.post), \
                 mock.patch.object(importer, "_delete_url", apis.delete):
                summary = importer.import_openai_export(
                    str(root), apply=True, absorb_writer=lambda doc, payload, dock: absorbs.append(
                        (doc, payload, dock)
                    ), segment_set_writer=sets.append,
                )
            self.assertEqual(summary["imported"], 1)
            self.assertEqual(len(absorbs), 1)
            self.assertGreaterEqual(len(sets), 1)
            self.assertEqual(sets[0]["members"], [])
            self.assertEqual(sets[0]["metadata"]["conversation_id"], "writer-id")
            self.assertIn("pivot_from_title", sets[0]["metadata"])
            self.assertIn("title_overlap", sets[0]["metadata"])
            self.assertIn("turn_range", sets[0]["metadata"])


class FakeApis:
    """In-memory fake for the two HTTP services used by the importer."""

    def __init__(self, existing_harvests: list[dict], existing_threads: list[dict]):
        self.harvests = list(existing_harvests)
        self.threads = list(existing_threads)
        self.comments: dict[str, list[dict]] = {}
        self.calls: list[tuple[str, str]] = []
        self.next_id = 1
        self.fail_comment = False

    def _id(self, prefix: str) -> str:
        value = f"{prefix}-{self.next_id}"
        self.next_id += 1
        return value

    def get(self, url: str, timeout: int = 60):
        self.calls.append(("GET", url))
        if url.endswith("/forums/by-slug/transcripts"):
            return {"id": "forum-1", "slug": "transcripts", "name": "Transcripts"}
        if url.endswith("/users"):
            return [{"id": "user-1", "name": "engineer-ii"}]
        if "/harvests?" in url:
            return {"items": self.harvests, "total": len(self.harvests)}
        if "/forums/transcripts/threads?" in url:
            return {"items": self.threads, "total": len(self.threads)}
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url: str, payload: dict, timeout: int = 60):
        self.calls.append(("POST", url))
        if url.endswith("/forums/transcripts/threads"):
            tid = self._id("thread")
            self.threads.append({"id": tid, "title": payload["title"]})
            self.comments[tid] = []
            return {"id": tid}
        if url.endswith("/comments"):
            tid = url.split("/threads/")[1].split("/comments")[0]
            if self.fail_comment:
                raise importer.ExportImportError("comment failed")
            self.comments[tid].append(payload)
            return {"id": self._id("comment")}
        if url.endswith("/harvests"):
            hid = self._id("harvest")
            self.harvests.append(
                {
                    "id": hid,
                    "sourceFilename": payload["sourceFilename"],
                    "metadata": payload["metadata"],
                }
            )
            return {"id": hid}
        raise AssertionError(f"unexpected POST {url}")

    def delete(self, url: str, timeout: int = 30) -> bool:
        self.calls.append(("DELETE", url))
        if "/forums/threads/" in url:
            tid = url.rsplit("/", 1)[-1]
            self.threads = [t for t in self.threads if t.get("id") != tid]
            return True
        if "/harvests/" in url:
            hid = url.rsplit("/", 1)[-1]
            self.harvests = [h for h in self.harvests if h.get("id") != hid]
            return True
        return False


class TestImportDedupeAndWrite(unittest.TestCase):
    def test_dry_run_skips_overlap_by_id_and_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_export(
                Path(tmp),
                [
                    _conversation("existing-id", "Existing by ID", [_msg("user", "text", ["a"])]),
                    _conversation("existing-title", "Existing by Title", [_msg("user", "text", ["b"])]),
                    _conversation("new-id", "Fresh Conversation", [_msg("user", "text", ["c"])]),
                ],
            )
            apis = FakeApis(
                existing_harvests=[{"id": "h1", "metadata": {"conversation_id": "existing-id"}}],
                existing_threads=[{"id": "t1", "title": "Existing by Title"}],
            )
            with mock.patch.object(importer, "_get_json", apis.get), \
                 mock.patch.object(importer, "_post_json", apis.post), \
                 mock.patch.object(importer, "_delete_url", apis.delete):
                summary = importer.import_openai_export(
                    str(root), apply=False, verbose=False
                )
            self.assertEqual(summary["total"], 3)
            self.assertEqual(summary["already_ingested"], 1)
            self.assertEqual(summary["existing_thread_title"], 1)
            self.assertEqual(summary["candidates"], 1)
            self.assertEqual(summary["would_import"], 1)
            self.assertEqual(summary["imported"], 0)
            self.assertFalse(any(m == "POST" for m, _ in apis.calls))

    def test_apply_writes_thread_comments_and_harvest_then_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_export(
                Path(tmp),
                [
                    _conversation(
                        "new-id",
                        "Fresh Conversation",
                        [
                            _msg("user", "text", ["hello"]),
                            _msg("assistant", "text", ["hi"]),
                        ],
                    )
                ],
            )
            apis = FakeApis(existing_harvests=[], existing_threads=[])
            with mock.patch.object(importer, "_get_json", apis.get), \
                 mock.patch.object(importer, "_post_json", apis.post), \
                 mock.patch.object(importer, "_delete_url", apis.delete):
                first = importer.import_openai_export(str(root), apply=True)
                second = importer.import_openai_export(str(root), apply=True)

            self.assertEqual(first["imported"], 1)
            self.assertEqual(first["comments"], 2)
            self.assertEqual(first["errors"], 0)
            self.assertEqual(len(apis.harvests), 1)
            self.assertEqual(len(apis.threads), 1)
            self.assertEqual(apis.harvests[0]["metadata"]["conversation_id"], "new-id")
            self.assertEqual(len(apis.comments[apis.threads[0]["id"]]), 2)

            self.assertEqual(second["already_ingested"], 1)
            self.assertEqual(second["imported"], 0)
            self.assertEqual(len(apis.harvests), 1)
            self.assertEqual(len(apis.threads), 1)

    def test_apply_rolls_back_thread_and_harvest_on_comment_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _write_export(
                Path(tmp),
                [
                    _conversation(
                        "bad-id",
                        "Failing Conversation",
                        [_msg("user", "text", ["hello"])],
                    )
                ],
            )
            apis = FakeApis(existing_harvests=[], existing_threads=[])
            apis.fail_comment = True
            with mock.patch.object(importer, "_get_json", apis.get), \
                 mock.patch.object(importer, "_post_json", apis.post), \
                 mock.patch.object(importer, "_delete_url", apis.delete):
                summary = importer.import_openai_export(str(root), apply=True)
            self.assertEqual(summary["errors"], 1)
            self.assertEqual(summary["imported"], 0)
            self.assertEqual(apis.threads, [])
            self.assertEqual(apis.harvests, [])


if __name__ == "__main__":
    unittest.main()
