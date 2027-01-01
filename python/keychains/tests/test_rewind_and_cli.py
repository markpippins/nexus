"""Tests for D6 agent_records_rewind and python/keychains CLI."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

from keychains import (
    AgentRecord,
    MemoryKeychainStore,
    agent_records_rewind,
    agent_records_snapshot,
)
from keychains.cli import main as cli_main


def _rec(rid: str, title: str, created: str, rtype: str = "report", tags: list[str] | None = None) -> AgentRecord:
    return AgentRecord.from_row(
        {
            "id": rid,
            "record_type": rtype,
            "role": "planner",
            "title": title,
            "content": f"body for {rid}",
            "tags": tags or [],
            "created_at": created,
        }
    )


class KeychainsRewindAndCliTests(unittest.TestCase):
    def test_rewind_replays_base_and_deltas_accurately(self):
        store = MemoryKeychainStore()
        r1 = _rec("11111111-1111-1111-1111-111111111111", "Record A", "2027-01-01T00:00:00Z")
        r2 = _rec("22222222-2222-2222-2222-222222222222", "Record B", "2027-01-01T00:01:00Z")
        r3 = _rec("33333333-3333-3333-3333-333333333333", "Record C", "2027-01-01T00:02:00Z")

        s1 = agent_records_snapshot([r1, r2], store, base_interval=50, now=datetime(2027, 1, 1, 0, 1, tzinfo=timezone.utc))
        s2 = agent_records_snapshot([r1, r2, r3], store, base_interval=50, now=datetime(2027, 1, 1, 0, 2, tzinfo=timezone.utc))
        s3 = agent_records_snapshot([r1, r3], store, base_interval=50, now=datetime(2027, 1, 1, 0, 3, tzinfo=timezone.utc))

        v1 = int(s1["version"])
        v2 = int(s2["version"])
        v3 = int(s3["version"])

        rw1 = agent_records_rewind(store, version=v1)
        self.assertEqual(rw1["deltasApplied"], 0)
        self.assertEqual(rw1["entryCount"], 2)

        rw2 = agent_records_rewind(store, version=v2)
        self.assertEqual(rw2["deltasApplied"], 1)
        self.assertEqual(rw2["entryCount"], 3)

        rw3 = agent_records_rewind(store, version=v3)
        self.assertEqual(rw3["deltasApplied"], 2)
        self.assertEqual(rw3["entryCount"], 2)
        ids_v3 = {item["record_id"] for items in rw3["stateVector"].values() for item in items}
        self.assertEqual(ids_v3, {r1.id, r3.id})

        with self.assertRaises(ValueError):
            agent_records_rewind(store, version=9999)

    def test_cli_dry_run_and_rewind(self):
        rows = [
            {
                "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                "record_type": "report",
                "role": "planner",
                "title": "CLI Test Record",
                "content": "hello",
                "tags": ["role:planner"],
                "created_at": "2027-01-01T10:00:00Z",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "records.json"
            p.write_text(json.dumps(rows), encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--input", str(p), "--dry-run", "--rewind", "1"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["dryRun"])
            self.assertEqual(payload["status"]["entryCount"], 1)
            self.assertEqual(payload["rewind"]["version"], 1)
            self.assertEqual(payload["rewind"]["entryCount"], 1)


if __name__ == "__main__":
    unittest.main()
