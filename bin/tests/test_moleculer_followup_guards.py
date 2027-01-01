"""Guards for the moleculer post-wave-1 follow-ups (items 3, 5, 6, 7).

Checks:
  * CI matrix covers every twin with a jest `npm test` script (including
    search; nexus-broker covered by its own broker job).
  * Every canary row in moleculer/ports.yaml has a cutover-preconditions entry
    with owned exclusions, and standard preconditions are present.
  * Every twin's services/dispatch.ts matches moleculer/shared/dispatch.ts.
  * Follow-up docs exist and are linked from moleculer/README.md.
  * Copied CodeQL backfill ledger entries with evidence are marked backfilled.
"""
from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys
import unittest

import yaml

REPO = pathlib.Path(__file__).resolve().parent.parent.parent
MOL = REPO / "moleculer"


def _canary_names() -> list[str]:
    data = yaml.safe_load((MOL / "ports.yaml").read_text())
    return [row["name"] for row in data.get("canary", [])]


class TestCiTwinMatrix(unittest.TestCase):
    def test_matrix_covers_all_jest_twins(self):
        workflow = (REPO / ".github" / "workflows" / "broker-e2e.yml").read_text()
        section = workflow.split("moleculer-twins:", 1)[1]
        match = re.search(r"service:\s*\[([^\]]+)\]", section)
        self.assertIsNotNone(match, "moleculer-twins service matrix not found")
        matrix = {s.strip() for s in match.group(1).split(",") if s.strip()}
        expected = set()
        for pkg in MOL.glob("*/package.json"):
            name = pkg.parent.name
            try:
                test = json.loads(pkg.read_text()).get("scripts", {}).get("test", "")
            except json.JSONDecodeError:
                continue
            if "jest" in test and name not in {"nexus-broker"}:
                expected.add(name)
        self.assertEqual(matrix, expected)
        self.assertIn("search", matrix, "search suite is green and must run in the matrix")
        self.assertNotIn("nexus-broker", matrix, "nexus-broker is covered by the broker-e2e job")

    def test_workflow_paths_trigger_on_any_moleculer_change(self):
        text = (REPO / ".github" / "workflows" / "broker-e2e.yml").read_text()
        on_block = text.split("on:", 1)[1].split("workflow_dispatch:", 1)[0]
        self.assertIn("'moleculer/**'", on_block)


class TestCutoverPreconditions(unittest.TestCase):
    def test_every_canary_twin_has_owned_entry(self):
        data = yaml.safe_load((MOL / "cutover-preconditions.yaml").read_text())
        required_ids = {
            "binding-cutover-decision",
            "fresh-tester-attestation",
            "canary-rediff-at-main",
            "db-promotion-gate",
            "rollback-rehearsal",
            "background-subsystem-owner",
        }
        ids = {p["id"] for p in data["standard_preconditions"]}
        self.assertTrue(required_ids <= ids, f"missing standard preconditions: {required_ids - ids}")
        for p in data["standard_preconditions"]:
            self.assertTrue(p.get("owner") and p.get("description"), p)

        entries = data["twins"]
        names = {e["name"] for e in entries}
        self.assertEqual(len(entries), len(names), "duplicate twin entries")
        self.assertEqual(names, set(_canary_names()))
        for e in entries:
            self.assertTrue(e.get("incumbent"), e)
            self.assertIn(e.get("state"), {"canary-only", "cutover-planned", "cutover-in-progress", "cutover"})
            self.assertTrue(str(e.get("notes", "")).strip(), e)
            for item in e.get("excluded", []):
                self.assertTrue(str(item.get("item", "")).strip(), e)
                self.assertTrue(str(item.get("owner", "")).strip(), e)


