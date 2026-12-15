#!/usr/bin/env python3
"""Unit checks for bin/service-registry-registration-race-guard.py.

Hermetic: mock registry instances are stdlib ThreadingHTTPServer handlers, so
nothing real is registered and no database is touched. Pins the four ways the
guard must react:

- serialized registrations (one serviceId, all 200, consistent status) -> exit 0
- a loser answering non-200 (the duplicate-key shape)               -> exit 1
- callers disagreeing about serviceId (two rows)                    -> exit 1
- an instance that never becomes ready                              -> exit 1

The concurrent-register behaviour itself cannot be proven by a mock; the
guard's real run is `bin/service-registry-registration-race-guard.py` against
two live instances (see the workflow service-registry-registration-race.yml).

Usage:
    python3 tests/bin/service_registry_race_guard_checks.py
    python3 tests/run_all.py bin
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NEXUS_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(NEXUS_ROOT, "bin", "service-registry-registration-race-guard.py")

_spec = importlib.util.spec_from_file_location("registration_race_guard", SCRIPT)
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


class InstanceState:
    """Shared between two mock instances, like one database behind two JVMs."""

    def __init__(self, mode: str = "serialized") -> None:
        self.mode = mode
        self.lock = threading.Lock()
        self.registrations = 0
        self.next_id = 100

    def register(self) -> tuple[int, dict]:
        with self.lock:
            self.registrations += 1
            n = self.registrations
            if self.mode == "race":
                # Every second caller loses the unique constraint, as without
                # the lock.
                if n % 2 == 0:
                    return 400, {"success": False,
                                 "message": "Failed to register service: duplicate key "
                                            "value violates unique constraint \"services_name_key\""}
            if self.mode == "split":
                # Two rows: each caller gets its own id.
                self.next_id += 1
                return 200, {"success": True, "serviceId": self.next_id}
            return 200, {"success": True, "serviceId": 7}


def _handler_factory(state: InstanceState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep the suite output clean
            return

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path == "/actuator/health":
                self._send(200, {"status": "UP"})
            elif self.path.startswith("/api/v1/status/"):
                self._send(200, {"healthState": "HEALTHY"})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            if self.path == "/api/v1/registry/register":
                status, payload = state.register()
                self._send(status, payload)
            else:
                self._send(404, {"error": "not found"})

    return Handler


class MockInstance:
    def __init__(self, state: InstanceState) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_factory(state))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        return False


def run_guard(args) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = guard.main(args)
    return code, out.getvalue()


def check_serialized_passes(state):
    with MockInstance(state) as a, MockInstance(state) as b:
        code, out = run_guard(["--url", a.url, "--url", b.url,
                               "--clients", "6", "--rounds", "2",
                               "--prefix", "unit-check"])
    if code != 0:
        return f"guard exited {code} on serialized registrations; output:\n{out}"
    if "all 200" not in out or "race guard PASSED" not in out:
        return f"pass output missing the evidence line; output:\n{out}"
    return None


def check_loser_500_fails(state):
    with MockInstance(state) as a, MockInstance(state) as b:
        code, out = run_guard(["--url", a.url, "--url", b.url,
                               "--clients", "4", "--rounds", "1",
                               "--prefix", "unit-check"])
    if code != 1:
        return f"guard exited {code}, expected 1: a non-200 registration must fail the run"
    if "did not return 200" not in out or "duplicate key" not in out:
        return f"failure output does not name the duplicate-key loser; output:\n{out}"
    return None


def check_split_ids_fail(state):
    with MockInstance(state) as a, MockInstance(state) as b:
        code, out = run_guard(["--url", a.url, "--url", b.url,
                               "--clients", "4", "--rounds", "1",
                               "--prefix", "unit-check"])
    if code != 1:
        return f"guard exited {code}, expected 1: callers with different serviceIds must fail"
    if "did not agree on one serviceId" not in out:
        return f"failure output does not name the serviceId disagreement; output:\n{out}"
    return None


def check_unready_instance_fails(_state):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()  # nothing listens on that port now
    code, out = run_guard(["--url", f"http://127.0.0.1:{dead_port}",
                           "--ready-timeout", "1", "--rounds", "1"])
    if code != 1:
        return f"guard exited {code}, expected 1 when an instance never became ready"
    if "did not answer /actuator/health 200" not in out:
        return f"failure output does not name readiness; output:\n{out}"
    return None


def check_parse_service_id():
    if guard.parse_service_id('{"serviceId": 4}') != 4:
        return "parse_service_id missed the flat shape"
    if guard.parse_service_id('{"data": {"serviceId": 9}}') != 9:
        return "parse_service_id missed the nested shape"
    if guard.parse_service_id("not json") is not None:
        return "parse_service_id invented an id for non-JSON"
    return None


def run():
    cases = [
        ("serialized registrations pass", lambda: check_serialized_passes(InstanceState("serialized"))),
        ("a duplicate-key loser fails the run", lambda: check_loser_500_fails(InstanceState("race"))),
        ("split serviceIds fail the run", lambda: check_split_ids_fail(InstanceState("split"))),
        ("an unready instance fails the run", lambda: check_unready_instance_fails(None)),
        ("parse_service_id shapes", check_parse_service_id),
    ]
    passed = failed = 0
    for name, fn in cases:
        try:
            problem = fn()
        except Exception as exc:  # noqa: BLE001 - a raised check is a failed check
            problem = f"raised {type(exc).__name__}: {exc}"
        if problem:
            failed += 1
            print(f"  FAIL {name}: {problem}")
        else:
            passed += 1
            print(f"  PASS {name}")
    return passed, failed, 0


if __name__ == "__main__":
    p, f, s = run()
    print(f"\n  TOTAL: {p} passed, {f} failed, {s} skipped")
    raise SystemExit(0 if f == 0 else 1)
