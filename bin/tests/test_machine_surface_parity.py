"""Hermetic tests for the machine-surface parity suite and host-configurable canaries.

The 2026-12-19 topology reshuffle moved the parity surfaces onto machines:
  iridium    legacy TS incumbents + PostgreSQL
  deuterium  moleculer canary twins
  thallium   JVM nexus-core
  lithium    python services

These tests never touch the network: probes are injected. They pin the host
defaults and prove the canary harness routes remote runs to canary-diff.py
with CANARY_BASE/TWIN_BASE instead of booting a local twin.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parents[2]


def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


msp = _load("machine_surface_parity", REPO / "bin" / "machine_surface_parity.py")
canary_harness = _load("canary_harness", REPO / "moleculer" / "tools" / "canary_harness.py")


def healthy_http(url: str):
    if ":8092/" in url or ":8098/" in url:
        return 200, {"status": "UP", "components": {"db": {"status": "UP"}}}
    if ":3115/" in url or ":8600/" in url:
        return 200, {"status": "ok"}
    return 200, {"status": "ok"}


def healthy_tcp(host: str, port: int):
    return True, ""


def test_machine_defaults_match_the_reshuffle():
    assert msp.IRIDIUM_HOST == "192.168.1.208"
    assert msp.DEUTERIUM_HOST == "192.168.1.121"
    assert msp.THALLIUM_HOST == "192.168.1.131"
    assert msp.LITHIUM_HOST == "192.168.1.153"
    assert msp.IRIDIUM_PG_PORT == 5432
    assert msp.THALLIUM_JVM_PORT == 8092


def test_surface_inventory_covers_every_machine_surface():
    legacy_ports = {p for _n, p, _path in msp.LEGACY_SURFACES}
    assert {3300, 3410, 8100, 3111, 3106, 3420, 3110, 3501, 3500} <= legacy_ports
    assert 4100 in msp.MOLECULER_PORTS and 4501 in msp.MOLECULER_PORTS
    lithium_ports = {p for _n, p, _path, _k, _v in msp.LITHIUM_SURFACES}
    assert lithium_ports == {8098, 3115, 8600}


def test_all_healthy_surfaces_pass():
    report = msp.check_all(tcp=healthy_tcp, http=healthy_http)
    assert report["ok"] is True
    assert report["failed"] == 0
    assert report["total"] == (
        len(msp.LEGACY_SURFACES) + 1 + len(msp.MOLECULER_PORTS)
        + 1 + len(msp.LITHIUM_SURFACES)
    )
    hosts = {c["surface"]: c["host"] for c in report["checks"]}
    assert hosts["legacy:tackle"] == "192.168.1.208"
    assert hosts["db:postgres"] == "192.168.1.208"
    assert hosts["moleculer:4118"] == "192.168.1.121"
    assert hosts["jvm:nexus-core"] == "192.168.1.131"
    assert hosts["python:peb-kernel"] == "192.168.1.153"


def test_one_closed_surface_fails_the_suite():
    def tcp(host, port):
        if host == "192.168.1.121" and port == 4118:
            return False, "connection refused"
        return True, ""

    report = msp.check_all(tcp=tcp, http=healthy_http)
    assert report["ok"] is False
    failed = [c["surface"] for c in report["checks"] if not c["ok"]]
    assert failed == ["moleculer:4118"]


def test_iridium_port_map_redirects_probes_to_tunnel_ports():
    probed = []

    def http(url):
        probed.append(url)
        return healthy_http(url)

    def tcp(host, port):
        probed.append((host, port))
        return True, ""

    report = msp.check_all(
        hosts={"iridium": "127.0.0.1"},
        tcp=tcp,
        http=http,
        iridium_ports={3410: 45001, 5432: 45002},
    )
    assert report["ok"] is True
    assert "http://127.0.0.1:45001/health" in probed
    assert ("127.0.0.1", 45002) in probed
    # Machine port is still reported to the operator.
    tackle = next(c for c in report["checks"] if c["surface"] == "legacy:tackle")
    assert tackle["port"] == 3410


def test_jvm_requires_db_component_up():
    def http(url):
        if ":8092/" in url:
            return 200, {"status": "UP", "components": {"db": {"status": "DOWN"}}}
        return healthy_http(url)

    report = msp.check_all(tcp=healthy_tcp, http=http)
    jvm = next(c for c in report["checks"] if c["surface"] == "jvm:nexus-core")
    assert jvm["ok"] is False
    assert "db=DOWN" in jvm["detail"]


def test_python_health_requires_expected_status_value():
    def http(url):
        if ":3115/" in url:
            return 503, {"status": "degraded"}
        return healthy_http(url)

    report = msp.check_all(tcp=healthy_tcp, http=http)
    sub = next(c for c in report["checks"] if c["surface"] == "python:substance")
    assert sub["ok"] is False


# ── canary harness machine-surface configuration ───────────────────────────

def test_harness_host_env_builds_machine_base_urls(monkeypatch):
    app = {
        "name": "wind",
        "dir": "/tmp",
        "port": 4118,
        "incumbent_port": 3300,
        "has_runner": True,
        "has_diff": True,
        "diff_path": "/tmp/canary-diff.py",
        "command": ["bash", "/tmp/canary-run.sh"],
    }
    monkeypatch.setenv("CANARY_HOST", "192.168.1.208")
    monkeypatch.setenv("TWIN_HOST", "192.168.1.121")
    env = canary_harness.app_env(app)
    assert env["CANARY_BASE"] == "http://192.168.1.208:3300"
    assert env["TWIN_BASE"] == "http://192.168.1.121:4118"
    assert env["DRAFT_URL"] == "http://192.168.1.208:3300"
    assert env["CANARY_REMOTE"] == "1"


def test_harness_cli_host_override_sets_bases(monkeypatch):
    app = {"name": "peb", "dir": "/tmp", "port": 4111, "incumbent_port": 3111}
    monkeypatch.delenv("CANARY_HOST", raising=False)
    monkeypatch.delenv("TWIN_HOST", raising=False)
    env = canary_harness.app_env(
        app, incumbent_host="192.168.1.208", twin_host="192.168.1.121")
    assert env["CANARY_BASE"] == "http://192.168.1.208:3111"
    assert env["TWIN_BASE"] == "http://192.168.1.121:4111"


def test_harness_remote_run_calls_diff_directly(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        demo = root / "moleculer" / "demo" / "tools"
        demo.mkdir(parents=True)
        (root / "moleculer" / "ports.yaml").write_text(
            "canary:\n"
            "  - port: 4199\n"
            '    name: "demo"\n'
            "    incumbent: \"typescript/demo-srv\"\n"
            "    incumbent_port: 3199\n"
        )
        (root / "moleculer" / "demo" / "package.json").write_text("{}")
        (demo / "canary-run.sh").write_text(
            "#!/usr/bin/env bash\nexit 99\n"  # must not run in remote mode
        )
        (demo / "canary-diff.py").write_text(
            "import os\n"
            "print('A=' + os.environ['CANARY_BASE'])\n"
            "print('B=' + os.environ['TWIN_BASE'])\n"
        )
        apps = canary_harness.find_apps(root)
        demo_app = next(a for a in apps if a["name"] == "demo")
        assert demo_app["diff_path"].endswith("canary-diff.py")
        report, code = canary_harness.run_selected(
            root, ["demo"], False,
            incumbent_host="192.168.1.208", twin_host="192.168.1.121",
        )
        assert code == 0, report
        tail = report["results"][0]["output_tail"]
        assert "A=http://192.168.1.208:3199" in tail
        assert "B=http://192.168.1.121:4199" in tail

        # Local mode still boots the canary-run.sh runner.
        report, code = canary_harness.run_selected(root, ["demo"], False)
        assert code == 1
        assert report["results"][0]["exit_code"] == 99
