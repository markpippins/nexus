"""Hermetic tests for the moleculer follow-up tools (items 2, 4, 9, 11).

Covers shadow_write.py, canary_harness.py, canary_monitor.py, and
benchmark_twin.py. All HTTP fixtures are local in-process servers; no external
services or database are touched.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent.parent
TOOLS = REPO / "moleculer" / "tools"


def load_tool(name: str):
    path = TOOLS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"mol_followup_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


shadow_write = load_tool("shadow_write")
canary_harness = load_tool("canary_harness")
sys.path.insert(0, str(TOOLS))
import canary_monitor  # noqa: E402
import benchmark_twin  # noqa: E402


class _Server:
    def __init__(self, side: str):
        outer = self
        self.side = side
        self.calls: list[dict] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401 - quiet test output
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    body = raw.decode("utf-8", "replace")
                outer.calls.append(
                    {"method": self.command, "path": self.path, "body": body}
                )
                status, payload = outer.respond(self.command, self.path, body)
                data = json.dumps(payload).encode() if payload is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = _handle
            do_POST = _handle
            do_DELETE = _handle
            do_PATCH = _handle

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def respond(self, method: str, path: str, body):
        if path == "/cleanup":
            return 200, {"cleaned": True}
        if path == "/health":
            return 200, {"ok": True}
        if path == "/write":
            return 201, {
                "id": "11111111-1111-1111-1111-111111111111" if self.side == "a"
                else "22222222-2222-2222-2222-222222222222",
                "at": "2026-12-17T00:00:00Z" if self.side == "a"
                else "2026-12-17T00:00:01Z",
                "ok": True,
            }
        if path == "/mismatch":
            return 200, {"value": 1 if self.side == "a" else 2}
        if path == "/readback":
            return 200, {"state": "same", "generatedAt": "2026-12-17T00:00:00Z"}
        if path == "/slow":
            return 200, {"ok": True}
        if path == "/different-status":
            return (200 if self.side == "a" else 404), {"ok": self.side == "a"}
        return 404, {"error": "not found"}

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestShadowWrite(unittest.TestCase):
    def setUp(self):
        self.a = _Server("a")
        self.b = _Server("b")

    def tearDown(self):
        self.a.close()
        self.b.close()

    def test_normalize_volatile_fields_and_ignore_keys(self):
        left = {"id": "11111111-1111-1111-1111-111111111111", "at": "2026-12-17T00:00:00Z", "x": 1, "skip": "a"}
        right = {"id": "22222222-2222-2222-2222-222222222222", "at": "2026-12-17T00:00:01Z", "x": 1, "skip": "b"}
        self.assertEqual(
            shadow_write.normalize(left, ["skip"]), shadow_write.normalize(right, ["skip"])
        )
        self.assertIsNotNone(shadow_write.first_diff(shadow_write.normalize(left), shadow_write.normalize(right)))

    def test_ab_case_passes_with_cleanup_and_readback(self):
        spec = {
            "incumbentBase": self.a.url,
            "twinBase": self.b.url,
            "cases": [
                {
                    "name": "equivalent write",
                    "method": "POST",
                    "path": "/write",
                    "body": {"title": "x"},
                    "cleanup": {"method": "DELETE", "path": "/cleanup"},
                    "readback": "/readback",
                }
            ],
        }
        report = shadow_write.run_spec(spec, confirm=True)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["passed"], 1)
        for server in (self.a, self.b):
            paths = [c["path"] for c in server.calls]
            self.assertEqual(paths.count("/cleanup"), 2)
            self.assertEqual(paths.count("/write"), 1)
            self.assertEqual(paths.count("/readback"), 1)

    def test_mismatch_fails_fast(self):
        spec = {
            "incumbentBase": self.a.url,
            "twinBase": self.b.url,
            "cases": [
                {"name": "bad", "method": "POST", "path": "/mismatch", "body": {}},
                {"name": "never-runs", "method": "POST", "path": "/write", "body": {}},
            ],
        }
        report = shadow_write.run_spec(spec, confirm=True)
        self.assertFalse(report["ok"])
        self.assertEqual(report["executed"], 1)
        self.assertIn("A=1", report["results"][0]["diff"])
        self.assertIn("B=2", report["results"][0]["diff"])

    def test_confirm_and_loopback_safety(self):
        spec = {
            "incumbentBase": self.a.url,
            "twinBase": self.b.url,
            "cases": [{"name": "w", "method": "POST", "path": "/write", "body": {}}],
        }
        with self.assertRaises(shadow_write.SafetyError):
            shadow_write.run_spec(spec, confirm=False)
        remote = dict(spec, twinBase="http://example.com:1234")
        with self.assertRaises(shadow_write.SafetyError):
            shadow_write.run_spec(remote, confirm=True)

    def test_validate_spec_and_plan_sends_nothing(self):
        self.assertTrue(shadow_write.validate_spec({"incumbentBase": "x", "cases": []}))
        with tempfile.TemporaryDirectory() as td:
            spec_path = pathlib.Path(td) / "spec.json"
            spec_path.write_text(
                json.dumps(
                    {
                        "incumbentBase": self.a.url,
                        "twinBase": self.b.url,
                        "cases": [{"name": "p", "method": "POST", "path": "/write", "body": {}}],
                    }
                )
            )
            code = shadow_write.main(["--spec", str(spec_path), "--plan"])
            self.assertEqual(code, 0)
            self.assertEqual(self.a.calls, [])
            self.assertEqual(self.b.calls, [])


def _make_fake_repo(root: pathlib.Path, exit_code: int = 0) -> None:
    mol = root / "moleculer"
    demo = mol / "demo" / "tools"
    demo.mkdir(parents=True)
    (mol / "ports.yaml").write_text(
        "canary:\n"
        "  - port: 4199\n"
        '    name: "demo"\n'
        '    incumbent: "typescript/demo-srv"\n'
        "    incumbent_port: 3199\n"
    )
    (mol / "demo" / "package.json").write_text("{}")
    runner = demo / "canary-run.sh"
    runner.write_text(
        "#!/usr/bin/env bash\n"
        'echo "SERVICE_PORT=$SERVICE_PORT CANARY_BASE=$CANARY_BASE"\n'
        f"exit ${{DEMO_EXIT:-{exit_code}}}\n"
    )


class TestCanaryHarnessAndMonitor(unittest.TestCase):
    def test_parse_real_ports_yaml_has_wave1_twins(self):
        rows = canary_harness.parse_ports_yaml((REPO / "moleculer" / "ports.yaml").read_text())
        by_name = {r["name"]: r for r in rows}
        self.assertEqual(len([r for r in rows if r.get("name")]), len(by_name))
        for name, port in {"shrapnel": 4119, "lilac": 4172, "timeclock": 4112, "peb-kernel": 4113}.items():
            self.assertEqual(by_name[name]["port"], port)
        self.assertGreaterEqual(len(rows), 23)

    def test_harness_discovers_and_runs_fake_app(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _make_fake_repo(root)
            apps = canary_harness.find_apps(root)
            demo = [a for a in apps if a["name"] == "demo"][0]
            self.assertEqual(demo["port"], 4199)
            self.assertTrue(demo["has_runner"])
            report, code = canary_harness.run_selected(root, ["demo"], False)
            self.assertEqual(code, 0)
            self.assertEqual(report["passed"], 1)
            self.assertIn("SERVICE_PORT=4199", report["results"][0]["output_tail"])
            self.assertIn("CANARY_BASE=http://localhost:3199", report["results"][0]["output_tail"])
            _, bad_code = canary_harness.run_selected(root, ["missing"], False)
            self.assertEqual(bad_code, 2)

    def test_harness_all_skips_non_runnable_and_sets_draft_url(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _make_fake_repo(root)
            extra = root / "moleculer" / "infra"
            extra.mkdir()
            (extra / "package.json").write_text("{}")
            apps = canary_harness.find_apps(root)
            selected, unknown = canary_harness.select_apps(apps, None, True)
            self.assertEqual(unknown, [])
            self.assertEqual([a["name"] for a in selected], ["demo"])
            env = canary_harness.app_env(selected[0])
            self.assertEqual(env["DRAFT_URL"], "http://localhost:3199")

    def test_harness_dry_run_and_report(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _make_fake_repo(root)
            report_path = root / "report.json"
            code = canary_harness.main(
                ["--root", str(root), "--app", "demo", "--report", str(report_path)]
            )
            self.assertEqual(code, 0)
            saved = json.loads(report_path.read_text())
            self.assertEqual(saved["passed"], 1)
            self.assertEqual(canary_harness.main(["--root", str(root), "--app", "demo", "--dry-run"]), 0)

    def test_monitor_appends_history_and_exits_on_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _make_fake_repo(root)
            history = root / "history.jsonl"
            code = canary_monitor.main(
                ["--root", str(root), "--app", "demo", "--history", str(history)]
            )
            self.assertEqual(code, 0)
            lines = history.read_text().splitlines()
            self.assertEqual(len(lines), 1)
            entry = json.loads(lines[0])
            self.assertTrue(entry["ok"])
            with mock.patch.dict(os.environ, {"DEMO_EXIT": "1"}):
                code2 = canary_monitor.main(
                    ["--root", str(root), "--app", "demo", "--history", str(history), "--json"]
                )
            self.assertEqual(code2, 1)
            self.assertEqual(len(history.read_text().splitlines()), 2)
            self.assertEqual(canary_monitor.main(["--root", str(root), "--app", "demo", "--dry-run"]), 0)


class TestBenchmarkTwin(unittest.TestCase):
    def test_measure_and_compare(self):
        a = _Server("a")
        b = _Server("b")
        try:
            same = benchmark_twin.compare(a.url, b.url, [{"method": "GET", "path": "/health"}], requests=3, warmup=1)
            self.assertTrue(same["ok"], same)
            self.assertEqual(same["result"][0]["incumbent"]["requests"], 3)
            self.assertEqual(same["result"][0]["twin"]["statuses"], ["200"])
            md = benchmark_twin.render_markdown(same, "demo")
            self.assertIn("| case |", md)
            diff = benchmark_twin.compare(
                a.url, b.url, [{"method": "GET", "path": "/different-status"}], requests=2, warmup=0
            )
            self.assertFalse(diff["ok"])
            self.assertFalse(diff["result"][0]["statusParity"])
        finally:
            a.close()
            b.close()

    def test_rss_reader_and_cli(self):
        self.assertIsInstance(benchmark_twin.read_rss_kb(os.getpid()), int)
        self.assertIsNone(benchmark_twin.read_rss_kb(999999999))
        a = _Server("a")
        b = _Server("b")
        try:
            with tempfile.TemporaryDirectory() as td:
                out = pathlib.Path(td) / "bench.json"
                code = benchmark_twin.main(
                    [
                        "--incumbent", a.url, "--twin", b.url,
                        "--path", "/health", "--requests", "2", "--warmup", "0",
                        "--label", "demo", "--json", "--report", str(out),
                    ]
                )
                self.assertEqual(code, 0)
                data = json.loads(out.read_text())
                self.assertEqual(data["label"], "demo")
                self.assertTrue(data["ok"])
        finally:
            a.close()
            b.close()


if __name__ == "__main__":
    unittest.main()
