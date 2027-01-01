"""Hermetic tests for bin/freebuff-boot.py Gestalt single-endpoint REST mode (--nexus-core-url)."""

from __future__ import annotations

import http.server
import importlib.util
import json
import threading
import unittest
from pathlib import Path

BOOT_PATH = Path(__file__).resolve().parents[1] / "freebuff-boot.py"


def _load_boot():
    spec = importlib.util.spec_from_file_location("freebuff_boot_gestalt_test", BOOT_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _StubNexusCoreHandler(http.server.BaseHTTPRequestHandler):
    calls: list[tuple[str, str]] = []

    def log_message(self, format, *args):
        return

    def _send(self, code: int, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.__class__.calls.append(("GET", self.path))
        if self.path == "/actuator/health":
            self._send(200, {"status": "UP"})
        elif self.path.startswith("/api/role-leases/planner/status"):
            self._send(200, {"active": False, "items": []})
        elif self.path.startswith("/api/inbox/planner"):
            self._send(200, {"role": "planner", "pointer": "2027-01-01T00:00:00.000Z", "count": 1, "truncated": False, "advanced": False, "items": [{"createdAt": "2027-01-01T01:00:00.000Z", "recordType": "report", "title": "Gestalt boot test"}]})
        elif self.path.startswith("/api/forums/"):
            self._send(200, [{"id": "t-1", "title": "Thread 1"}])
        elif self.path.startswith("/api/memory/procedures/planner"):
            self._send(200, {"role": "planner", "count": 2, "procedures": [{"slug": "pr-protocol"}, {"slug": "boot-shim"}]})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        self.__class__.calls.append(("POST", self.path))
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)
        if self.path == "/api/role-leases/issue":
            self._send(201, {"id": "lease-jvm-1", "role": "planner", "status": "ACTIVE"})
        elif self.path == "/api/timeclock/clock-in":
            self._send(201, {"id": "tc-jvm-1", "role": "planner", "status": "active"})
        else:
            self._send(404, {"error": "not found"})


class FreebuffBootGestaltTests(unittest.TestCase):
    def test_gestalt_single_endpoint_strict_boot_exits_zero(self):
        _StubNexusCoreHandler.calls = []
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubNexusCoreHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            mod = _load_boot()
            rc = mod.main([
                "--role", "planner",
                "--model", "test/model",
                "--nexus-core-url", f"http://127.0.0.1:{port}",
                "--no-blackboard",
                "--no-calendar",
                "--no-consolidate",
                "--no-attest-scan",
                "--no-hygiene",
                "--strict",
            ])
            self.assertEqual(rc, 0)
            paths = [p for _, p in _StubNexusCoreHandler.calls]
            self.assertIn("/actuator/health", paths)
            self.assertIn("/api/role-leases/issue", paths)
            self.assertIn("/api/timeclock/clock-in", paths)
            self.assertTrue(any(p.startswith("/api/inbox/planner") for p in paths))
            self.assertTrue(any(p.startswith("/api/memory/procedures/planner") for p in paths))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
