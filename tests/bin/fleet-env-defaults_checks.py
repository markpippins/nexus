#!/usr/bin/env python3
"""Hermetic tests for optional ~/.config/nexus/fleet.env defaults across Nexus CLI scripts.

Covers:
  - bin/freebuff-boot.py
  - bin/check-inbox.sh
  - bin/post-change-log.sh
  - bin/post-inbox-update.sh

Verifies:
  1. freebuff-boot.py loads NEBULA_MCP_BASE, TACKLE_MCP_BASE, ASSEMBLY_API, and
     NEXUS_TIMECLOCK_URL from NEXUS_FLEET_ENV (and default ~/.config/nexus/fleet.env),
     including export prefixes, quotes, inline comments, and ${VAR:-default} expansion,
     and routes live boot requests to those endpoints.
  2. Explicit environment variables always override NEXUS_FLEET_ENV.
  3. NEXUS_NO_FLEET_ENV=1 disables loading fleet.env completely.
  4. Missing or unreadable fleet.env files never fail and fall back to localhost.
  5. check-inbox.sh honors NEBULA_MCP_BASE from NEXUS_FLEET_ENV, keeps explicit
     NEBULA_MCP_BASE precedence, and respects NEXUS_NO_FLEET_ENV=1.
  6. post-change-log.sh honors ASSEMBLY_URL from env or NEXUS_FLEET_ENV,
     keeps explicit env precedence over fleet.env, keeps --assembly-url precedence
     over both, and respects NEXUS_NO_FLEET_ENV=1.
  7. post-inbox-update.sh honors NEBULA_URL from env or NEXUS_FLEET_ENV,
     keeps explicit env precedence over fleet.env, keeps --nebula-url precedence
     over both, and respects NEXUS_NO_FLEET_ENV=1.

No real services, network hosts, or databases are touched.

Usage:
    python3 tests/bin/fleet-env-defaults_checks.py
    python3 tests/run_all.py bin
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

NEXUS_ROOT = Path(__file__).resolve().parent.parent.parent
FREEBUFF_BOOT = NEXUS_ROOT / "bin" / "freebuff-boot.py"
CHECK_INBOX = NEXUS_ROOT / "bin" / "check-inbox.sh"
POST_CHANGE_LOG = NEXUS_ROOT / "bin" / "post-change-log.sh"
POST_INBOX_UPDATE = NEXUS_ROOT / "bin" / "post-inbox-update.sh"

ENDPOINT_KEYS = (
    "NEBULA_MCP_BASE",
    "TACKLE_MCP_BASE",
    "ASSEMBLY_API",
    "ASSEMBLY_URL",
    "NEBULA_URL",
    "NEXUS_TIMECLOCK_URL",
    "NEXUS_FLEET_ENV",
    "NEXUS_NO_FLEET_ENV",
    "FLEET_TEST_HOST",
)


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Copy os.environ with all endpoint and fleet-env keys stripped."""
    env = dict(os.environ)
    for k in ENDPOINT_KEYS:
        env.pop(k, None)
    if extra:
        env.update(extra)
    return env