class TestSharedDispatchHelper(unittest.TestCase):
    def test_all_dispatch_copies_match_canonical(self):
        r = subprocess.run(
            [sys.executable, str(MOL / "tools" / "sync_dispatch_express.py"), "--check"],
            capture_output=True,
            text=True,
            cwd=REPO,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK:", r.stdout)

    def test_sync_tool_detects_drift_in_temp_tree(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td) / "moleculer"
            (root / "shared").mkdir(parents=True)
            (root / "demo" / "services").mkdir(parents=True)
            (root / "shared" / "dispatch.ts").write_text("canonical\n")
            (root / "demo" / "services" / "dispatch.ts").write_text("old\n")
            r = subprocess.run(
                [sys.executable, str(MOL / "tools" / "sync_dispatch_express.py"), "--check", "--root", str(root)],
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 1)
            r2 = subprocess.run(
                [sys.executable, str(MOL / "tools" / "sync_dispatch_express.py"), "--write", "--root", str(root)],
                capture_output=True, text=True,
            )
            self.assertEqual(r2.returncode, 0)
            self.assertEqual((root / "demo" / "services" / "dispatch.ts").read_text(), "canonical\n")


class TestFollowupDocsAndLedgers(unittest.TestCase):
    def test_docs_exist_and_are_linked(self):
        readme = (MOL / "README.md").read_text()
        for rel in [
            "CUTOVER-WRITES.md",
            "CUTOVER-PRECONDITIONS.md",
            "INCUMBENT-RETIREMENT.md",
            "NEXT-WAVE.md",
            "CANARY-MONITOR.md",
            "shared/dispatch.ts",
            "tools/systemd/moleculer-canary-monitor.service",
            "tools/systemd/moleculer-canary-monitor.timer",
            "benchmarks/2026-12-17-peb-kernel.md",
        ]:
            self.assertTrue((MOL / rel).is_file(), f"missing {rel}")
            if rel.endswith(".md") and rel != "benchmarks/2026-12-17-peb-kernel.md":
                self.assertIn(rel, readme, f"{rel} not linked from moleculer/README.md")

    def test_followup_table_covers_all_items_and_deferred_ruling(self):
        readme = (MOL / "README.md").read_text()
        table = readme.split("## Follow-up tooling and docs", 1)[1].split("## Contract coverage", 1)[0]
        for number in range(2, 12):
            self.assertIn(f"follow-up {number})", table.lower(), f"README follow-up table missing follow-up {number}")
        self.assertIn("Mesh/registry app", table)
        self.assertIn("retirement execution deferred", table.lower())
        self.assertIn("42da3426-2d83-433d-a0ba-b8f598c3cd1f", table)

        recommendation = (MOL / "MESH-REGISTRY-RECOMMENDATION.md").read_text()
        status = recommendation.split("## Follow-up status", 1)[1].split("## Requested rulings", 1)[0]
        for number in range(2, 12):
            self.assertIn(f"| Follow-up {number} |", status, f"recommendation follow-up status missing follow-up {number}")
        self.assertIn("| Follow-up 10 |", status)
        self.assertIn("deferred", status.lower())
        self.assertIn("42da3426-2d83-433d-a0ba-b8f598c3cd1f", status)

    def test_voyager_heartbeat_exclusion_and_storage_profile(self):
        data = yaml.safe_load((MOL / "cutover-preconditions.yaml").read_text())
        voyager = next(e for e in data["twins"] if e["name"] == "voyager")
        excluded = voyager.get("excluded", [])
        self.assertTrue(
            any("heartbeat" in item.get("item", "").lower() and "114" in item.get("item", "") for item in excluded),
            f"voyager must exclude the incumbent registry heartbeat: {excluded}",
        )
        for item in excluded:
            self.assertTrue(item.get("owner"), item)
        profile = (MOL / "benchmarks" / "2027-01-01-voyager-storage-profile.md").read_text()
        for token in ("12 messages / 7,106 bytes", "46 B", "0 events to NATS or storage", "584 B"):
            self.assertIn(token, profile, f"storage profile missing measured figure: {token}")

    def test_codeql_ledger_backfills_recorded(self):
        entries = yaml.safe_load((MOL / "codeql-backfill-ledger.yaml").read_text())["entries"]
        by_service = {e["service"]: e for e in entries}
        for service in ("substance", "assembly", "nebula"):
            self.assertIn(service, by_service)
            self.assertEqual(by_service[service]["status"], "backfilled", service)
        self.assertIn("PR #708", by_service["substance"]["note"])
        self.assertIn("PR #694", by_service["assembly"]["note"])
        self.assertIn("d8e101cf3", by_service["nebula"]["note"])
        self.assertEqual(len(entries), len({(e["service"], e["rule_id"], e["incumbent_path"]) for e in entries}))

    def test_security_backfill_ledger_includes_backfilled_assembly_and_nebula(self):
        entries = yaml.safe_load((REPO / "tools" / "security" / "backfill-ledger.yaml").read_text())["entries"]
        by_service = {e["service"]: e for e in entries}
        self.assertEqual(by_service["typescript/assembly-srv"]["status"], "backfilled")
        self.assertEqual(by_service["typescript/nebula-srv"]["status"], "backfilled")
        self.assertEqual(by_service["typescript/substance-srv"]["status"], "backfilled")


if __name__ == "__main__":
    unittest.main()
