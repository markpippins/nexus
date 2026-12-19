#!/usr/bin/env python3
"""machine_surface_parity.py — read-only parity check of the machine surfaces.

Topology after the 2026-12-19 reshuffle:

  iridium   192.168.1.208  legacy TS/Express UI tier incumbents + PostgreSQL 5432
  deuterium 192.168.1.121  moleculer canary twins (41xx/44xx/45xx) + local NATS/Mongo/Redis
  thallium  192.168.1.131  JVM nexus-core :8092
  lithium   192.168.1.153  python services :8098 (peb-kernel), :3115 (substance), :8600 (tts)

The canary tools compare iridium incumbents with deuterium twins:
  CANARY_HOST=192.168.1.208 TWIN_HOST=192.168.1.121 \\
    python3 moleculer/tools/canary_harness.py --app wind --app tackle

This tool checks that each machine surface is actually listening. It is
read-only. Hosts and ports are env-overridable for drills. When titanium has no
direct LAN route to iridium (ssh jump only), set NEXUS_IRIDIUM_SSH_TARGET and
NEXUS_IRIDIUM_SSH_JUMP to forward the iridium ports over SSH.

Exit codes: 0 all required surfaces pass; 1 one or more fail.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable

IRIDIUM_HOST = os.environ.get("NEXUS_IRIDIUM_HOST", "192.168.1.208")
DEUTERIUM_HOST = os.environ.get("NEXUS_DEUTERIUM_HOST", "192.168.1.121")
THALLIUM_HOST = os.environ.get("NEXUS_THALLIUM_HOST", "192.168.1.131")
LITHIUM_HOST = os.environ.get("NEXUS_LITHIUM_HOST", "192.168.1.153")

IRIDIUM_SSH_TARGET = os.environ.get("NEXUS_IRIDIUM_SSH_TARGET", "")
IRIDIUM_SSH_JUMP = os.environ.get("NEXUS_IRIDIUM_SSH_JUMP", "codex@192.168.1.161")

IRIDIUM_PG_PORT = 5432
THALLIUM_JVM_PORT = 8092

# Legacy TS/Express incumbents served by the docker/legacy-tier compose on iridium.
LEGACY_SURFACES = [
    ("wind", 3300, "/health"),
    ("tackle", 3410, "/health"),
    ("kernel", 8100, "/health"),
    ("peb", 3111, "/health"),
    ("cascade", 3106, "/cascade/health"),
    ("harness", 3420, "/health"),
    ("execution", 3110, "/health"),
    ("prompt-sync", 3501, "/health"),
    ("role-memory", 3500, "/health"),
]

# Moleculer canary twins deployed on deuterium (same set iridium ran as its
# moleculer tier before the reshuffle; 41xx/44xx/45xx twin band).
MOLECULER_PORTS = [int(p) for p in os.environ.get(
    "NEXUS_MOLECULER_PORTS",
    "4100,4101,4104,4106,4107,4109,4110,4111,4114,4115,4116,4118,"
    "4150,4160,4170,4171,4410,4420,4501",
).split(",") if p.strip()]

# Python services on lithium: (name, port, health path, JSON key, expected value).
LITHIUM_SURFACES = [
    ("peb-kernel", 8098, "/actuator/health", "status", "UP"),
    ("substance", 3115, "/healthz", "status", "ok"),
    ("tts-daemon", 8600, "/health", "status", "ok"),
]


def tcp_probe(host: str, port: int, timeout: float = 2.0) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, ""
    except OSError as exc:
        return False, str(exc) or "connection failed"


def http_probe(url: str, timeout: float = 3.0) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""


def _free_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


class IridiumTunnel:
    """Forward iridium ports through an SSH jump host to localhost."""

    def __init__(self, ports: list[int], target: str, jump: str = ""):
        self.remote_ports = sorted(set(ports))
        self.target = target
        self.jump = jump
        self.local_ports: dict[int, int] = {}
        self.proc: subprocess.Popen | None = None

    def __enter__(self):
        args = ["ssh", "-4", "-N", "-o", "BatchMode=yes",
                "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=8"]
        if self.jump:
            args += ["-J", self.jump]
        for remote in self.remote_ports:
            local = _free_port()
            self.local_ports[remote] = local
            args += ["-L", f"127.0.0.1:{local}:127.0.0.1:{remote}"]
        args.append(self.target)
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                err = (self.proc.stderr.read() if self.proc.stderr else "").strip()
                raise RuntimeError(f"iridium ssh tunnel failed: {err[:200]}")
            if all(tcp_probe("127.0.0.1", p, 0.3)[0] for p in self.local_ports.values()):
                return self
            time.sleep(0.3)
        self.close()
        raise RuntimeError("iridium ssh tunnel did not become ready")

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def __exit__(self, *exc):
        self.close()


def check_all(
    hosts: dict[str, str] | None = None,
    tcp: Callable[[str, int], tuple[bool, str]] = tcp_probe,
    http: Callable[[str], tuple[int, Any]] = http_probe,
    iridium_ports: dict[int, int] | None = None,
) -> dict[str, Any]:
    hosts = hosts or {}
    iridium = hosts.get("iridium", IRIDIUM_HOST)
    deuterium = hosts.get("deuterium", DEUTERIUM_HOST)
    thallium = hosts.get("thallium", THALLIUM_HOST)
    lithium = hosts.get("lithium", LITHIUM_HOST)
    port_map = iridium_ports or {}

    checks: list[dict[str, Any]] = []

    def add(surface: str, host: str, port: int, ok: bool, detail: str) -> None:
        checks.append({
            "surface": surface,
            "host": host,
            "port": port,
            "ok": bool(ok),
            "detail": detail,
        })

    for name, port, path in LEGACY_SURFACES:
        probe_port = port_map.get(port, port)
        url = f"http://{iridium}:{probe_port}{path}"
        try:
            code, body = http(url)
            ok = code == 200
            add(f"legacy:{name}", iridium, port,
                ok, f"http {code} {url}" + ("" if ok else f" body={str(body)[:80]}"))
        except Exception as exc:
            add(f"legacy:{name}", iridium, port, False, f"unreachable: {exc}")

    try:
        ok, err = tcp(iridium, port_map.get(IRIDIUM_PG_PORT, IRIDIUM_PG_PORT))
        add("db:postgres", iridium, IRIDIUM_PG_PORT, ok,
            "tcp open" if ok else f"tcp closed: {err}")
    except Exception as exc:
        add("db:postgres", iridium, IRIDIUM_PG_PORT, False, f"probe failed: {exc}")

    for port in MOLECULER_PORTS:
        try:
            ok, err = tcp(deuterium, port)
            add(f"moleculer:{port}", deuterium, port, ok,
                "tcp open" if ok else f"tcp closed: {err}")
        except Exception as exc:
            add(f"moleculer:{port}", deuterium, port, False, f"probe failed: {exc}")

    jvm_url = f"http://{thallium}:{THALLIUM_JVM_PORT}/actuator/health"
    try:
        code, body = http(jvm_url)
        status = str(body.get("status", "")).upper() if isinstance(body, dict) else ""
        db_component = ((body.get("components") or {}).get("db") or {}) if isinstance(body, dict) else {}
        db_up = str(db_component.get("status", "")).upper() in ("UP", "REACHABLE")
        ok = code == 200 and status == "UP" and db_up
        add("jvm:nexus-core", thallium, THALLIUM_JVM_PORT, ok,
            f"http {code} status={status or 'missing'} db={db_component.get('status', 'missing')}")
    except Exception as exc:
        add("jvm:nexus-core", thallium, THALLIUM_JVM_PORT, False, f"unreachable: {exc}")

    for name, port, path, key, expected in LITHIUM_SURFACES:
        url = f"http://{lithium}:{port}{path}"
        try:
            code, body = http(url)
            value = body.get(key) if isinstance(body, dict) else None
            ok = code == 200 and str(value).lower() == expected.lower()
            add(f"python:{name}", lithium, port, ok,
                f"http {code} {key}={value!r}")
        except Exception as exc:
            add(f"python:{name}", lithium, port, False, f"unreachable: {exc}")

    passed = sum(1 for c in checks if c["ok"])
    failed = len(checks) - passed
    return {
        "tool": "machine-surface-parity",
        "schema_version": 1,
        "hosts": {
            "iridium": iridium,
            "deuterium": deuterium,
            "thallium": thallium,
            "lithium": lithium,
        },
        "total": len(checks),
        "passed": passed,
        "failed": failed,
        "ok": failed == 0,
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true", help="print JSON only")
    ap.add_argument("--iridium-host", default=IRIDIUM_HOST)
    ap.add_argument("--deuterium-host", default=DEUTERIUM_HOST)
    ap.add_argument("--thallium-host", default=THALLIUM_HOST)
    ap.add_argument("--lithium-host", default=LITHIUM_HOST)
    ap.add_argument("--iridium-ssh-target", default=IRIDIUM_SSH_TARGET,
                    help="probe iridium through an SSH port-forward to this target")
    ap.add_argument("--iridium-ssh-jump", default=IRIDIUM_SSH_JUMP)
    args = ap.parse_args(argv)

    hosts = {
        "iridium": args.iridium_host,
        "deuterium": args.deuterium_host,
        "thallium": args.thallium_host,
        "lithium": args.lithium_host,
    }
    if args.iridium_ssh_target:
        ports = [p for _n, p, _path in LEGACY_SURFACES] + [IRIDIUM_PG_PORT]
        with IridiumTunnel(ports, args.iridium_ssh_target, args.iridium_ssh_jump) as tun:
            report = check_all(hosts={**hosts, "iridium": "127.0.0.1"},
                               iridium_ports=tun.local_ports)
        # Report the machine host, not the tunnel loopback.
        for check in report["checks"]:
            if check["host"] == "127.0.0.1":
                check["host"] = args.iridium_host
        report["hosts"]["iridium"] = args.iridium_host
    else:
        report = check_all(hosts)

    if not args.json:
        for c in report["checks"]:
            mark = "PASS" if c["ok"] else "FAIL"
            print(f"{mark}  {c['surface']:24} {c['host']}:{c['port']:<5} {c['detail']}")
        print(f"\n{report['passed']}/{report['total']} surfaces passed")
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
