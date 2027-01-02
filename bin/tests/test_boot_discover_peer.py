"""Hermetic tests for bin/freebuff-boot.py NC-04 read-only peer discovery (--discover-peer)."""

from __future__ import annotations

import contextlib
import http.server
import importlib.util
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path

BOOT_PATH = Path(__file__).resolve().parents[1] / "freebuff-boot.py"


def _load_boot():
    spec = importlib.util.spec_from_file_location("freebuff_boot_discover_peer_test", BOOT_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _StubPeerDiscoveryHandler(http.server.BaseHTTPRequestHandler):
    calls: list[tuple[str, str, str | None]] = []
    mode: str = "with_opportunities"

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
        origin = self.headers.get("x-correspondence-origin")
        self.__class__.calls.append(("GET", self.path, origin))
        if not self.path.startswith("/api/correspondence/discovery"):
            self._send(404, {"error": "not found"})
            return
        if self.__class__.mode == "forbidden":
            self._send(403, {"error": "Access denied", "code": "DISCLOSURE_DENIED"})
            return
        opportunities = []
        if self.__class__.mode == "with_opportunities":
            opportunities = [
                {
                    "opportunityId": "opp-planner-gestalt",
                    "role": "planner",
                    "scope": "gestalt",
                    "channel": "workrequest",
                    "requiredDoctrineDigest": "a" * 64,
                    "maxTtlSeconds": 7200,
                    "maxBudgetUnits": 500,
                    "classification": "internal",
                    "verificationState": "locally_verified",
                }
            ]
        self._send(
            200,
            {
                "peerInstanceId": origin or "nexus-iridium",
                "audience": "nexus-titanium",
                "policyVersion": "pol-mob-1",
                "negotiatedRevision": "1.0",
                "contracts": [],
                "opportunities": opportunities,
                "claimsAutoTrusted": False,
                "directDotsAdvertised": False,
                "ambientAccessGranted": False,
            },
        )

    def do_POST(self):
        self.__class__.calls.append(("POST", self.path, self.headers.get("x-correspondence-origin")))
        self._send(500, {"error": "unexpected mutation"})

    def do_PUT(self):
        self.__class__.calls.append(("PUT", self.path, self.headers.get("x-correspondence-origin")))
        self._send(500, {"error": "unexpected mutation"})


class FreebuffBootDiscoverPeerTests(unittest.TestCase):
    def _run_with_server(self, mode: str, argv_extra: list[str]) -> tuple[int, str, str, list[tuple[str, str, str | None]]]:
        _StubPeerDiscoveryHandler.calls = []
        _StubPeerDiscoveryHandler.mode = mode
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubPeerDiscoveryHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stdout = io.StringIO()
        stderr = io.StringIO()
        try:
            mod = _load_boot()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = mod.main([
                    "--discover-peer", f"http://127.0.0.1:{port}",
                    "--peer-audience", "nexus-titanium",
                    "--origin-instance", "nexus-iridium",
                    *argv_extra,
                ])
            return rc, stdout.getvalue(), stderr.getvalue(), list(_StubPeerDiscoveryHandler.calls)
        finally:
            server.shutdown()
            server.server_close()

    def test_discover_peer_prints_opportunities_and_doctrine_digest_without_mutations(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            rc, out, err, calls = self._run_with_server(
                "with_opportunities",
                ["--hygiene-state-dir", tmpdir],
            )
            self.assertEqual(rc, 0, msg=err)
            self.assertEqual(len(calls), 1)
            method, path, origin = calls[0]
            self.assertEqual(method, "GET")
            self.assertIn("/api/correspondence/discovery", path)
            self.assertIn("audience=nexus-titanium", path)
            self.assertEqual(origin, "nexus-iridium")
            self.assertIn("opp-planner-gestalt", out)
            self.assertIn("role=planner", out)
            self.assertIn("scope=gestalt", out)
            self.assertIn("requiredDoctrineDigest=" + ("a" * 64), out)
            # Zero local state files written
            self.assertEqual(list(Path(tmpdir).iterdir()), [])

    def test_discover_peer_empty_opportunities_and_json_output(self):
        rc, out, err, calls = self._run_with_server("empty", ["--json"])
        self.assertEqual(rc, 0, msg=err)
        self.assertEqual(len(calls), 1)
        self.assertIn("(none advertised)", out)
        self.assertIn('"opportunities": []', out)

    def test_discover_peer_refused_returns_nonzero_without_mutations(self):
        rc, _out, err, calls = self._run_with_server("forbidden", [])
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "GET")
        self.assertIn("HTTP 403", err)


if __name__ == "__main__":
    unittest.main()
