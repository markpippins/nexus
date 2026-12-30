#!/usr/bin/env python3
"""Hermetic static, DAG, and build-grammar verification for V248 service specs seed.

Pins all Plan #8261681 Slice 2A invariants without requiring a live PostgreSQL
connection:
  - Single balanced transaction (BEGIN; ... COMMIT;) with lock/statement timeouts
  - Fail-closed preflight covering deploy.*, terrain.*, and resolution.migration_ledger
  - CREATE OR REPLACE VIEW deploy.v_fleet_release_status preserves the exact V246
    column list, excludes RETIRED endpoints, and matches bare unit names
  - Self-registers ('sql', 'V248__deploy_service_specs_seed_and_view_fix') in
    resolution.migration_ledger and passes check-migration-ledger.py discovery
  - Parses every seeded deploy.service_specs row and runs:
      * plan_waves() from bin/nexus-reconcile-host.py (valid DAG, 4 waves, zero cycles)
      * parse_build_steps() from bin/nexus-reconcile-host.py (100% shell=False compliance)
  - Verifies Wave 0..3 membership, system-scope metadata, drain metadata, and
    contract probe structure
  - Verifies fleet-manifest.json and fleet-annotations.json structural consistency
    (no IP collisions across ACTIVE hosts)
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import sys
import unittest
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
V246_PATH = REPO_ROOT / "sql" / "V246__deploy_release_control_plane.sql"
V248_PATH = REPO_ROOT / "sql" / "V248__deploy_service_specs_seed_and_view_fix.sql"
CHECK_LEDGER_PATH = REPO_ROOT / "bin" / "check-migration-ledger.py"
RECONCILE_PATH = REPO_ROOT / "bin" / "nexus-reconcile-host.py"
FLEET_ANNOTATIONS = REPO_ROOT / "bin" / "config" / "fleet-annotations.json"
FLEET_MANIFEST = REPO_ROOT / "bin" / "config" / "fleet-manifest.json"


def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _extract_view_columns(sql_text: str) -> list[str]:
    """Extract projected column names/aliases from the final SELECT of v_fleet_release_status."""
    m = re.search(
        r"CREATE OR REPLACE VIEW deploy\.v_fleet_release_status AS([\s\S]*?);",
        sql_text,
    )
    assert m is not None, "v_fleet_release_status definition not found"
    view_body = m.group(1)
    # Final SELECT starts right after the last CTE's closing paren on its own line.
    tail = view_body.rsplit(")\nSELECT", 1)[1]
    select_list = tail.split("\nFROM topology", 1)[0]
    cols: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in select_list:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            cols.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        cols.append("".join(buf).strip())

    names: list[str] = []
    for expr in cols:
        as_match = re.search(r"\bAS\s+([a-z_][a-z0-9_]*)\s*$", expr, re.IGNORECASE)
        if as_match:
            names.append(as_match.group(1).lower())
        else:
            ident = expr.strip().split(".")[-1].strip()
            names.append(ident.lower())
    return names


def _split_sql_tuples(values_block: str) -> list[str]:
    """Split a SQL VALUES (...) block into top-level tuple bodies."""
    tuples: list[str] = []
    in_str = False
    depth = 0
    start: int | None = None
    i = 0
    n = len(values_block)
    while i < n:
        ch = values_block[i]
        if in_str:
            if ch == "'" and i + 1 < n and values_block[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_str = False
            i += 1
            continue
        if ch == "-" and i + 1 < n and values_block[i + 1] == "-":
            nl = values_block.find("\n", i)
            i = n if nl < 0 else nl + 1
            continue
        if ch == "'":
            in_str = True
            i += 1
            continue
        if ch == "(":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and start is not None:
                tuples.append(values_block[start:i])
                start = None
        i += 1
    return tuples


def _split_sql_fields(tuple_body: str) -> list[str]:
    """Split a single SQL tuple body into raw field expressions."""
    fields: list[str] = []
    in_str = False
    depth = 0
    buf: list[str] = []
    i = 0
    n = len(tuple_body)
    while i < n:
        ch = tuple_body[i]
        if in_str:
            buf.append(ch)
            if ch == "'" and i + 1 < n and tuple_body[i + 1] == "'":
                buf.append(tuple_body[i + 1])
                i += 2
                continue
            if ch == "'":
                in_str = False
            i += 1
            continue
        if ch == "'":
            in_str = True
            buf.append(ch)
            i += 1
            continue
        if ch in ("(", "["):
            depth += 1
            buf.append(ch)
        elif ch in (")", "]"):
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            fields.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        fields.append(tail)
    return fields


def _unquote_sql_str(expr: str) -> str:
    s = expr.strip()
    assert s.startswith("'") and s.endswith("'"), f"Expected SQL string literal: {expr!r}"
    return s[1:-1].replace("''", "'")


def _parse_sql_value(expr: str) -> Any:
    s = expr.strip()
    if s.upper() == "NULL":
        return None
    if s.lower() == "true":
        return True
    if s.lower() == "false":
        return False
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if s == "'{}'::text[]":
        return []
    if s.startswith("ARRAY[") and s.endswith("]"):
        inner = s[len("ARRAY[") : -1].strip()
        if not inner:
            return []
        return [_unquote_sql_str(item) for item in _split_sql_fields(inner)]
    if s.endswith("::jsonb"):
        raw = _unquote_sql_str(s[: -len("::jsonb")])
        return json.loads(raw)
    if s.startswith("'") and s.endswith("'"):
        return _unquote_sql_str(s)
    raise AssertionError(f"Unsupported SQL seed expression: {expr!r}")


def parse_seeded_service_specs(sql_text: str) -> list[dict[str, Any]]:
    """Parse every row from V248's INSERT INTO deploy.service_specs VALUES block."""
    m = re.search(
        r"INSERT INTO deploy\.service_specs\s*\(([\s\S]*?)\)\s*VALUES([\s\S]*?)ON CONFLICT\s*\(service_name\)\s*DO UPDATE",
        sql_text,
        re.IGNORECASE,
    )
    assert m is not None, "INSERT INTO deploy.service_specs ... ON CONFLICT block not found"
    columns = [c.strip().lower() for c in m.group(1).split(",") if c.strip()]
    expected_cols = [
        "service_name",
        "enabled",
        "build_command",
        "unit_name",
        "wave",
        "dependencies",
        "restart_policy",
        "health_url",
        "health_timeout_ms",
        "health_retries",
        "contract_probe",
        "drain_metadata",
        "metadata_json",
    ]
    assert columns == expected_cols, f"Unexpected column list: {columns}"

    rows: list[dict[str, Any]] = []
    for tup in _split_sql_tuples(m.group(2)):
        fields = _split_sql_fields(tup)
        assert len(fields) == len(columns), f"Tuple column count mismatch ({len(fields)} != {len(columns)}): {tup!r}"
        parsed = dict(zip(columns, (_parse_sql_value(f) for f in fields)))
        rows.append(
            {
                "serviceName": parsed["service_name"],
                "service": parsed["service_name"],
                "enabled": parsed["enabled"],
                "buildCommand": parsed["build_command"],
                "unitName": parsed["unit_name"],
                "wave": parsed["wave"],
                "dependencies": parsed["dependencies"],
                "restartPolicy": parsed["restart_policy"],
                "healthUrl": parsed["health_url"],
                "healthTimeoutMs": parsed["health_timeout_ms"],
                "healthRetries": parsed["health_retries"],
                "contractProbe": parsed["contract_probe"],
                "drainMetadata": parsed["drain_metadata"],
                "metadataJson": parsed["metadata_json"],
            }
        )
    return rows


