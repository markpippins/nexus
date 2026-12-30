#!/usr/bin/env python3
"""Hermetic tests for bin/freebuff-boot.py preflight probes and fleet PG/Redis routing.

Covers the issues reported in Assembly thread 5191c5ab-5511-4af7-b123-a77623ed8e1f:
  - MCP preflight returns degraded (not ok) on HTTP 404 / 405 / 500 / non-MCP REST servers.
  - MCP preflight returns ok on valid Streamable-HTTP MCP JSON and SSE responses
    (and cleans up ephemeral mcp-session-id sessions best-effort).
  - REST preflight probes assembly-srv (/health) and timeclock (/healthz) and
    returns degraded on HTTP 404 / 500 instead of treating any HTTP error as ok.
  - Boot.blackboard_step and Boot.blackboard_advance_step honor NEXUS_DB_DSN,
    PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD, REDIS_HOST/REDIS_PORT, and
    NEXUS_REDIS_URL (as loaded from ~/.config/nexus/fleet.env).
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

_SELF_DIR = os.path.dirname(os.path.abspath(__file__))
_SHIM = os.path.abspath(os.path.join(_SELF_DIR, "..", "freebuff-boot.py"))

_spec = importlib.util.spec_from_file_location("freebuff_boot_preflight_under_test", _SHIM)
freebuff_boot = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(freebuff_boot)


def _start_server(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class ProbeMcpTests(unittest.TestCase):
    def test_mcp_ok_json_response(self):
        received: list[tuple[str | None, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n).decode())
                received.append((req.get("method"), self.headers.get("Accept", "")))
                body = json.dumps({
                    "jsonrpc": "2.0",
                    "id": req.get("id"),
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "serverInfo": {"name": "tackle-mcp", "version": "1.0.0"},
                    },
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = _start_server(Handler)
        try:
            ok, detail = freebuff_boot.probe_mcp(f"http://127.0.0.1:{srv.server_port}")
            self.assertTrue(ok, detail)
            self.assertIn("MCP ok", detail)
            self.assertIn("tackle-mcp", detail)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0][0], "initialize")
            self.assertIn("text/event-stream", received[0][1])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mcp_ok_sse_response_and_session_cleanup(self):
        deleted_sids: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", 0))
                req = json.loads(self.rfile.read(n).decode())
                payload = json.dumps({
                    "jsonrpc": "2.0",
                    "id": req.get("id"),
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "serverInfo": {"name": "nebula-mcp", "version": "1.0.0"},
                    },
                })
                body = f"event: message\ndata: {payload}\n\ndata: [DONE]\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("mcp-session-id", "sid-test-123")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_DELETE(self):  # noqa: N802
                deleted_sids.append(self.headers.get("mcp-session-id", ""))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv = _start_server(Handler)
        try:
            ok, detail = freebuff_boot.probe_mcp(f"http://127.0.0.1:{srv.server_port}")
            self.assertTrue(ok, detail)
            self.assertIn("MCP ok", detail)
            self.assertIn("nebula-mcp", detail)
            self.assertEqual(deleted_sids, ["sid-test-123"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mcp_degraded_on_http_404_rest_server(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", 0))
                if n:
                    self.rfile.read(n)
                body = b'{"error":"Not Found"}'
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = _start_server(Handler)
        try:
            ok, detail = freebuff_boot.probe_mcp(f"http://127.0.0.1:{srv.server_port}")
            self.assertFalse(ok)
            self.assertEqual(detail, "HTTP 404 (listening, not an MCP endpoint)")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mcp_degraded_on_405_and_500_and_200_non_mcp(self):
        for code, payload in (
            (405, b'{"detail":"Method Not Allowed"}'),
            (500, b'{"error":"boom"}'),
            (200, b'{"ok":true}'),
            (200, b"<html>not mcp</html>"),
        ):
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_POST(self):  # noqa: N802
                    n = int(self.headers.get("Content-Length", 0))
                    if n:
                        self.rfile.read(n)
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            srv = _start_server(Handler)
            try:
                ok, detail = freebuff_boot.probe_mcp(f"http://127.0.0.1:{srv.server_port}")
                self.assertFalse(ok, f"code={code} payload={payload!r} should degrade")
                self.assertIn("not an MCP endpoint", detail)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_mcp_degraded_on_jsonrpc_error(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", 0))
                if n:
                    self.rfile.read(n)
                body = json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "error": {"code": -32601, "message": "Method not found"},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = _start_server(Handler)
        try:
            ok, detail = freebuff_boot.probe_mcp(f"http://127.0.0.1:{srv.server_port}")
            self.assertFalse(ok)
            self.assertIn("MCP error", detail)
        finally:
            srv.shutdown()
            srv.server_close()


class ProbeRestTests(unittest.TestCase):
    def test_rest_ok_on_200(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                body = b'{"status":"healthy"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = _start_server(Handler)
        try:
            ok, detail = freebuff_boot.probe(f"http://127.0.0.1:{srv.server_port}/api/health")
            self.assertTrue(ok)
            self.assertEqual(detail, "HTTP 200")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_rest_degraded_on_404_and_500(self):
        for code in (404, 500):
            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self):  # noqa: N802
                    body = b'{"error":"nope"}'
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = _start_server(Handler)
            try:
                ok, detail = freebuff_boot.probe(f"http://127.0.0.1:{srv.server_port}/healthz")
                self.assertFalse(ok)
                self.assertIn(f"HTTP {code}", detail)
                self.assertIn("degraded", detail)
            finally:
                srv.shutdown()
                srv.server_close()


class BootPreflightIntegrationTests(unittest.TestCase):
    def _boot(self):
        return freebuff_boot.Boot(
            role="architect", model="test/model", channel="interactive",
            ttl=60, budget=10, lease_policy="skip", update_pointer=False,
            limit=5, dry_run=True, strict=False,
        )

    def test_preflight_distinguishes_mcp_404_and_rest_health_paths(self):
        seen_paths: list[tuple[str, str]] = []

        class RestHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                seen_paths.append(("GET", self.path))
                if self.path in ("/api/health", "/healthz"):
                    body = b'{"ok":true}'
                    self.send_response(200)
                else:
                    body = b'{"error":"not found"}'
                    self.send_response(404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", 0))
                if n:
                    self.rfile.read(n)
                seen_paths.append(("POST", self.path))
                body = b'{"error":"not found"}'
                self.send_response(404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = _start_server(RestHandler)
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            b = self._boot()
            with mock.patch.object(freebuff_boot, "NEBULA_MCP", base), \
                 mock.patch.object(freebuff_boot, "TACKLE_MCP", base), \
                 mock.patch.object(freebuff_boot, "ASSEMBLY_API", f"{base}/api"), \
                 mock.patch.object(freebuff_boot, "TIMECLOCK", base), \
                 contextlib.redirect_stdout(io.StringIO()):
                state = b.preflight()

            # REST endpoints returned 200 on /api/health and /healthz -> ok
            self.assertTrue(state["assembly-srv"])
            self.assertTrue(state["timeclock"])
            # MCP endpoints pointed at a 404 REST server -> degraded (False)
            self.assertFalse(state["nebula-mcp"])
            self.assertFalse(state["tackle-mcp"])
            steps = {s["step"]: s for s in b.steps}
            self.assertEqual(steps["preflight nebula-mcp"]["status"], "degraded")
            self.assertIn("HTTP 404 (listening, not an MCP endpoint)",
                          steps["preflight nebula-mcp"]["detail"])
            self.assertEqual(steps["preflight tackle-mcp"]["status"], "degraded")
            self.assertEqual(steps["preflight assembly-srv"]["status"], "ok")
            self.assertEqual(steps["preflight timeclock"]["status"], "ok")
            self.assertIn(("GET", "/api/health"), seen_paths)
            self.assertIn(("GET", "/healthz"), seen_paths)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_preflight_rest_404_marks_rest_degraded(self):
        class DeadRest(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):  # noqa: N802
                body = b'{"error":"not found"}'
                self.send_response(404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length", 0))
                if n:
                    self.rfile.read(n)
                body = json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"protocolVersion": "2025-03-26", "capabilities": {}},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = _start_server(DeadRest)
        base = f"http://127.0.0.1:{srv.server_port}"
        try:
            b = self._boot()
            with mock.patch.object(freebuff_boot, "NEBULA_MCP", base), \
                 mock.patch.object(freebuff_boot, "TACKLE_MCP", base), \
                 mock.patch.object(freebuff_boot, "ASSEMBLY_API", f"{base}/api"), \
                 mock.patch.object(freebuff_boot, "TIMECLOCK", base), \
                 contextlib.redirect_stdout(io.StringIO()):
                state = b.preflight()

            self.assertTrue(state["nebula-mcp"])
            self.assertTrue(state["tackle-mcp"])
            self.assertFalse(state["assembly-srv"])
            self.assertFalse(state["timeclock"])
            steps = {s["step"]: s for s in b.steps}
            self.assertEqual(steps["preflight assembly-srv"]["status"], "degraded")
            self.assertEqual(steps["preflight timeclock"]["status"], "degraded")
        finally:
            srv.shutdown()
            srv.server_close()


class BootBlackboardEnvRoutingTests(unittest.TestCase):
    """Ensure Boot passes fleet PG/Redis env vars through to blackboard steps."""

    def _clean_pg_redis_env(self, overrides: dict[str, str]):
        keys = (
            "NEXUS_BLACKBOARD_DSN", "NEXUS_DB_DSN", "NEXUS_PG_DSN",
            "PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD",
            "NEXUS_REDIS_HOST", "NEXUS_REDIS_PORT", "NEXUS_REDIS_URL",
            "REDIS_HOST", "REDIS_PORT", "REDIS_URL",
        )
        env = {k: v for k, v in os.environ.items() if k not in keys}
        env.update(overrides)
        return mock.patch.dict(os.environ, env, clear=True)

    def test_blackboard_step_honors_nexus_db_dsn_and_redis_url(self):
        captured: dict = {}
        pkg = types.ModuleType("continuity")
        pkg.__path__ = []
        mod = types.ModuleType("continuity.blackboard")

        class FakeCache:
            def __init__(self, **kw):
                captured["cache"] = kw

        def fake_render(role, dsn, cache=None, advance=False, model=None):
            captured["dsn"] = dsn
            return {"status": "inert-skip", "reason": "test"}

        def fake_advance(role, dsn, model=None):
            captured["advance_dsn"] = dsn
            return {"status": "ok", "advanced": 2}

        mod.RedisCache = FakeCache
        mod.render_role_digest = fake_render
        mod.advance_role_checkpoints = fake_advance

        b = freebuff_boot.Boot(
            role="architect", model="m", channel="interactive", ttl=60,
            budget=10, lease_policy="skip", update_pointer=False,
            limit=5, dry_run=False, strict=False,
        )
        with mock.patch.dict(sys.modules, {"continuity": pkg, "continuity.blackboard": mod}), \
             self._clean_pg_redis_env({
                 "NEXUS_DB_DSN": "postgresql://pguser:secret@192.168.1.207:5432/nexus",
                 "NEXUS_REDIS_URL": "redis://192.168.1.207:6380/0",
             }), \
             contextlib.redirect_stdout(io.StringIO()):
            b.blackboard_step()
            b.blackboard_advance_step()

        self.assertEqual(captured["dsn"], "postgresql://pguser:secret@192.168.1.207:5432/nexus")
        self.assertEqual(captured["advance_dsn"], "postgresql://pguser:secret@192.168.1.207:5432/nexus")
        self.assertEqual(captured["cache"], {"host": "192.168.1.207", "port": 6380})

    def test_blackboard_step_honors_pghost_and_redis_host(self):
        with self._clean_pg_redis_env({
            "PGHOST": "192.168.1.207",
            "PGPORT": "5433",
            "PGDATABASE": "nexus_prod",
            "PGUSER": "nexus_u",
            "PGPASSWORD": "p@ss",
            "REDIS_HOST": "192.168.1.207",
            "REDIS_PORT": "6381",
        }):
            dsn = freebuff_boot._resolve_blackboard_dsn()
            host, port = freebuff_boot._resolve_redis_endpoint()

        self.assertEqual(dsn, "postgresql://nexus_u:p%40ss@192.168.1.207:5433/nexus_prod")
        self.assertEqual((host, port), ("192.168.1.207", 6381))


class BootProceduresTests(unittest.TestCase):
    """Ensure 0-card procedure responses degrade boot instead of silently passing."""

    def _boot(self, role: str = "engineer"):
        return freebuff_boot.Boot(
            role=role, model="test/model", channel="interactive",
            ttl=60, budget=10, lease_policy="skip", update_pointer=False,
            limit=5, dry_run=True, strict=True,
        )

    def test_zero_procedures_marks_step_degraded(self):
        fake_client = mock.MagicMock()
        fake_client.call.return_value = {
            "content": [{"type": "text", "text": json.dumps({
                "role": "engineer", "count": 0, "procedures": [],
            })}]
        }
        b = self._boot("engineer")
        with mock.patch.object(freebuff_boot, "McpClient", return_value=fake_client), \
             contextlib.redirect_stdout(io.StringIO()):
            b.procedures()

        self.assertEqual(len(b.steps), 1)
        self.assertEqual(b.steps[0]["step"], "procedures")
        self.assertEqual(b.steps[0]["status"], "degraded")
        self.assertIn("0 card(s)", b.steps[0]["detail"])
        self.assertIn("/memory/refresh", b.steps[0]["detail"])

    def test_nonzero_procedures_marks_step_ok(self):
        fake_client = mock.MagicMock()
        fake_client.call.return_value = {
            "content": [{"type": "text", "text": json.dumps({
                "role": "engineer",
                "count": 2,
                "procedures": [{"slug": "pr-protocol"}, {"slug": "worktree-discipline"}],
            })}]
        }
        b = self._boot("engineer")
        with mock.patch.object(freebuff_boot, "McpClient", return_value=fake_client), \
             contextlib.redirect_stdout(io.StringIO()):
            b.procedures()

        self.assertEqual(len(b.steps), 1)
        self.assertEqual(b.steps[0]["step"], "procedures")
        self.assertEqual(b.steps[0]["status"], "ok")
        self.assertIn("2 card(s)", b.steps[0]["detail"])
        self.assertIn("pr-protocol", b.steps[0]["detail"])


if __name__ == "__main__":
    unittest.main()
