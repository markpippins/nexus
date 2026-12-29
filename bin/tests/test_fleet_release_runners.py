#!/usr/bin/env python3
"""Hermetic unit tests for Plan #8261681 Slice 1 Part B runners:

  - bin/nexus-reconcile-host.py
  - bin/nexus-promote-release.py

Covers:
  - fleet.env defaults loading & NEXUS_NO_FLEET_ENV=1 opt-out (RFC 2606 .invalid hosts)
  - Wave (0 -> 3) & topological dependency DAG ordering + cycle/backward-edge detection
  - Safe build_command parsing (shell=False, path-escape & metacharacter rejection)
  - --check (exit 0 current / exit 10 drift / exit 4 halted) and --dry-run (zero mutations)
  - Exclusive host fcntl.flock contention (exit 3) on TemporaryDirectory lock paths
  - Fail-closed /api/fleet/drain-status gating (blockers, 503 error, retry-until-clear)
  - Full multi-wave execution, health & contract probes, batch receipt shape + Idempotency-Key
  - Halt-on-failure circuit breaker (remote halt, local halt marker, prior receipt, failure halt)
  - retry_once policy (attempt 1 failure + attempt 2 pass vs attempt 2 halt)
  - Single-hop NEXUS_RECONCILE_DEPTH=1 self-update guard (happy hop, depth block, compile fail)
  - nexus-promote-release.py: SHA resolution, CI check hook, idempotent already-current exit 0,
    create -> promote -> poll exit 0 / halt exit 2 / timeout exit 3, --halt, --rollback, --no-wait
  - Static hygiene: zero hardcoded temporary paths or private RFC 1918 IPv4 literals
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
RECONCILE_PATH = REPO_ROOT / "bin" / "nexus-reconcile-host.py"
PROMOTE_PATH = REPO_ROOT / "bin" / "nexus-promote-release.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


reconcile_mod = _load_module("nexus_reconcile_host", RECONCILE_PATH)
promote_mod = _load_module("nexus_promote_release", PROMOTE_PATH)

RELEASE_ID = "11111111-2222-4333-8444-555555555555"
ROLLBACK_RELEASE_ID = "22222222-3333-4444-8555-666666666666"
OLD_SHA = "1111111111111111111111111111111111111111"
NEW_SHA = "abcdef0123456789abcdef0123456789abcdef01"
API_BASE = "http://nebula.fleet.invalid:3101/api"


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += max(0.0, seconds)


class ScriptedHttpClient:
    """Deterministic HTTP mock recording all requests and headers."""

    def __init__(self, responder, response_cls) -> None:
        self.responder = responder
        self.response_cls = response_cls
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, body=None, headers=None, timeout=15.0):
        call = {
            "method": method.upper(),
            "url": url,
            "body": body,
            "headers": dict(headers or {}),
            "timeout": timeout,
        }
        self.calls.append(call)
        res = self.responder(method.upper(), url, body, call["headers"])
        if isinstance(res, Exception):
            raise res
        status, data = res
        text = json.dumps(data) if not isinstance(data, str) else data
        parsed = data if not isinstance(data, str) else None
        return self.response_cls(status=status, data=parsed, text=text)


def _make_release_status(
    *,
    release_id: str = RELEASE_ID,
    state: str = "approved",
    desired_sha: str = NEW_SHA,
    halt_active: bool = False,
    halt_reason: str | None = None,
    host: str = "node-alpha",
    services: list[dict[str, Any]] | None = None,
    running: dict[str, Any] | None = None,
    wave_policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "generatedAt": "2026-12-29T06:00:00Z",
        "stale": False,
        "release": {
            "id": release_id,
            "releaseKey": f"main@{desired_sha[:12]}",
            "sourceSha": desired_sha,
            "mergedSha": desired_sha,
            "desiredSha": desired_sha,
            "state": state,
            "status": state.upper(),
            "minMigrationLabel": "V246__deploy_release_control_plane",
            "wavePolicy": wave_policy or {},
        },
        "halt": {
            "active": halt_active,
            "reason": halt_reason,
            "at": "2026-12-29T06:01:00Z" if halt_active else None,
        },
        "running": running
        or {
            "state": "NOT_STARTED",
            "desiredHosts": 1,
            "reportedHosts": 0,
            "healthyHosts": 0,
            "failedHosts": 0,
            "lastReceiptAt": None,
        },
        "services": services or [],
    }


def _spec(
    name: str,
    *,
    wave: int = 1,
    deps: list[str] | None = None,
    restart_policy: str = "halt_on_failure",
    build_command: str | None = None,
    unit_name: str | None = None,
    health_url: str | None = None,
    health_retries: int = 2,
    contract_probe: dict[str, Any] | None = None,
    drain_metadata: dict[str, Any] | None = None,
    metadata_json: dict[str, Any] | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    return {
        "serviceName": name,
        "service": name,
        "enabled": enabled,
        "wave": wave,
        "dependencies": deps or [],
        "restartPolicy": restart_policy,
        "buildCommand": build_command,
        "unitName": unit_name,
        "healthUrl": health_url,
        "healthTimeoutMs": 5000,
        "healthRetries": health_retries,
        "contractProbe": contract_probe or {},
        "drainMetadata": drain_metadata or {},
        "metadataJson": metadata_json or {},
    }


class TestFleetEnvDefaults(unittest.TestCase):
    def test_reconcile_and_promote_load_fleet_env_and_honor_opt_out(self) -> None:
        with tempfile.TemporaryDirectory(prefix="fleet-env-test-") as td:
            env_file = Path(td) / "fleet.env"
            env_file.write_text(
                '\n'.join(
                    [
                        '# Fleet test configuration using RFC 2606 .invalid domain',
                        'export FLEET_HOST="${FLEET_HOST:-nebula.fleet.invalid}"',
                        'export NEBULA_API_BASE="http://${FLEET_HOST}:3101/api" # comment',
                        "NEXUS_HOST_ID='node-fleet-01'",
                        f'NEXUS_REPO_DIR="{td}/repo"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            env1: dict[str, str] = {"NEXUS_FLEET_ENV": str(env_file)}
            reconcile_mod.load_fleet_env_defaults(env=env1)
            self.assertEqual(env1["NEBULA_API_BASE"], "http://nebula.fleet.invalid:3101/api")
            self.assertEqual(env1["NEXUS_HOST_ID"], "node-fleet-01")
            self.assertEqual(env1["NEXUS_REPO_DIR"], f"{td}/repo")

            # Explicit env var wins over fleet.env
            env2: dict[str, str] = {
                "NEXUS_FLEET_ENV": str(env_file),
                "NEBULA_API_BASE": "http://override.fleet.invalid:3101/api",
            }
            reconcile_mod.load_fleet_env_defaults(env=env2)
            self.assertEqual(env2["NEBULA_API_BASE"], "http://override.fleet.invalid:3101/api")
            self.assertEqual(env2["NEXUS_HOST_ID"], "node-fleet-01")

            # NEXUS_NO_FLEET_ENV=1 disables loading completely
            env3: dict[str, str] = {
                "NEXUS_FLEET_ENV": str(env_file),
                "NEXUS_NO_FLEET_ENV": "1",
            }
            promote_mod.load_fleet_env_defaults(env=env3)
            self.assertNotIn("NEBULA_API_BASE", env3)
            self.assertEqual(promote_mod.resolve_api_base(env3), "http://localhost:3101/api")

            # NEBULA_URL fallback appends /api
            env4 = {"NEBULA_URL": "http://nebula.fleet.invalid:3101"}
            self.assertEqual(
                reconcile_mod.resolve_api_base(env4),
                "http://nebula.fleet.invalid:3101/api",
            )


class TestWaveAndDagPlanning(unittest.TestCase):
    def test_wave_order_and_topological_sort(self) -> None:
        specs = [
            _spec("worker-a", wave=3, deps=["api-b"]),
            _spec("ui-a", wave=2, deps=["api-b"]),
            _spec("api-c", wave=1, deps=["api-b", "postgres-external"]),
            _spec("api-b", wave=1, deps=["api-a"]),
            _spec("api-a", wave=1, deps=["db-check"]),
            _spec("db-check", wave=0),
            _spec("disabled-svc", wave=1, enabled=False),
        ]
        plans = reconcile_mod.plan_waves(specs)
        self.assertEqual([w.wave for w in plans], [0, 1, 2, 3])
        self.assertEqual([s["serviceName"] for s in plans[0].specs], ["db-check"])
        self.assertEqual([s["serviceName"] for s in plans[1].specs], ["api-a", "api-b", "api-c"])
        self.assertEqual([s["serviceName"] for s in plans[2].specs], ["ui-a"])
        self.assertEqual([s["serviceName"] for s in plans[3].specs], ["worker-a"])

    def test_cycle_detection_and_backward_wave_edge(self) -> None:
        cycle_specs = [
            _spec("svc-a", wave=1, deps=["svc-b"]),
            _spec("svc-b", wave=1, deps=["svc-a"]),
        ]
        with self.assertRaises(reconcile_mod.DependencyCycleError):
            reconcile_mod.plan_waves(cycle_specs)

        self_dep = [_spec("svc-self", wave=1, deps=["svc-self"])]
        with self.assertRaises(reconcile_mod.DependencyCycleError):
            reconcile_mod.plan_waves(self_dep)

        backward_wave = [
            _spec("api-early", wave=1, deps=["ui-later"]),
            _spec("ui-later", wave=2),
        ]
        with self.assertRaises(reconcile_mod.DependencyCycleError):
            reconcile_mod.plan_waves(backward_wave)

    def test_safe_build_command_parser(self) -> None:
        with tempfile.TemporaryDirectory(prefix="build-cmd-test-") as td:
            repo = Path(td)
            (repo / "angular" / "barbie").mkdir(parents=True)
            steps = reconcile_mod.parse_build_steps(
                "cd angular/barbie && npm ci && npm run build", repo
            )
            self.assertEqual(len(steps), 2)
            self.assertEqual(steps[0][0], ["npm", "ci"])
            self.assertEqual(steps[0][1], (repo / "angular" / "barbie").resolve())
            self.assertEqual(steps[1][0], ["npm", "run", "build"])

            for bad in (
                "npm ci; rm -rf .",
                "npm ci | cat",
                "echo $(whoami)",
                "cd ../../etc && ls",
            ):
                with self.assertRaises(reconcile_mod.BuildCommandError):
                    reconcile_mod.parse_build_steps(bad, repo)


class TestReconcileHostModesAndLocks(unittest.TestCase):
    def _make_config(self, tmpdir: Path, **overrides) -> Any:
        state_dir = tmpdir / "state"
        repo_dir = tmpdir / "repo"
        repo_dir.mkdir(exist_ok=True)
        kwargs = {
            "api_base": API_BASE,
            "repo_dir": repo_dir,
            "host_id": "node-alpha",
            "state_dir": state_dir,
            "lock_path": state_dir / "reconcile.lock",
            "halt_marker_path": state_dir / "halt.marker",
            "mode": "reconcile",
            "drain_timeout_sec": 30.0,
            "drain_poll_interval_sec": 10.0,
            "health_interval_sec": 1.0,
            "allow_self_update": False,
        }
        kwargs.update(overrides)
        return reconcile_mod.ReconcileConfig(**kwargs)

    def test_check_mode_current_vs_drift_and_zero_mutations(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reconcile-check-") as td:
            tmp = Path(td)
            specs = [_spec("nebula-srv", wave=1, unit_name="nebula-srv.service")]

            # 1. Current -> exit 0
            status_current = _make_release_status(
                services=[
                    {
                        "name": "nebula-srv",
                        "hosts": [{"host": "node-alpha", "status": "current", "runningSha": NEW_SHA}],
                    }
                ]
            )
            http = ScriptedHttpClient(
                lambda m, u, b, h: (200, status_current)
                if "/fleet/release-status" in u
                else (200, {"items": specs, "total": 1}),
                reconcile_mod.HttpResponse,
            )
            deps = reconcile_mod.ReconcileDeps(
                http_client=http,
                git_runner=lambda args, repo, timeout=60.0: reconcile_mod.CommandResult(0, NEW_SHA),
            )
            code, summary = reconcile_mod.reconcile_host(
                self._make_config(tmp, mode="check"), deps=deps
            )
            self.assertEqual(code, reconcile_mod.EXIT_OK)
            self.assertEqual(summary["status"], "current")
            self.assertTrue(all(c["method"] == "GET" for c in http.calls))

            # 2. Drift -> exit 10
            status_drift = _make_release_status(
                services=[
                    {
                        "name": "nebula-srv",
                        "hosts": [{"host": "node-alpha", "status": "drifted", "runningSha": OLD_SHA}],
                    }
                ]
            )
            http2 = ScriptedHttpClient(
                lambda m, u, b, h: (200, status_drift)
                if "/fleet/release-status" in u
                else (200, {"items": specs, "total": 1}),
                reconcile_mod.HttpResponse,
            )
            deps2 = reconcile_mod.ReconcileDeps(
                http_client=http2,
                git_runner=lambda args, repo, timeout=60.0: reconcile_mod.CommandResult(0, OLD_SHA),
            )
            code2, summary2 = reconcile_mod.reconcile_host(
                self._make_config(tmp, mode="check"), deps=deps2
            )
            self.assertEqual(code2, reconcile_mod.EXIT_DRIFT)
            self.assertEqual(summary2["status"], "drifted")
            self.assertEqual(summary2["driftedServices"][0]["service"], "nebula-srv")
            self.assertTrue(all(c["method"] == "GET" for c in http2.calls))

    def test_dry_run_prints_full_dag_without_mutations(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reconcile-dryrun-") as td:
            tmp = Path(td)
            specs = [
                _spec("worker-x", wave=3, deps=["api-b"], unit_name="worker-x.service"),
                _spec("api-b", wave=1, deps=["api-a"], unit_name="api-b.service"),
                _spec("api-a", wave=1, unit_name="api-a.service"),
            ]
            status_payload = _make_release_status(services=[])
            http = ScriptedHttpClient(
                lambda m, u, b, h: (200, status_payload)
                if "/fleet/release-status" in u
                else (200, {"items": specs, "total": len(specs)}),
                reconcile_mod.HttpResponse,
            )
            cmd_calls: list[list[str]] = []
            deps = reconcile_mod.ReconcileDeps(
                http_client=http,
                cmd_runner=lambda argv, **kw: (cmd_calls.append(list(argv)), reconcile_mod.CommandResult(0))[1],
                git_runner=lambda args, repo, timeout=60.0: reconcile_mod.CommandResult(0, OLD_SHA),
            )
            code, summary = reconcile_mod.reconcile_host(
                self._make_config(tmp, mode="dry-run"), deps=deps
            )
            self.assertEqual(code, reconcile_mod.EXIT_OK)
            self.assertEqual(summary["status"], "dry_run")
            self.assertEqual([w["wave"] for w in summary["waves"]], [1, 3])
            self.assertEqual(
                [s["service"] for s in summary["waves"][0]["services"]],
                ["api-a", "api-b"],
            )
            self.assertTrue(summary["waves"][1]["services"][0]["requiresDrain"])
            self.assertEqual(cmd_calls, [])
            self.assertTrue(all(c["method"] == "GET" for c in http.calls))

    def test_flock_contention_returns_exit_3_without_side_effects(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reconcile-lock-") as td:
            tmp = Path(td)
            cfg = self._make_config(tmp, mode="reconcile")
            cfg.lock_path.parent.mkdir(parents=True, exist_ok=True)
            holder_fd = os.open(str(cfg.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                http_called = []
                http = ScriptedHttpClient(
                    lambda m, u, b, h: (http_called.append(u), (200, {}))[1],
                    reconcile_mod.HttpResponse,
                )
                code, summary = reconcile_mod.reconcile_host(
                    cfg, deps=reconcile_mod.ReconcileDeps(http_client=http)
                )
                self.assertEqual(code, reconcile_mod.EXIT_LOCK_BUSY)
                self.assertEqual(summary["status"], "lock_busy")
                self.assertEqual(http_called, [])
            finally:
                fcntl.flock(holder_fd, fcntl.LOCK_UN)
                os.close(holder_fd)

    def test_drain_status_fail_closed_and_drain_timeout_halt(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reconcile-drain-") as td:
            tmp = Path(td)
            clock = FakeClock()
            specs = [
                _spec(
                    "nexus-execution-worker",
                    wave=3,
                    unit_name="nexus-execution-worker.service",
                    drain_metadata={"requiresDrain": True, "timeoutSeconds": 20},
                )
            ]
            status_payload = _make_release_status(services=[])

            def responder(method: str, url: str, body: Any, headers: dict[str, str]):
                if "/fleet/release-status" in url:
                    return 200, status_payload
                if "/fleet/service-specs" in url:
                    return 200, {"items": specs, "total": 1}
                if "/fleet/hosts/" in url and "/receipts" in url:
                    return 200, {"items": [], "total": 0}
                if "/fleet/drain-status" in url:
                    # First poll: active blockers; subsequent poll: 503 fail-closed
                    if len(clock.sleeps) == 0:
                        return 200, {
                            "checkedAt": "2026-12-29T06:00:00Z",
                            "safeToDrain": False,
                            "activeHarnessJobs": 1,
                            "activeAttempts": 0,
                            "activeLeases": 1,
                            "staleLeases": 0,
                            "totalBlockers": 2,
                            "blockers": ["1 active harness job(s)", "1 active execution lease(s)"],
                        }
                    return 503, {"error": "service_unavailable", "message": "db down", "safeToDrain": False}
                if method == "POST" and url.endswith("/fleet/receipts"):
                    return 201, {"createdCount": 1, "replayedCount": 0, "receipts": []}
                if method == "POST" and url.endswith("/halt"):
                    return 200, {"id": RELEASE_ID, "state": "halted", "haltedReason": body["reason"]}
                raise AssertionError(f"Unexpected call {method} {url}")

            http = ScriptedHttpClient(responder, reconcile_mod.HttpResponse)
            cmd_calls: list[list[str]] = []
            deps = reconcile_mod.ReconcileDeps(
                http_client=http,
                cmd_runner=lambda argv, **kw: (cmd_calls.append(list(argv)), reconcile_mod.CommandResult(0))[1],
                git_runner=lambda args, repo, timeout=60.0: reconcile_mod.CommandResult(0, NEW_SHA),
                sleep_fn=clock.sleep,
                now_fn=clock.now,
            )
            code, summary = reconcile_mod.reconcile_host(
                self._make_config(tmp, mode="reconcile", drain_timeout_sec=20.0, drain_poll_interval_sec=10.0),
                deps=deps,
            )
            self.assertEqual(code, reconcile_mod.EXIT_FAILED)
            self.assertEqual(summary["status"], "halted_on_failure")
            self.assertEqual(summary["failed"]["outcome"], "drain_timeout")
            self.assertEqual(cmd_calls, [], "must never restart service when drain fails")

            receipt_posts = [c for c in http.calls if c["method"] == "POST" and c["url"].endswith("/fleet/receipts")]
            self.assertEqual(len(receipt_posts), 1)
            self.assertIn("Idempotency-Key", receipt_posts[0]["headers"])
            self.assertEqual(receipt_posts[0]["body"]["services"][0]["outcome"], "drain_timeout")
            self.assertIs(receipt_posts[0]["body"]["services"][0]["drainedOk"], False)

            halt_posts = [c for c in http.calls if c["method"] == "POST" and c["url"].endswith("/halt")]
            self.assertEqual(len(halt_posts), 1)
            self.assertIn("drain_timeout", halt_posts[0]["body"]["reason"])

    def test_halt_on_failure_circuit_breaker_and_batch_receipt_shape(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reconcile-halt-") as td:
            tmp = Path(td)
            clock = FakeClock()
            specs = [
                _spec(
                    "api-a",
                    wave=1,
                    unit_name="api-a.service",
                    health_url="http://localhost:3101/health",
                    contract_probe={"method": "GET", "path": "/api/health", "expectStatus": 200},
                ),
                _spec(
                    "api-b",
                    wave=1,
                    deps=["api-a"],
                    unit_name="api-b.service",
                    health_url="http://localhost:3102/health",
                    health_retries=2,
                    restart_policy="halt_on_failure",
                ),
                _spec("api-c", wave=1, deps=["api-b"], unit_name="api-c.service"),
                _spec("ui-a", wave=2, unit_name="ui-a.service"),
            ]
            status_payload = _make_release_status(services=[])

            def responder(method: str, url: str, body: Any, headers: dict[str, str]):
                if "/fleet/release-status" in url:
                    return 200, status_payload
                if "/fleet/service-specs" in url:
                    return 200, {"items": specs, "total": len(specs)}
                if "/fleet/hosts/" in url and "/receipts" in url:
                    return 200, {"items": [], "total": 0}
                if method == "POST" and url.endswith("/fleet/receipts"):
                    return 201, {"createdCount": len(body["services"]), "replayedCount": 0, "receipts": []}
                if method == "POST" and url.endswith("/halt"):
                    return 200, {"id": RELEASE_ID, "state": "halted", "haltedReason": body["reason"]}
                raise AssertionError(f"Unexpected call {method} {url}")

            http = ScriptedHttpClient(responder, reconcile_mod.HttpResponse)
            restarted_units: list[str] = []

            def cmd_runner(argv, **kw):
                if argv[:3] == ["systemctl", "--user", "restart"]:
                    restarted_units.append(argv[3])
                return reconcile_mod.CommandResult(0, stdout="active", duration_ms=15)

            def prober(method: str, url: str, timeout_ms: int):
                if "3102" in url:
                    return reconcile_mod.ProbeResult(ok=False, status_code=503, error="HTTP 503")
                return reconcile_mod.ProbeResult(ok=True, status_code=200, body_json={"status": "ok"})

            deps = reconcile_mod.ReconcileDeps(
                http_client=http,
                cmd_runner=cmd_runner,
                git_runner=lambda args, repo, timeout=60.0: reconcile_mod.CommandResult(0, NEW_SHA),
                health_prober=prober,
                sleep_fn=clock.sleep,
                now_fn=clock.now,
            )
            code, summary = reconcile_mod.reconcile_host(self._make_config(tmp), deps=deps)
            self.assertEqual(code, reconcile_mod.EXIT_FAILED)
            self.assertEqual(summary["status"], "halted_on_failure")
            self.assertEqual(summary["failed"]["service"], "api-b")
            self.assertEqual(summary["failed"]["outcome"], "health_failed")
            self.assertEqual(restarted_units, ["api-a.service", "api-b.service"])

            receipt_posts = [c for c in http.calls if c["method"] == "POST" and c["url"].endswith("/fleet/receipts")]
            self.assertEqual(len(receipt_posts), 1)
            batch = receipt_posts[0]["body"]
            self.assertEqual(batch["releaseId"], RELEASE_ID)
            self.assertEqual(batch["host"], "node-alpha")
            self.assertEqual(batch["attempt"], 1)
            self.assertEqual(batch["wave"], 1)
            self.assertIn("Idempotency-Key", receipt_posts[0]["headers"])
            self.assertEqual([s["service"] for s in batch["services"]], ["api-a", "api-b"])
            self.assertEqual(batch["services"][0]["outcome"], "pass")
            self.assertEqual(batch["services"][1]["outcome"], "health_failed")

            halt_posts = [c for c in http.calls if c["method"] == "POST" and c["url"].endswith("/halt")]
            self.assertEqual(len(halt_posts), 1)
            self.assertIn("api-b", halt_posts[0]["body"]["reason"])

    def test_retry_once_recovers_on_second_attempt_and_completes_wave(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reconcile-retry-") as td:
            tmp = Path(td)
            clock = FakeClock()
            specs = [
                _spec(
                    "flaky-api",
                    wave=1,
                    unit_name="flaky-api.service",
                    health_url="http://localhost:3199/health",
                    health_retries=1,
                    restart_policy="retry_once",
                ),
                _spec(
                    "manual-svc",
                    wave=1,
                    restart_policy="manual",
                ),
            ]
            status_payload = _make_release_status(services=[])

            def responder(method: str, url: str, body: Any, headers: dict[str, str]):
                if "/fleet/release-status" in url:
                    return 200, status_payload
                if "/fleet/service-specs" in url:
                    return 200, {"items": specs, "total": len(specs)}
                if "/fleet/hosts/" in url and "/receipts" in url:
                    return 200, {"items": [], "total": 0}
                if method == "POST" and url.endswith("/fleet/receipts"):
                    return 201, {"createdCount": len(body["services"]), "replayedCount": 0, "receipts": []}
                if method == "POST" and url.endswith("/halt"):
                    raise AssertionError("retry_once recovered on attempt 2 and must not halt")
                raise AssertionError(f"Unexpected call {method} {url}")

            http = ScriptedHttpClient(responder, reconcile_mod.HttpResponse)
            probe_calls = {"n": 0}

            def prober(method: str, url: str, timeout_ms: int):
                probe_calls["n"] += 1
                if probe_calls["n"] == 1:
                    return reconcile_mod.ProbeResult(ok=False, status_code=503, error="HTTP 503")
                return reconcile_mod.ProbeResult(ok=True, status_code=200, body_json={"ok": True})

            deps = reconcile_mod.ReconcileDeps(
                http_client=http,
                cmd_runner=lambda argv, **kw: reconcile_mod.CommandResult(0, stdout="active", duration_ms=10),
                git_runner=lambda args, repo, timeout=60.0: reconcile_mod.CommandResult(0, NEW_SHA),
                health_prober=prober,
                sleep_fn=clock.sleep,
                now_fn=clock.now,
            )
            code, summary = reconcile_mod.reconcile_host(self._make_config(tmp), deps=deps)
            self.assertEqual(code, reconcile_mod.EXIT_OK)
            self.assertEqual(summary["status"], "reconciled")

            receipt_posts = [c for c in http.calls if c["method"] == "POST" and c["url"].endswith("/fleet/receipts")]
            # Batch 1: flaky-api attempt=1 health_failed; Batch 2: flaky-api attempt=2 pass;
            # Batch 3: manual-svc attempt=1 skipped
            self.assertEqual(len(receipt_posts), 3)
            self.assertEqual(receipt_posts[0]["body"]["attempt"], 1)
            self.assertEqual(receipt_posts[0]["body"]["services"][0]["outcome"], "health_failed")
            self.assertEqual(receipt_posts[1]["body"]["attempt"], 2)
            self.assertEqual(receipt_posts[1]["body"]["services"][0]["outcome"], "pass")
            self.assertEqual(receipt_posts[2]["body"]["services"][0]["service"], "manual-svc")
            self.assertEqual(receipt_posts[2]["body"]["services"][0]["outcome"], "skipped")

    def test_single_hop_self_update_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reconcile-selfupd-") as td:
            tmp = Path(td)
            live_script = tmp / "nexus-reconcile-host.py"
            live_script.write_text("#!/usr/bin/env python3\nprint('v1')\n", encoding="utf-8")
            candidate_src = "#!/usr/bin/env python3\nprint('v2')\n"
            candidate_sha256 = hashlib.sha256(candidate_src.encode("utf-8")).hexdigest()

            specs = [_spec("nebula-srv", wave=1, unit_name="nebula-srv.service")]
            status_payload = _make_release_status(
                services=[],
                wave_policy={"runnerSha256": candidate_sha256},
            )

            def responder(method: str, url: str, body: Any, headers: dict[str, str]):
                if "/fleet/release-status" in url:
                    return 200, status_payload
                if "/fleet/service-specs" in url:
                    return 200, {"items": specs, "total": 1}
                if "/fleet/hosts/" in url and "/receipts" in url:
                    return 200, {"items": [], "total": 0}
                if method == "POST" and url.endswith("/fleet/receipts"):
                    return 201, {"createdCount": 1, "replayedCount": 0, "receipts": []}
                if method == "POST" and url.endswith("/halt"):
                    return 200, {"id": RELEASE_ID, "state": "halted", "haltedReason": body["reason"]}
                raise AssertionError(f"Unexpected call {method} {url}")

            # 1. Depth 0 -> verifies, compiles, smoke-checks, replaces atomically, re-execs with DEPTH=1
            http1 = ScriptedHttpClient(responder, reconcile_mod.HttpResponse)
            exec_invocations: list[tuple[list[str], dict[str, str]]] = []

            def git_runner(args, repo, timeout=60.0):
                if args[:2] == ["rev-parse", "HEAD"]:
                    return reconcile_mod.CommandResult(0, OLD_SHA)
                if args[:2] == ["rev-parse", "--verify"]:
                    return reconcile_mod.CommandResult(0, NEW_SHA)
                if args[0] == "show":
                    return reconcile_mod.CommandResult(0, candidate_src)
                return reconcile_mod.CommandResult(0, "")

            deps1 = reconcile_mod.ReconcileDeps(
                http_client=http1,
                cmd_runner=lambda argv, **kw: reconcile_mod.CommandResult(0, stdout='{"status":"drifted"}'),
                git_runner=git_runner,
                exec_fn=lambda argv, env: exec_invocations.append((list(argv), dict(env))),
                script_path=live_script,
            )
            cfg1 = self._make_config(tmp, allow_self_update=True, reconcile_depth=0)
            code1, summary1 = reconcile_mod.reconcile_host(cfg1, deps=deps1, raw_argv=["--scheduled"])
            self.assertEqual(code1, reconcile_mod.EXIT_OK)
            self.assertEqual(summary1["status"], "self_updated_reexec")
            self.assertEqual(live_script.read_text(encoding="utf-8"), candidate_src)
            self.assertEqual(len(exec_invocations), 1)
            self.assertEqual(exec_invocations[0][1]["NEXUS_RECONCILE_DEPTH"], "1")
            self.assertEqual(exec_invocations[0][0][-1], "--scheduled")

            # 2. Depth 1 with STILL-mismatching script -> refuses recursion, emits self_update_failed & halts!
            live_script.write_text("#!/usr/bin/env python3\nprint('stale')\n", encoding="utf-8")
            http2 = ScriptedHttpClient(responder, reconcile_mod.HttpResponse)
            exec_invocations2: list[Any] = []
            deps2 = reconcile_mod.ReconcileDeps(
                http_client=http2,
                cmd_runner=lambda argv, **kw: reconcile_mod.CommandResult(0),
                git_runner=git_runner,
                exec_fn=lambda argv, env: exec_invocations2.append(argv),
                script_path=live_script,
            )
            cfg2 = self._make_config(tmp, allow_self_update=True, reconcile_depth=1)
            code2, summary2 = reconcile_mod.reconcile_host(cfg2, deps=deps2)
            self.assertEqual(code2, reconcile_mod.EXIT_FAILED)
            self.assertEqual(summary2["status"], "self_update_failed")
            self.assertEqual(exec_invocations2, [])
            receipt_posts = [c for c in http2.calls if c["method"] == "POST" and c["url"].endswith("/fleet/receipts")]
            self.assertEqual(receipt_posts[0]["body"]["services"][0]["outcome"], "self_update_failed")
            halt_posts = [c for c in http2.calls if c["method"] == "POST" and c["url"].endswith("/halt")]
            self.assertEqual(len(halt_posts), 1)

            # 3. Bad syntax candidate at depth 0 -> retains old runner untouched, emits self_update_failed
            original = "#!/usr/bin/env python3\nprint('keep-me')\n"
            live_script.write_text(original, encoding="utf-8")
            bad_candidate = "def broken(:\n"
            http3 = ScriptedHttpClient(responder, reconcile_mod.HttpResponse)

            def bad_git_runner(args, repo, timeout=60.0):
                if args[0] == "show":
                    return reconcile_mod.CommandResult(0, bad_candidate)
                return git_runner(args, repo, timeout=timeout)

            status_no_pin = _make_release_status(services=[], wave_policy={})
            http3.responder = lambda m, u, b, h: (
                (200, status_no_pin) if "/fleet/release-status" in u else responder(m, u, b, h)
            )
            deps3 = reconcile_mod.ReconcileDeps(
                http_client=http3,
                git_runner=bad_git_runner,
                script_path=live_script,
            )
            code3, summary3 = reconcile_mod.reconcile_host(
                self._make_config(tmp, allow_self_update=True, reconcile_depth=0),
                deps=deps3,
            )
            self.assertEqual(code3, reconcile_mod.EXIT_FAILED)
            self.assertEqual(summary3["status"], "self_update_failed")
            self.assertEqual(live_script.read_text(encoding="utf-8"), original)

    def test_local_halt_marker_and_remote_halt_refuse_work(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reconcile-markers-") as td:
            tmp = Path(td)
            cfg = self._make_config(tmp)
            cfg.halt_marker_path.parent.mkdir(parents=True, exist_ok=True)
            cfg.halt_marker_path.write_text(json.dumps({"reason": "operator freeze"}), encoding="utf-8")

            code, summary = reconcile_mod.reconcile_host(cfg, deps=reconcile_mod.ReconcileDeps())
            self.assertEqual(code, reconcile_mod.EXIT_HALTED)
            self.assertEqual(summary["source"], "local_halt_marker")
            cfg.halt_marker_path.unlink()

            # Remote halt active
            halted_status = _make_release_status(state="halted", halt_active=True, halt_reason="broken wave 1")
            http = ScriptedHttpClient(
                lambda m, u, b, h: (200, halted_status)
                if "/fleet/release-status" in u
                else (200, {"items": [], "total": 0}),
                reconcile_mod.HttpResponse,
            )
            code2, summary2 = reconcile_mod.reconcile_host(
                cfg,
                deps=reconcile_mod.ReconcileDeps(
                    http_client=http,
                    git_runner=lambda args, repo, timeout=60.0: reconcile_mod.CommandResult(0, OLD_SHA),
                ),
            )
            self.assertEqual(code2, reconcile_mod.EXIT_HALTED)
            self.assertEqual(summary2["source"], "control_plane")

    def test_retry_once_exhausted_halts_and_drain_recovers_on_second_poll(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reconcile-edges-") as td:
            tmp = Path(td)

            # 1. retry_once exhausted -> emits attempt 1 & 2 failures + halts
            clock1 = FakeClock()
            specs1 = [
                _spec(
                    "broken-contract",
                    wave=1,
                    unit_name="broken-contract.service",
                    health_url="http://localhost:3188/health",
                    contract_probe={
                        "method": "GET",
                        "path": "/api/status",
                        "expectStatus": 200,
                        "expectJson": {"ready": True},
                    },
                    restart_policy="retry_once",
                ),
                _spec("after-broken", wave=2, unit_name="after-broken.service"),
            ]
            status_payload = _make_release_status(services=[])

            def responder1(method: str, url: str, body: Any, headers: dict[str, str]):
                if "/fleet/release-status" in url:
                    return 200, status_payload
                if "/fleet/service-specs" in url:
                    return 200, {"items": specs1, "total": len(specs1)}
                if "/fleet/hosts/" in url and "/receipts" in url:
                    return 200, {"items": [], "total": 0}
                if method == "POST" and url.endswith("/fleet/receipts"):
                    return 201, {"createdCount": len(body["services"]), "replayedCount": 0, "receipts": []}
                if method == "POST" and url.endswith("/halt"):
                    return 200, {"id": RELEASE_ID, "state": "halted", "haltedReason": body["reason"]}
                raise AssertionError(f"Unexpected call {method} {url}")

            http1 = ScriptedHttpClient(responder1, reconcile_mod.HttpResponse)
            restarted1: list[str] = []

            def cmd1(argv, **kw):
                if argv[:3] == ["systemctl", "--user", "restart"]:
                    restarted1.append(argv[3])
                return reconcile_mod.CommandResult(0, stdout="active", duration_ms=5)

            def probe1(method: str, url: str, timeout_ms: int):
                if url.endswith("/api/status"):
                    return reconcile_mod.ProbeResult(ok=True, status_code=200, body_json={"ready": False})
                return reconcile_mod.ProbeResult(ok=True, status_code=200, body_json={"status": "ok"})

            code1, summary1 = reconcile_mod.reconcile_host(
                self._make_config(tmp),
                deps=reconcile_mod.ReconcileDeps(
                    http_client=http1,
                    cmd_runner=cmd1,
                    git_runner=lambda args, repo, timeout=60.0: reconcile_mod.CommandResult(0, NEW_SHA),
                    health_prober=probe1,
                    sleep_fn=clock1.sleep,
                    now_fn=clock1.now,
                ),
            )
            self.assertEqual(code1, reconcile_mod.EXIT_FAILED)
            self.assertEqual(summary1["failed"]["outcome"], "contract_failed")
            self.assertEqual(restarted1, ["broken-contract.service", "broken-contract.service"])
            rec_posts = [c for c in http1.calls if c["method"] == "POST" and c["url"].endswith("/fleet/receipts")]
            self.assertEqual([c["body"]["attempt"] for c in rec_posts], [1, 2])
            self.assertEqual(
                [c["body"]["services"][0]["outcome"] for c in rec_posts],
                ["contract_failed", "contract_failed"],
            )
            halt_posts = [c for c in http1.calls if c["method"] == "POST" and c["url"].endswith("/halt")]
            self.assertEqual(len(halt_posts), 1)

            # 2. Drain clears on second poll -> wave 3 worker restarts and passes
            clock2 = FakeClock()
            drain_polls = {"n": 0}
            specs2 = [_spec("worker-drain", wave=3, unit_name="worker-drain.service")]

            def responder2(method: str, url: str, body: Any, headers: dict[str, str]):
                if "/fleet/release-status" in url:
                    return 200, status_payload
                if "/fleet/service-specs" in url:
                    return 200, {"items": specs2, "total": 1}
                if "/fleet/hosts/" in url and "/receipts" in url:
                    return 200, {"items": [], "total": 0}
                if "/fleet/drain-status" in url:
                    drain_polls["n"] += 1
                    if drain_polls["n"] == 1:
                        return 200, {
                            "checkedAt": "2026-12-29T06:00:00Z",
                            "safeToDrain": False,
                            "activeHarnessJobs": 1,
                            "activeAttempts": 0,
                            "activeLeases": 0,
                            "staleLeases": 0,
                            "totalBlockers": 1,
                            "blockers": ["1 active harness job(s)"],
                        }
                    return 200, {
                        "checkedAt": "2026-12-29T06:00:10Z",
                        "safeToDrain": True,
                        "activeHarnessJobs": 0,
                        "activeAttempts": 0,
                        "activeLeases": 0,
                        "staleLeases": 0,
                        "totalBlockers": 0,
                        "blockers": [],
                    }
                if method == "POST" and url.endswith("/fleet/receipts"):
                    return 201, {"createdCount": 1, "replayedCount": 0, "receipts": []}
                raise AssertionError(f"Unexpected call {method} {url}")

            http2 = ScriptedHttpClient(responder2, reconcile_mod.HttpResponse)
            code2, summary2 = reconcile_mod.reconcile_host(
                self._make_config(tmp),
                deps=reconcile_mod.ReconcileDeps(
                    http_client=http2,
                    cmd_runner=lambda argv, **kw: reconcile_mod.CommandResult(0, stdout="active", duration_ms=5),
                    git_runner=lambda args, repo, timeout=60.0: reconcile_mod.CommandResult(0, NEW_SHA),
                    sleep_fn=clock2.sleep,
                    now_fn=clock2.now,
                ),
            )
            self.assertEqual(code2, reconcile_mod.EXIT_OK)
            self.assertEqual(summary2["status"], "reconciled")
            self.assertEqual(drain_polls["n"], 2)
            rec2 = [c for c in http2.calls if c["method"] == "POST" and c["url"].endswith("/fleet/receipts")]
            self.assertIs(rec2[0]["body"]["services"][0]["drainedOk"], True)
            self.assertEqual(rec2[0]["body"]["services"][0]["outcome"], "pass")


class TestLoopbackSubprocessEndToEnd(unittest.TestCase):
    def test_executable_clis_over_loopback_http(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import subprocess
        import threading

        posted: list[tuple[str, str, dict[str, Any]]] = []
        specs = [_spec("nebula-srv", wave=1, unit_name="nebula-srv.service")]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code: int, obj: Any) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                if self.path.startswith("/api/fleet/release-status"):
                    self._send(200, _make_release_status(state="approved", desired_sha=NEW_SHA))
                elif self.path.startswith("/api/fleet/service-specs"):
                    self._send(200, {"items": specs, "total": 1})
                else:
                    self._send(404, {"error": "not_found"})

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                posted.append((self.path, self.headers.get("Idempotency-Key", ""), body))
                if self.path == "/api/fleet/releases":
                    self._send(201, {"id": RELEASE_ID, "desiredSha": body["desiredSha"], "state": "draft"})
                elif self.path == f"/api/fleet/releases/{RELEASE_ID}/promote":
                    self._send(200, {"id": RELEASE_ID, "desiredSha": NEW_SHA, "state": "approved"})
                else:
                    self._send(404, {"error": "not_found"})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            api = f"http://127.0.0.1:{srv.server_port}/api"
            with tempfile.TemporaryDirectory(prefix="fleet-cli-e2e-") as td:
                env = {**os.environ, "NEXUS_NO_FLEET_ENV": "1"}
                # 1. nexus-reconcile-host.py --dry-run --json
                r1 = subprocess.run(
                    [
                        str(RECONCILE_PATH),
                        "--dry-run",
                        "--json",
                        "--api-base",
                        api,
                        "--host-id",
                        "node-alpha",
                        "--repo-dir",
                        td,
                        "--state-dir",
                        td,
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r1.returncode, 0, r1.stderr)
                out1 = json.loads(r1.stdout)
                self.assertEqual(out1["status"], "dry_run")
                self.assertEqual(out1["waves"][0]["services"][0]["service"], "nebula-srv")

                # 2. nexus-promote-release.py --sha NEW_SHA --skip-ci-check --no-wait --json
                other_sha = "fedcba9876543210fedcba9876543210fedcba98"
                r2 = subprocess.run(
                    [
                        str(PROMOTE_PATH),
                        "--sha",
                        other_sha,
                        "--skip-ci-check",
                        "--no-wait",
                        "--api-base",
                        api,
                        "--approved-by",
                        "e2e-op",
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(r2.returncode, 0, r2.stderr)
                out2 = json.loads(r2.stdout)
                self.assertEqual(out2["status"], "promoted")
                self.assertEqual(len(posted), 2)
                self.assertTrue(all(idem for _, idem, _ in posted))
        finally:
            srv.shutdown()
            srv.server_close()


class TestPromoteReleaseCli(unittest.TestCase):
    def _cfg(self, tmpdir: Path, **overrides) -> Any:
        kwargs = {
            "api_base": API_BASE,
            "repo_dir": tmpdir,
            "sha": NEW_SHA,
            "approved_by": "devops-op",
            "reason": "Promote main to the lab",
            "timeout_sec": 30.0,
            "poll_interval_sec": 10.0,
        }
        kwargs.update(overrides)
        return promote_mod.PromoteConfig(**kwargs)

    def test_already_current_exits_0_idempotently_with_zero_posts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="promote-current-") as td:
            current_status = _make_release_status(
                state="running",
                desired_sha=NEW_SHA,
                running={
                    "state": "RUNNING",
                    "desiredHosts": 3,
                    "reportedHosts": 3,
                    "healthyHosts": 3,
                    "failedHosts": 0,
                    "lastReceiptAt": "2026-12-29T06:00:00Z",
                },
            )
            http = ScriptedHttpClient(
                lambda m, u, b, h: (200, current_status),
                promote_mod.HttpResponse,
            )
            deps = promote_mod.PromoteDeps(
                http_client=http,
                ci_checker=lambda repo, sha, br: promote_mod.CiCheckResult(True, "pass", "9001"),
            )
            code, summary = promote_mod.promote_release(self._cfg(Path(td)), deps=deps)
            self.assertEqual(code, promote_mod.EXIT_OK)
            self.assertEqual(summary["status"], "already-reconciled")
            self.assertTrue(all(c["method"] == "GET" for c in http.calls))

    def test_create_promote_poll_exit_0_halt_exit_2_timeout_exit_3(self) -> None:
        with tempfile.TemporaryDirectory(prefix="promote-flow-") as td:
            tmp = Path(td)

            # 1. Happy path: create -> promote -> poll partial -> poll healthy -> exit 0
            clock1 = FakeClock()
            poll_idx = {"n": 0}

            def responder_ok(method: str, url: str, body: Any, headers: dict[str, str]):
                if method == "GET" and "releaseId=current" in url:
                    return 200, _make_release_status(state="succeeded", desired_sha=OLD_SHA)
                if method == "POST" and url.endswith("/fleet/releases"):
                    self.assertIn("Idempotency-Key", headers)
                    return 201, {"id": RELEASE_ID, "desiredSha": NEW_SHA, "state": "draft"}
                if method == "POST" and url.endswith(f"/fleet/releases/{RELEASE_ID}/promote"):
                    self.assertIn("Idempotency-Key", headers)
                    self.assertEqual(body["expectedSourceSha"], NEW_SHA)
                    self.assertEqual(body["approvedBy"], "devops-op")
                    return 200, {"id": RELEASE_ID, "desiredSha": NEW_SHA, "state": "approved"}
                if method == "GET" and f"releaseId={RELEASE_ID}" in url:
                    poll_idx["n"] += 1
                    if poll_idx["n"] == 1:
                        return 200, _make_release_status(
                            state="running",
                            desired_sha=NEW_SHA,
                            running={"state": "PARTIAL", "desiredHosts": 2, "reportedHosts": 1, "healthyHosts": 1, "failedHosts": 0},
                        )
                    return 200, _make_release_status(
                        state="running",
                        desired_sha=NEW_SHA,
                        running={"state": "RUNNING", "desiredHosts": 2, "reportedHosts": 2, "healthyHosts": 2, "failedHosts": 0},
                    )
                raise AssertionError(f"Unexpected call {method} {url}")

            http1 = ScriptedHttpClient(responder_ok, promote_mod.HttpResponse)
            deps1 = promote_mod.PromoteDeps(
                http_client=http1,
                git_runner=lambda args, repo, timeout=60.0: promote_mod.CommandResult(0, NEW_SHA),
                ci_checker=lambda repo, sha, br: promote_mod.CiCheckResult(True, "pass", "ci-42"),
                sleep_fn=clock1.sleep,
                now_fn=clock1.now,
            )
            code1, summary1 = promote_mod.promote_release(
                self._cfg(tmp, sha=None, min_migration="V246__deploy_release_control_plane"),
                deps=deps1,
            )
            self.assertEqual(code1, promote_mod.EXIT_OK)
            self.assertEqual(summary1["status"], "succeeded")
            self.assertEqual(poll_idx["n"], 2)

            # 2. Halt during poll -> exit 2
            clock2 = FakeClock()

            def responder_halt(method: str, url: str, body: Any, headers: dict[str, str]):
                if method == "GET" and f"releaseId={RELEASE_ID}" in url:
                    return 200, _make_release_status(
                        state="halted",
                        desired_sha=NEW_SHA,
                        halt_active=True,
                        halt_reason="wave 1 health_failed",
                        running={"state": "HALTED", "desiredHosts": 2, "reportedHosts": 1, "healthyHosts": 0, "failedHosts": 1},
                    )
                return responder_ok(method, url, body, headers)

            http2 = ScriptedHttpClient(responder_halt, promote_mod.HttpResponse)
            deps2 = promote_mod.PromoteDeps(
                http_client=http2,
                ci_checker=lambda repo, sha, br: promote_mod.CiCheckResult(True, "pass", "ci-43"),
                sleep_fn=clock2.sleep,
                now_fn=clock2.now,
            )
            code2, summary2 = promote_mod.promote_release(self._cfg(tmp), deps=deps2)
            self.assertEqual(code2, promote_mod.EXIT_HALTED_OR_FAILED)
            self.assertEqual(summary2["status"], "halted_or_failed")

            # 3. Poll timeout -> exit 3
            clock3 = FakeClock()

            def responder_timeout(method: str, url: str, body: Any, headers: dict[str, str]):
                if method == "GET" and f"releaseId={RELEASE_ID}" in url:
                    return 200, _make_release_status(
                        state="running",
                        desired_sha=NEW_SHA,
                        running={"state": "PARTIAL", "desiredHosts": 2, "reportedHosts": 1, "healthyHosts": 1, "failedHosts": 0},
                    )
                return responder_ok(method, url, body, headers)

            http3 = ScriptedHttpClient(responder_timeout, promote_mod.HttpResponse)
            deps3 = promote_mod.PromoteDeps(
                http_client=http3,
                ci_checker=lambda repo, sha, br: promote_mod.CiCheckResult(True, "pass", "ci-44"),
                sleep_fn=clock3.sleep,
                now_fn=clock3.now,
            )
            code3, summary3 = promote_mod.promote_release(
                self._cfg(tmp, timeout_sec=20.0, poll_interval_sec=10.0), deps=deps3
            )
            self.assertEqual(code3, promote_mod.EXIT_TIMEOUT)
            self.assertEqual(summary3["status"], "timeout")

    def test_ci_failure_blocks_and_halt_rollback_modes_work(self) -> None:
        with tempfile.TemporaryDirectory(prefix="promote-actions-") as td:
            tmp = Path(td)

            # CI failure blocks before any HTTP call
            http_ci = ScriptedHttpClient(
                lambda m, u, b, h: (_ for _ in ()).throw(AssertionError("should not call API on CI failure")),
                promote_mod.HttpResponse,
            )
            deps_ci = promote_mod.PromoteDeps(
                http_client=http_ci,
                ci_checker=lambda repo, sha, br: promote_mod.CiCheckResult(False, "failed", detail="ci red"),
            )
            code_ci, summary_ci = promote_mod.promote_release(self._cfg(tmp), deps=deps_ci)
            self.assertEqual(code_ci, promote_mod.EXIT_ERROR)
            self.assertEqual(summary_ci["status"], "ci_failed")

            # --halt
            http_halt = ScriptedHttpClient(
                lambda m, u, b, h: (200, {"id": RELEASE_ID, "state": "halted", "haltedReason": b["reason"]}),
                promote_mod.HttpResponse,
            )
            code_h, summary_h = promote_mod.promote_release(
                self._cfg(tmp, halt_release_id=RELEASE_ID, reason="emergency stop"),
                deps=promote_mod.PromoteDeps(http_client=http_halt),
            )
            self.assertEqual(code_h, promote_mod.EXIT_OK)
            self.assertEqual(summary_h["status"], "halted")
            self.assertIn("Idempotency-Key", http_halt.calls[0]["headers"])

            # --rollback --no-wait
            http_rb = ScriptedHttpClient(
                lambda m, u, b, h: (201, {"id": ROLLBACK_RELEASE_ID, "desiredSha": OLD_SHA, "state": "approved"}),
                promote_mod.HttpResponse,
            )
            code_rb, summary_rb = promote_mod.promote_release(
                self._cfg(tmp, rollback_release_id=RELEASE_ID, no_wait=True, reason="regressions"),
                deps=promote_mod.PromoteDeps(http_client=http_rb),
            )
            self.assertEqual(code_rb, promote_mod.EXIT_OK)
            self.assertEqual(summary_rb["status"], "rollback_promoted")
            self.assertEqual(summary_rb["releaseId"], ROLLBACK_RELEASE_ID)
            self.assertTrue(http_rb.calls[0]["body"]["autoApprove"])

            # CLI main() JSON output test with --skip-ci-check --check-only
            buf = io.StringIO()
            http_cli = ScriptedHttpClient(
                lambda m, u, b, h: (200, _make_release_status(state="draft", desired_sha=OLD_SHA)),
                promote_mod.HttpResponse,
            )
            with redirect_stdout(buf):
                rc = promote_mod.main(
                    [
                        "--sha",
                        NEW_SHA,
                        "--skip-ci-check",
                        "--check-only",
                        "--api-base",
                        API_BASE,
                        "--json",
                    ],
                    deps=promote_mod.PromoteDeps(http_client=http_cli),
                )
            self.assertEqual(rc, promote_mod.EXIT_OK)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["status"], "check_only")


class TestStaticHygiene(unittest.TestCase):
    def test_no_hardcoded_tmp_or_private_ipv4_literals(self) -> None:
        this_file = Path(__file__).resolve()
        tmp_prefix = chr(47) + "tmp" + chr(47)
        tmp_pat = re.compile(r"""["']""" + re.escape(tmp_prefix))
        private_ip_pat = re.compile(r"\b(?:192\.168|10\.\d{1,3})\.\d{1,3}\.\d{1,3}\b")
        for path in (RECONCILE_PATH, PROMOTE_PATH, this_file):
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(
                tmp_pat.search(text),
                f"{path.name} must not contain hardcoded temporary directory literals",
            )
            self.assertIsNone(
                private_ip_pat.search(text),
                f"{path.name} must not contain hardcoded RFC 1918 IPv4 literals",
            )


if __name__ == "__main__":
    unittest.main()