def _write_fleet_file(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _inspect_freebuff_constants(env: dict[str, str]) -> dict[str, str]:
    """Import bin/freebuff-boot.py in a clean subprocess and return its endpoint constants."""
    code = (
        "import importlib.util, json\n"
        f"spec = importlib.util.spec_from_file_location('fb', {str(FREEBUFF_BOOT)!r})\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "print(json.dumps({\n"
        "    'NEBULA_MCP': mod.NEBULA_MCP,\n"
        "    'TACKLE_MCP': mod.TACKLE_MCP,\n"
        "    'ASSEMBLY_API': mod.ASSEMBLY_API,\n"
        "    'TIMECLOCK': mod.TIMECLOCK,\n"
        "}))\n"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert res.returncode == 0, f"import failed: {res.stderr}"
    return json.loads(res.stdout)


def _make_python3_probe(tmpdir: Path, body: str) -> str:
    """Create a stub python3 ahead of system PATH that reports resolved env/stdin without network."""
    stub_dir = tmpdir / "stub_bin"
    stub_dir.mkdir(parents=True, exist_ok=True)
    stub = stub_dir / "python3"
    stub.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return f"{stub_dir}:{os.environ.get('PATH', '')}"


# ── local mock servers ───────────────────────────────────────────────────────

def _start_mock_mcp(label: str):
    calls: list[tuple[str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj: dict, code: int = 200):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802
            self._send({"ok": True, "label": label})

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length).decode())
            method = req.get("method", "")
            params = req.get("params") or {}
            if method == "initialize":
                self._send({
                    "jsonrpc": "2.0",
                    "id": req.get("id"),
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "serverInfo": {"name": label, "version": "1"},
                    },
                })
            elif method == "tools/call":
                name = params.get("name", "")
                args = params.get("arguments") or {}
                calls.append((name, args))
                if name == "nebula_get_inbox":
                    payload = {
                        "role": args.get("role"),
                        "pointer": "2026-08-01T00:00:00Z",
                        "items": [{"createdAt": 1_752_000_360_000, "recordType": "report", "title": f"from-{label}"}],
                        "count": 1,
                    }
                elif name == "role_lease_status":
                    payload = {"items": []}
                elif name == "memory_get_procedures":
                    payload = {"count": 1, "procedures": [{"slug": f"proc-{label}", "summary": "ok"}]}
                else:
                    payload = {"ok": True}
                self._send({
                    "jsonrpc": "2.0",
                    "id": req.get("id"),
                    "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
                })
            else:
                self._send({"jsonrpc": "2.0", "id": req.get("id"), "result": {}})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, calls


def _start_mock_rest(label: str):
    calls: list[tuple[str, str, dict]] = []
    threads: dict[str, dict] = {}
    uid = "11111111-2222-3333-4444-555555555555"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj, code: int = 200):
            raw = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode()) if n else {}

        def do_GET(self):  # noqa: N802
            path = self.path.split("?")[0]
            calls.append(("GET", path, {}))
            if path == "/api/users":
                self._send([{"id": uid, "name": "engineer"}])
            elif path.startswith("/api/forums/threads/"):
                tid = path.rsplit("/", 1)[-1]
                th = threads.get(tid)
                if th is None:
                    self._send({"error": "not found"}, 404)
                else:
                    self._send({"thread": th, "comments": []})
            elif "/forums/" in path and path.endswith("/threads"):
                self._send({"items": [{"title": f"thread-{label}"}]})
            else:
                self._send({"ok": True, "label": label})

        def do_POST(self):  # noqa: N802
            path = self.path.split("?")[0]
            body = self._read_json()
            calls.append(("POST", path, body))
            if path.endswith("/threads"):
                tid = f"tid-{label}-{len(threads) + 1}"
                threads[tid] = {"id": tid, "title": body.get("title", ""), "body": body.get("body", "")}
                self._send({"id": tid, "title": body.get("title", "")}, 201)
            elif path == "/clock-in":
                self._send({"success": True, "record": {"id": f"clk-{label}"}})
            else:
                self._send({"ok": True})

        def do_PUT(self):  # noqa: N802
            path = self.path.split("?")[0]
            body = self._read_json()
            calls.append(("PUT", path, body))
            self._send({"ok": True, "label": label, "timestamp": body.get("timestamp")})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, calls


# ── freebuff-boot.py tests ───────────────────────────────────────────────────

def test_freebuff_boot_loads_from_nexus_fleet_env():
    with tempfile.TemporaryDirectory(prefix="fleet-env-test-") as td:
        tmp = Path(td)
        fleet = _write_fleet_file(
            tmp / "fleet.env",
            """
            # Distributed iridium endpoints
            export FLEET_TEST_HOST="${FLEET_TEST_HOST:-192.168.1.207}"
            export NEBULA_MCP_BASE="http://${FLEET_TEST_HOST}:3102" # inline comment
            TACKLE_MCP_BASE='http://192.168.1.207:3400'
            export ASSEMBLY_URL="http://${FLEET_TEST_HOST}:3107"
            export ASSEMBLY_API="${ASSEMBLY_URL}/api"
            NEXUS_TIMECLOCK_URL=http://${FLEET_TEST_HOST}:3600 # trailing comment
            """,
        )
        got = _inspect_freebuff_constants(_clean_env({"NEXUS_FLEET_ENV": str(fleet)}))
        assert got["NEBULA_MCP"] == "http://192.168.1.207:3102", got
        assert got["TACKLE_MCP"] == "http://192.168.1.207:3400", got
        assert got["ASSEMBLY_API"] == "http://192.168.1.207:3107/api", got
        assert got["TIMECLOCK"] == "http://192.168.1.207:3600", got


def test_freebuff_boot_loads_default_home_fleet_env_and_routes_dry_run():
    mcp, mcp_calls = _start_mock_mcp("fleet-mcp")
    rest, rest_calls = _start_mock_rest("fleet-rest")
    try:
        with tempfile.TemporaryDirectory(prefix="fleet-home-test-") as td:
            fake_home = Path(td)
            _write_fleet_file(
                fake_home / ".config" / "nexus" / "fleet.env",
                f"""
                export NEBULA_MCP_BASE="http://127.0.0.1:{mcp.server_port}"
                export TACKLE_MCP_BASE="http://127.0.0.1:{mcp.server_port}"
                export ASSEMBLY_API="http://127.0.0.1:{rest.server_port}/api"
                export NEXUS_TIMECLOCK_URL="http://127.0.0.1:{rest.server_port}"
                """,
            )
            env = _clean_env({
                "HOME": str(fake_home),
                "CALENDAR_STATE_DIR": str(fake_home / "cal"),
                "CONDUIT_PG_DSN": "postgresql://pguser:pgpass@127.0.0.1:1/nexus",
            })
            res = subprocess.run(
                [sys.executable, str(FREEBUFF_BOOT), "--role", "tester", "--dry-run"],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            assert res.returncode == 0, (res.returncode, res.stdout, res.stderr)
            assert "from-fleet-mcp" in res.stdout, res.stdout
            assert "proc-fleet-mcp" in res.stdout, res.stdout
            assert "thread-fleet-rest" in res.stdout, res.stdout
            assert any(c[0] == "nebula_get_inbox" for c in mcp_calls), mcp_calls
            assert any(c[1].startswith("/api/forums/") for c in rest_calls), rest_calls
    finally:
        mcp.shutdown(); mcp.server_close()
        rest.shutdown(); rest.server_close()


def test_freebuff_boot_explicit_env_overrides_fleet_env():
    with tempfile.TemporaryDirectory(prefix="fleet-env-override-") as td:
        fleet = _write_fleet_file(
            Path(td) / "fleet.env",
            """
            export NEBULA_MCP_BASE="http://192.168.1.207:3102"
            export TACKLE_MCP_BASE="http://192.168.1.207:3400"
            export ASSEMBLY_API="http://192.168.1.207:3107/api"
            export NEXUS_TIMECLOCK_URL="http://192.168.1.207:3600"
            """,
        )
        got = _inspect_freebuff_constants(_clean_env({
            "NEXUS_FLEET_ENV": str(fleet),
            "NEBULA_MCP_BASE": "http://127.0.0.1:19102",
            "ASSEMBLY_API": "http://127.0.0.1:19107/api",
        }))
        assert got["NEBULA_MCP"] == "http://127.0.0.1:19102", got
        assert got["ASSEMBLY_API"] == "http://127.0.0.1:19107/api", got
        # Unspecified keys still come from fleet.env.
        assert got["TACKLE_MCP"] == "http://192.168.1.207:3400", got
        assert got["TIMECLOCK"] == "http://192.168.1.207:3600", got


def test_freebuff_boot_no_fleet_env_disables_loading():
    with tempfile.TemporaryDirectory(prefix="fleet-env-optout-") as td:
        fleet = _write_fleet_file(
            Path(td) / "fleet.env",
            """
            export NEBULA_MCP_BASE="http://192.168.1.207:3102"
            export TACKLE_MCP_BASE="http://192.168.1.207:3400"
            export ASSEMBLY_API="http://192.168.1.207:3107/api"
            export NEXUS_TIMECLOCK_URL="http://192.168.1.207:3600"
            """,
        )
        got = _inspect_freebuff_constants(_clean_env({
            "NEXUS_FLEET_ENV": str(fleet),
            "NEXUS_NO_FLEET_ENV": "1",
        }))
        assert got["NEBULA_MCP"] == "http://localhost:3102", got
        assert got["TACKLE_MCP"] == "http://localhost:3400", got
        assert got["ASSEMBLY_API"] == "http://localhost:3107/api", got
        assert got["TIMECLOCK"] == "http://localhost:3600", got


def test_freebuff_boot_missing_fleet_env_never_fails():
    with tempfile.TemporaryDirectory(prefix="fleet-env-missing-") as td:
        missing = Path(td) / "does-not-exist.env"
        got = _inspect_freebuff_constants(_clean_env({"NEXUS_FLEET_ENV": str(missing)}))
        assert got["NEBULA_MCP"] == "http://localhost:3102", got
        assert got["TACKLE_MCP"] == "http://localhost:3400", got
        assert got["ASSEMBLY_API"] == "http://localhost:3107/api", got
        assert got["TIMECLOCK"] == "http://localhost:3600", got


# ── check-inbox.sh tests ─────────────────────────────────────────────────────

def test_check_inbox_uses_fleet_env_and_respects_overrides():
    mcp_fleet, calls_fleet = _start_mock_mcp("fleet")
    mcp_explicit, calls_explicit = _start_mock_mcp("explicit")
    try:
        with tempfile.TemporaryDirectory(prefix="fleet-inbox-") as td:
            tmp = Path(td)
            fleet = _write_fleet_file(
                tmp / "fleet.env",
                f'export NEBULA_MCP_BASE="http://127.0.0.1:{mcp_fleet.server_port}"\n',
            )
            # 1) Unset NEBULA_MCP_BASE -> uses fleet.env
            r1 = subprocess.run(
                ["bash", str(CHECK_INBOX), "--role", "engineer"],
                capture_output=True, text=True,
                env=_clean_env({"NEXUS_FLEET_ENV": str(fleet)}),
                timeout=30,
            )
            assert r1.returncode == 0, (r1.returncode, r1.stdout, r1.stderr)
            assert "from-fleet" in r1.stdout, r1.stdout
            assert len(calls_fleet) == 1, calls_fleet

            # 2) Explicit NEBULA_MCP_BASE wins over fleet.env
            r2 = subprocess.run(
                ["bash", str(CHECK_INBOX), "--role", "engineer"],
                capture_output=True, text=True,
                env=_clean_env({
                    "NEXUS_FLEET_ENV": str(fleet),
                    "NEBULA_MCP_BASE": f"http://127.0.0.1:{mcp_explicit.server_port}",
                }),
                timeout=30,
            )
            assert r2.returncode == 0, (r2.returncode, r2.stdout, r2.stderr)
            assert "from-explicit" in r2.stdout, r2.stdout
            assert len(calls_explicit) == 1, calls_explicit
            assert len(calls_fleet) == 1, "fleet server must not be called when env overrides"

            # 3) NEXUS_NO_FLEET_ENV=1 disables loading (hermetic via python3 probe)
            probe_path = _make_python3_probe(
                tmp, "import os; print(os.environ.get('NEBULA_MCP_BASE', '<UNSET>'))"
            )
            r3 = subprocess.run(
                ["bash", str(CHECK_INBOX), "--role", "engineer"],
                capture_output=True, text=True,
                env=_clean_env({
                    "PATH": probe_path,
                    "NEXUS_FLEET_ENV": str(fleet),
                    "NEXUS_NO_FLEET_ENV": "1",
                }),
                timeout=30,
            )
            assert r3.returncode == 0, r3.stderr
            assert r3.stdout.strip() == "<UNSET>", r3.stdout
    finally:
        mcp_fleet.shutdown(); mcp_fleet.server_close()
        mcp_explicit.shutdown(); mcp_explicit.server_close()


# ── post-change-log.sh tests ─────────────────────────────────────────────────

def test_post_change_log_precedence_fleet_env_cli_and_optout():
    srv_fleet, calls_fleet = _start_mock_rest("fleet")
    srv_env, calls_env = _start_mock_rest("env")
    srv_cli, calls_cli = _start_mock_rest("cli")
    try:
        with tempfile.TemporaryDirectory(prefix="fleet-changelog-") as td:
            tmp = Path(td)
            fleet = _write_fleet_file(
                tmp / "fleet.env",
                f'export ASSEMBLY_URL="http://127.0.0.1:{srv_fleet.server_port}"\n',
            )
            common_args = [
                "bash", str(POST_CHANGE_LOG),
                "--role", "engineer", "--title", "Fleet test", "--body", "Body text",
            ]

            # 1) Unset ASSEMBLY_URL -> uses fleet.env
            r1 = subprocess.run(
                common_args, capture_output=True, text=True,
                stdin=subprocess.DEVNULL,
                env=_clean_env({"NEXUS_FLEET_ENV": str(fleet)}),
                timeout=30,
            )
            assert r1.returncode == 0, (r1.returncode, r1.stdout, r1.stderr)
            assert "tid-fleet-" in r1.stdout, r1.stdout
            assert any(c[0] == "POST" and c[1].endswith("/threads") for c in calls_fleet)

            # 2) Explicit ASSEMBLY_URL in env overrides fleet.env
            r2 = subprocess.run(
                common_args, capture_output=True, text=True,
                stdin=subprocess.DEVNULL,
                env=_clean_env({
                    "NEXUS_FLEET_ENV": str(fleet),
                    "ASSEMBLY_URL": f"http://127.0.0.1:{srv_env.server_port}",
                }),
                timeout=30,
            )
            assert r2.returncode == 0, (r2.returncode, r2.stdout, r2.stderr)
            assert "tid-env-" in r2.stdout, r2.stdout
            assert any(c[0] == "POST" and c[1].endswith("/threads") for c in calls_env)

            # 3) --assembly-url CLI flag overrides both env and fleet.env
            r3 = subprocess.run(
                common_args + ["--assembly-url", f"http://127.0.0.1:{srv_cli.server_port}"],
                capture_output=True, text=True,
                stdin=subprocess.DEVNULL,
                env=_clean_env({
                    "NEXUS_FLEET_ENV": str(fleet),
                    "ASSEMBLY_URL": f"http://127.0.0.1:{srv_env.server_port}",
                }),
                timeout=30,
            )
            assert r3.returncode == 0, (r3.returncode, r3.stdout, r3.stderr)
            assert "tid-cli-" in r3.stdout, r3.stdout
            assert any(c[0] == "POST" and c[1].endswith("/threads") for c in calls_cli)

            # 4) NEXUS_NO_FLEET_ENV=1 disables fleet.env (falls back to localhost:3107)
            probe_path = _make_python3_probe(
                tmp,
                "import os, sys\n"
                "u = os.environ.get('CL_USERS_URL')\n"
                "if u:\n"
                "    print(u, file=sys.stderr)\n"
                "    sys.exit(0)\n",
            )
            r4 = subprocess.run(
                common_args, capture_output=True, text=True,
                stdin=subprocess.DEVNULL,
                env=_clean_env({
                    "PATH": probe_path,
                    "NEXUS_FLEET_ENV": str(fleet),
                    "NEXUS_NO_FLEET_ENV": "1",
                }),
                timeout=30,
            )
            assert "http://localhost:3107/api/users" in r4.stderr, r4.stderr
    finally:
        srv_fleet.shutdown(); srv_fleet.server_close()
        srv_env.shutdown(); srv_env.server_close()
        srv_cli.shutdown(); srv_cli.server_close()


# ── post-inbox-update.sh tests ───────────────────────────────────────────────

def test_post_inbox_update_precedence_fleet_env_cli_and_optout():
    srv_fleet, calls_fleet = _start_mock_rest("fleet")
    srv_env, calls_env = _start_mock_rest("env")
    srv_cli, calls_cli = _start_mock_rest("cli")
    try:
        with tempfile.TemporaryDirectory(prefix="fleet-inbox-upd-") as td:
            tmp = Path(td)
            fleet = _write_fleet_file(
                tmp / "fleet.env",
                f'export NEBULA_URL="http://127.0.0.1:{srv_fleet.server_port}"\n',
            )
            ts = "2026-12-23T00:00:00Z"
            common_args = [
                "bash", str(POST_INBOX_UPDATE),
                "--role", "engineer", "--timestamp", ts,
            ]

            # 1) Unset NEBULA_URL -> uses fleet.env
            r1 = subprocess.run(
                common_args, capture_output=True, text=True,
                env=_clean_env({"NEXUS_FLEET_ENV": str(fleet)}),
                timeout=30,
            )
            assert r1.returncode == 0, (r1.returncode, r1.stdout, r1.stderr)
            assert f"pointer={ts}" in r1.stdout, r1.stdout
            assert any(c[0] == "PUT" and c[1] == "/api/inbox-pointer/engineer" for c in calls_fleet)

            # 2) Explicit NEBULA_URL in env overrides fleet.env
            r2 = subprocess.run(
                common_args, capture_output=True, text=True,
                env=_clean_env({
                    "NEXUS_FLEET_ENV": str(fleet),
                    "NEBULA_URL": f"http://127.0.0.1:{srv_env.server_port}",
                }),
                timeout=30,
            )
            assert r2.returncode == 0, (r2.returncode, r2.stdout, r2.stderr)
            assert any(c[0] == "PUT" and c[1] == "/api/inbox-pointer/engineer" for c in calls_env)

            # 3) --nebula-url CLI flag overrides both env and fleet.env
            r3 = subprocess.run(
                common_args + ["--nebula-url", f"http://127.0.0.1:{srv_cli.server_port}"],
                capture_output=True, text=True,
                env=_clean_env({
                    "NEXUS_FLEET_ENV": str(fleet),
                    "NEBULA_URL": f"http://127.0.0.1:{srv_env.server_port}",
                }),
                timeout=30,
            )
            assert r3.returncode == 0, (r3.returncode, r3.stdout, r3.stderr)
            assert any(c[0] == "PUT" and c[1] == "/api/inbox-pointer/engineer" for c in calls_cli)

            # 4) NEXUS_NO_FLEET_ENV=1 disables fleet.env (falls back to localhost:3101)
            probe_path = _make_python3_probe(
                tmp, "import sys; print(sys.stdin.read())"
            )
            r4 = subprocess.run(
                common_args, capture_output=True, text=True,
                env=_clean_env({
                    "PATH": probe_path,
                    "NEXUS_FLEET_ENV": str(fleet),
                    "NEXUS_NO_FLEET_ENV": "1",
                }),
                timeout=30,
            )
            assert r4.returncode == 0, r4.stderr
            assert "http://localhost:3101/api/inbox-pointer/engineer" in r4.stdout, r4.stdout
    finally:
        srv_fleet.shutdown(); srv_fleet.server_close()
        srv_env.shutdown(); srv_env.server_close()
        srv_cli.shutdown(); srv_cli.server_close()


# ── suite entrypoint (tests/run_all.py convention) ───────────────────────────

def run() -> tuple[int, int, int]:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:  # noqa: BLE001 — suite reports any failure
            print(f"  FAIL  {t.__name__}: {e}")
            failed += 1
    return passed, failed, 0


if __name__ == "__main__":
    passed, failed, skipped = run()
    print(f"\n  fleet-env-defaults suite: {passed} passed, {failed} failed, {skipped} skipped")
    sys.exit(1 if failed else 0)