class TestV248DeployServiceSpecs(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.v246_sql = V246_PATH.read_text(encoding="utf-8")
        cls.v248_sql = V248_PATH.read_text(encoding="utf-8")
        cls.ledger_mod = _load_module("check_migration_ledger_v248", CHECK_LEDGER_PATH)
        cls.reconcile_mod = _load_module("nexus_reconcile_host_v248", RECONCILE_PATH)
        cls.specs = parse_seeded_service_specs(cls.v248_sql)
        cls.by_name = {s["serviceName"]: s for s in cls.specs}

    def test_single_balanced_transaction_timeouts_and_preflight(self) -> None:
        stripped = re.sub(r"\$(\w*)\$.*?\$\1\$", " ", self.v248_sql, flags=re.DOTALL)
        begins = re.findall(r"^\s*BEGIN\s*;\s*$", stripped, flags=re.MULTILINE | re.IGNORECASE)
        commits = re.findall(r"^\s*COMMIT\s*;\s*$", stripped, flags=re.MULTILINE | re.IGNORECASE)
        self.assertEqual(len(begins), 1, "V248 must open exactly one top-level BEGIN;")
        self.assertEqual(len(commits), 1, "V248 must close exactly one top-level COMMIT;")
        self.assertIn("SET LOCAL lock_timeout = '5s';", self.v248_sql)
        self.assertIn("SET LOCAL statement_timeout = '60s';", self.v248_sql)

        uncommented = re.sub(r"--[^\n]*", "", self.v248_sql)
        self.assertNotRegex(
            uncommented,
            re.compile(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY", re.IGNORECASE),
        )

        for req_rel in (
            "deploy.service_specs",
            "deploy.releases",
            "deploy.receipts",
            "terrain.service_endpoints",
            "terrain.servers",
            "resolution.migration_ledger",
        ):
            self.assertIn(f"('{req_rel}')", self.v248_sql)

    def test_view_preserves_v246_columns_and_fixes_endpoint_join(self) -> None:
        self.assertEqual(
            _extract_view_columns(self.v248_sql),
            _extract_view_columns(self.v246_sql),
            "V248 must preserve the exact column list and order of V246 deploy.v_fleet_release_status",
        )
        m = re.search(
            r"CREATE OR REPLACE VIEW deploy\.v_fleet_release_status AS([\s\S]*?);",
            self.v248_sql,
        )
        self.assertIsNotNone(m)
        view_sql = m.group(1)
        self.assertNotIn("asset_id", view_sql)
        self.assertIn("ep.status <> 'RETIRED'", view_sql)
        self.assertIn("ep.instance = ss.service_name", view_sql)
        self.assertIn("ep.unit = ss.service_name", view_sql)
        self.assertIn(r"regexp_replace(ss.unit_name, '\.service$', '')", view_sql)

    def test_ledger_discovery_and_replay_strip(self) -> None:
        files = self.ledger_mod.migration_files(REPO_ROOT / "sql", min_version=235)
        self.assertIn(V248_PATH, files)
        replayed = self.ledger_mod.strip_transaction_control(self.v248_sql)
        self.assertNotRegex(replayed, re.compile(r"^\s*BEGIN\s*;\s*$", re.MULTILINE))
        self.assertNotRegex(replayed, re.compile(r"^\s*COMMIT\s*;\s*$", re.MULTILINE))
        self.assertIn("'V248__deploy_service_specs_seed_and_view_fix'", self.v248_sql)
        self.assertIn("ON CONFLICT (schema_name, migration_label) DO NOTHING", self.v248_sql)

    def test_all_four_waves_seeded_and_valid_dag(self) -> None:
        expected_wave_0 = {"db-migrations"}
        expected_wave_1 = {
            "nebula-srv",
            "nebula-mcp",
            "assembly-srv",
            "tackle-srv",
            "tackle-mcp",
            "role-memory-srv",
            "wind-srv",
            "conduit-kernel",
            "conduit-srv",
            "conduit-mcp",
            "cascade-srv",
            "execution-srv",
            "knowledge-srv",
            "semantics-srv",
            "resolution-srv",
            "substance",
            "peb-kernel",
            "nexus-core",
            "moleculer-nebula",
            "moleculer-harness",
            "moleculer-knowledge",
            "file-system-server",
            "secure-file-system-server",
        }
        expected_wave_2 = {
            "throttler-ui",
            "nexus-console",
            "nebula-ui",
            "conduit-ui",
            "tackle-ui",
            "cascade-ui",
            "assembly-ui",
            "nebula-control-plane",
        }
        expected_wave_3 = {
            "harness-srv",
            "nexus-execution-worker",
            "wrp-bridge-daemon",
            "cascade-admission-subscriber",
        }

        # No duplicate service_name rows
        self.assertEqual(len(self.specs), len(self.by_name))

        # Run reconciler's real plan_waves() — proves zero cycles & valid wave ordering.
        plans = self.reconcile_mod.plan_waves(self.specs)
        self.assertEqual([w.wave for w in plans], [0, 1, 2, 3])
        by_wave = {w.wave: {s["serviceName"] for s in w.specs} for w in plans}

        self.assertEqual(by_wave[0], expected_wave_0)
        self.assertEqual(by_wave[1], expected_wave_1)
        self.assertEqual(by_wave[2], expected_wave_2)
        self.assertEqual(by_wave[3], expected_wave_3)

        # Every declared dependency resolves to a seeded spec in wave <= own wave.
        for spec in self.specs:
            for dep in spec["dependencies"]:
                self.assertIn(dep, self.by_name, f"{spec['serviceName']} depends on unseeded '{dep}'")
                self.assertLessEqual(
                    self.by_name[dep]["wave"],
                    spec["wave"],
                    f"{spec['serviceName']} (wave {spec['wave']}) cannot depend on '{dep}' (wave {self.by_name[dep]['wave']})",
                )

    def test_wave_specific_contracts_metadata_and_drain_gates(self) -> None:
        # Wave 0: unit_name NULL
        self.assertIsNone(self.by_name["db-migrations"]["unitName"])
        self.assertIn("check-migration-ledger.py", self.by_name["db-migrations"]["buildCommand"])

        # Wave 1: system-scope services & contract probes
        for sys_svc in ("file-system-server", "secure-file-system-server"):
            self.assertEqual(
                self.by_name[sys_svc]["metadataJson"].get("systemdScope"),
                "system",
                f"{sys_svc} must declare systemdScope=system",
            )
        self.assertEqual(
            self.by_name["nebula-srv"]["contractProbe"].get("path"),
            "/api/fleet/release-status",
        )
        self.assertEqual(
            self.by_name["moleculer-nebula"]["contractProbe"].get("path"),
            "/api/fleet/release-status",
        )

        # Wave 2: all UIs depend on nebula-srv
        for spec in self.specs:
            if spec["wave"] == 2:
                self.assertIn("nebula-srv", spec["dependencies"], spec["serviceName"])

        # Wave 3: all workers carry explicit drain metadata
        for spec in self.specs:
            if spec["wave"] == 3:
                self.assertEqual(
                    spec["drainMetadata"],
                    {"requiresDrain": True, "timeoutSeconds": 1800},
                    spec["serviceName"],
                )
                self.assertTrue(self.reconcile_mod.service_requires_drain(spec))

    def test_every_build_command_passes_shell_false_parser(self) -> None:
        for spec in self.specs:
            cmd = spec["buildCommand"]
            if cmd is None:
                continue
            with self.subTest(service=spec["serviceName"]):
                steps = self.reconcile_mod.parse_build_steps(cmd, REPO_ROOT)
                self.assertGreater(len(steps), 0, f"{spec['serviceName']} produced zero steps")
                for argv, cwd in steps:
                    self.assertTrue(argv, f"{spec['serviceName']} has empty argv")
                    # Every step cwd stays inside REPO_ROOT.
                    cwd.relative_to(REPO_ROOT.resolve())

    def test_fleet_manifest_and_annotations_consistency(self) -> None:
        manifest = json.loads(FLEET_MANIFEST.read_text(encoding="utf-8"))
        annotations = json.loads(FLEET_ANNOTATIONS.read_text(encoding="utf-8"))

        fleet = manifest["fleet"]
        hostnames = [h["hostname"] for h in fleet]
        self.assertEqual(hostnames, sorted(hostnames), "fleet-manifest.json must stay sorted by hostname")

        active_hosts = {h["hostname"]: h for h in fleet if h.get("status") == "ACTIVE"}
        for required in (
            "iridium",
            "barium",
            "cesium",
            "deuterium",
            "lithium",
            "thallium",
            "radium",
            "vanadium",
            "titanium",
        ):
            self.assertIn(required, active_hosts, f"{required} must be ACTIVE in fleet-manifest.json")
            self.assertTrue(active_hosts[required].get("ip_address"), f"{required} missing ip_address")

        # No IP address collision among active hosts (titanium vs deuterium resolved).
        active_ips = [h["ip_address"] for h in active_hosts.values() if h.get("ip_address")]
        self.assertEqual(len(active_ips), len(set(active_ips)), "Active hosts must have unique IP addresses")

        ann_hosts = {h["hostname"] for h in annotations["hosts"]}
        self.assertTrue(set(active_hosts).issubset(ann_hosts))


if __name__ == "__main__":
    unittest.main()
