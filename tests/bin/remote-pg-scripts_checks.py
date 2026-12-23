#!/usr/bin/env python3
"""Hermetic unit tests for remote-PGHOST support across 4 bin/ scripts:
  - bin/import-knowledge-graph.sh
  - bin/embed-knowledge-graph.sh
  - bin/check_pg_logging.py
  - bin/lease-probe.py

No real PostgreSQL, Docker, SSH, or Ollama connections are made.
Verifies:
  1. Backwards-compatible local default when PGHOST is unset or empty
     (docker exec [-i] pgvector_db psql -U pguser -d nexus ...).
  2. Remote PGHOST when host `psql` is on PATH:
     direct `psql -h $PGHOST -p $PGPORT -U $PGUSER -d $PGDATABASE` with
     PGPASSWORD in env, and no local `docker ps` requirement in shell scripts.
  3. Remote PGHOST when host `psql` is NOT on PATH:
     `docker exec -i [-e PGPASSWORD=...] $PG_DOCKER_CONTAINER psql -h ...`.
  4. Custom PGPORT / PGUSER / PGDATABASE / PG_DOCKER_CONTAINER overrides,
     omitting `-e PGPASSWORD=` when PGPASSWORD is unset, and vanadium leg
     isolation in check_pg_logging.py.

Usage:
    python3 tests/bin/remote-pg-scripts_checks.py
    python3 tests/run_all.py bin
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

NEXUS_ROOT = Path(__file__).resolve().parent.parent.parent
IMPORT_SH = NEXUS_ROOT / "bin" / "import-knowledge-graph.sh"
EMBED_SH = NEXUS_ROOT / "bin" / "embed-knowledge-graph.sh"
CHECK_PG_LOGGING_PY = NEXUS_ROOT / "bin" / "check_pg_logging.py"
LEASE_PROBE_PY = NEXUS_ROOT / "bin" / "lease-probe.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _build_hermetic_path(
    bin_dir: Path,
    log_file: Path,
    *,
    include_host_psql: bool,
    docker_running_container: str = "pgvector_db",
    fail_on_docker: bool = False,
) -> Path:
    """Create a minimal PATH directory with stubbed docker/curl/psql."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for util in ("bash", "sh", "grep", "sed", "cat", "tr", "head", "tail", "env"):
        found = shutil.which(util)
        if found:
            target = bin_dir / util
            if not target.exists():
                target.symlink_to(found)

    _make_executable(
        bin_dir / "curl",
        '#!/usr/bin/env bash\necho \'{"models":[{"name":"nomic-embed-text:latest"}]}\'\n',
    )

    py_exe = sys.executable
    docker_stub = f"""#!{py_exe}
import json, os, sys
log_path = {str(log_file)!r}
argv = sys.argv[1:]
stdin_data = "" if sys.stdin.isatty() else sys.stdin.read()
entry = {{
    "cmd": "docker",
    "argv": argv,
    "pgpassword": os.environ.get("PGPASSWORD"),
    "stdin": stdin_data,
}}
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")
if {fail_on_docker!r}:
    sys.stderr.write("unexpected docker invocation\\n")
    sys.exit(99)
if argv and argv[0] == "ps":
    print({docker_running_container!r})
    sys.exit(0)
print("10 entities / 10 emb")
sys.exit(0)
"""
    _make_executable(bin_dir / "docker", docker_stub)

    if include_host_psql:
        psql_stub = f"""#!{py_exe}
import json, os, sys
log_path = {str(log_file)!r}
argv = sys.argv[1:]
stdin_data = "" if sys.stdin.isatty() else sys.stdin.read()
entry = {{
    "cmd": "psql",
    "argv": argv,
    "pgpassword": os.environ.get("PGPASSWORD"),
    "stdin": stdin_data,
}}
with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")
print("10 entities / 10 emb")
sys.exit(0)
"""
        _make_executable(bin_dir / "psql", psql_stub)

    return bin_dir


def _setup_fake_nexus_root(root: Path, log_file: Path) -> None:
    """Create stub files expected by import-knowledge-graph.sh & embed-knowledge-graph.sh."""
    venv_py = root / "python" / "rover" / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    py_exe = sys.executable
    _make_executable(
        venv_py,
        f"""#!{py_exe}
import json, os, sys
entry = {{
    "cmd": "venv_py",
    "argv": sys.argv[1:],
    "nexus_db_dsn": os.environ.get("NEXUS_DB_DSN"),
}}
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")
""",
    )
    (root / "python" / "steward").mkdir(parents=True, exist_ok=True)
    (root / "python" / "steward" / "migrate_graph.py").write_text("# stub\n", encoding="utf-8")
    (root / "sql").mkdir(parents=True, exist_ok=True)
    (root / "sql" / "V083__graph_entities_asset_id_backfill.sql").write_text(
        "SELECT 'v083_backfill';\n", encoding="utf-8"
    )
    (root / "graph").mkdir(parents=True, exist_ok=True)
    (root / "graph" / "nexus-knowledge-graph.json").write_text("{}\n", encoding="utf-8")
    (root / "bin").mkdir(parents=True, exist_ok=True)
    (root / "bin" / "embed_semantic_layers.py").write_text("# stub\n", encoding="utf-8")


def _read_calls(log_file: Path) -> list[dict]:
    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]


def _base_shell_env(path_dir: Path, nexus_root: Path) -> dict[str, str]:
    return {
        "PATH": str(path_dir),
        "HOME": os.environ.get("HOME", "/tmp"),
        "NEXUS_ROOT": str(nexus_root),
    }


def run():
    passed = failed = skipped = 0

    def check(name: str, fn):
        nonlocal passed, failed
        try:
            fn()
            print(f"  [PASS] {name}")
            passed += 1
        except Exception as exc:
            print(f"  [FAIL] {name}: {exc}")
            failed += 1

    # ── 1. bin/import-knowledge-graph.sh ──────────────────────────────────

    def test_import_kg_local_default():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_file = tmp / "calls.jsonl"
            fake_root = tmp / "nexus"
            _setup_fake_nexus_root(fake_root, log_file)
            bin_dir = _build_hermetic_path(tmp / "bin", log_file, include_host_psql=True)
            env = _base_shell_env(bin_dir, fake_root)
            res = subprocess.run(
                ["bash", str(IMPORT_SH), "--skip-embed"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            assert res.returncode == 0, f"rc={res.returncode} stderr={res.stderr}"
            calls = _read_calls(log_file)
            assert not any(c["cmd"] == "psql" for c in calls), calls
            docker_ps = [c for c in calls if c["cmd"] == "docker" and c["argv"][:1] == ["ps"]]
            assert docker_ps, "expected docker ps preflight in local default mode"
            docker_execs = [c for c in calls if c["cmd"] == "docker" and c["argv"][:1] == ["exec"]]
            assert len(docker_execs) == 5, f"expected 5 docker exec calls, got {len(docker_execs)}"
            for c in docker_execs:
                assert c["argv"][:8] == [
                    "exec", "-i", "pgvector_db", "psql", "-U", "pguser", "-d", "nexus"
                ], c["argv"]
            v083_calls = [c for c in docker_execs if "ON_ERROR_STOP=1" in c["argv"]]
            assert len(v083_calls) == 1 and "v083_backfill" in v083_calls[0]["stdin"], v083_calls
            py_calls = [c for c in calls if c["cmd"] == "venv_py"]
            assert py_calls[0]["nexus_db_dsn"] == "postgresql://pguser:pgpass@localhost:5432/nexus", py_calls

    def test_import_kg_remote_host_psql():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_file = tmp / "calls.jsonl"
            fake_root = tmp / "nexus"
            _setup_fake_nexus_root(fake_root, log_file)
            bin_dir = _build_hermetic_path(
                tmp / "bin", log_file, include_host_psql=True, fail_on_docker=True
            )
            env = {
                **_base_shell_env(bin_dir, fake_root),
                "PGHOST": "192.168.1.207",
                "PGPORT": "5433",
                "PGUSER": "nexus_rw",
                "PGDATABASE": "nexus_prod",
                "PGPASSWORD": "secret_pw",
            }
            res = subprocess.run(
                ["bash", str(IMPORT_SH), "--skip-embed"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            assert res.returncode == 0, f"rc={res.returncode} stderr={res.stderr}"
            calls = _read_calls(log_file)
            assert not any(c["cmd"] == "docker" for c in calls), calls
            psql_calls = [c for c in calls if c["cmd"] == "psql"]
            assert len(psql_calls) == 5, f"expected 5 psql calls, got {len(psql_calls)}"
            for c in psql_calls:
                assert c["argv"][:8] == [
                    "-h", "192.168.1.207", "-p", "5433", "-U", "nexus_rw", "-d", "nexus_prod"
                ], c["argv"]
                assert c["pgpassword"] == "secret_pw", c
            v083_calls = [c for c in psql_calls if "ON_ERROR_STOP=1" in c["argv"]]
            assert len(v083_calls) == 1 and "v083_backfill" in v083_calls[0]["stdin"], v083_calls
            py_calls = [c for c in calls if c["cmd"] == "venv_py"]
            assert py_calls[0]["nexus_db_dsn"] == "postgresql://nexus_rw:secret_pw@192.168.1.207:5433/nexus_prod"

    def test_import_kg_remote_docker_fallback():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_file = tmp / "calls.jsonl"
            fake_root = tmp / "nexus"
            _setup_fake_nexus_root(fake_root, log_file)
            bin_dir = _build_hermetic_path(
                tmp / "bin", log_file, include_host_psql=False, docker_running_container="custom_pg"
            )
            env = {
                **_base_shell_env(bin_dir, fake_root),
                "PGHOST": "192.168.1.207",
                "PGPASSWORD": "secret_pw",
                "PG_DOCKER_CONTAINER": "custom_pg",
            }
            res = subprocess.run(
                ["bash", str(IMPORT_SH), "--skip-embed"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            assert res.returncode == 0, f"rc={res.returncode} stderr={res.stderr}"
            calls = _read_calls(log_file)
            docker_execs = [c for c in calls if c["cmd"] == "docker" and c["argv"][:1] == ["exec"]]
            assert len(docker_execs) == 5, docker_execs
            for c in docker_execs:
                assert c["argv"][:14] == [
                    "exec", "-i", "-e", "PGPASSWORD=secret_pw", "custom_pg", "psql",
                    "-h", "192.168.1.207", "-p", "5432", "-U", "pguser", "-d", "nexus",
                ], c["argv"]

    # ── 2. bin/embed-knowledge-graph.sh ───────────────────────────────────

    def test_embed_kg_local_default():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_file = tmp / "calls.jsonl"
            fake_root = tmp / "nexus"
            _setup_fake_nexus_root(fake_root, log_file)
            bin_dir = _build_hermetic_path(tmp / "bin", log_file, include_host_psql=True)
            env = {**_base_shell_env(bin_dir, fake_root), "PGHOST": ""}
            res = subprocess.run(
                ["bash", str(EMBED_SH), "--refresh"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            assert res.returncode == 0, f"rc={res.returncode} stderr={res.stderr}"
            calls = _read_calls(log_file)
            assert not any(c["cmd"] == "psql" for c in calls), calls
            docker_execs = [c for c in calls if c["cmd"] == "docker" and c["argv"][:1] == ["exec"]]
            assert len(docker_execs) == 4, docker_execs
            for c in docker_execs:
                assert c["argv"][:11] == [
                    "exec", "-i", "pgvector_db", "psql", "-U", "pguser", "-d", "nexus",
                    "-t", "-A", "-q",
                ], c["argv"]

    def test_embed_kg_remote_host_psql():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_file = tmp / "calls.jsonl"
            fake_root = tmp / "nexus"
            _setup_fake_nexus_root(fake_root, log_file)
            bin_dir = _build_hermetic_path(
                tmp / "bin", log_file, include_host_psql=True, fail_on_docker=True
            )
            env = {
                **_base_shell_env(bin_dir, fake_root),
                "PGHOST": "192.168.1.207",
                "PGPASSWORD": "pw123",
            }
            res = subprocess.run(
                ["bash", str(EMBED_SH), "--refresh"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            assert res.returncode == 0, f"rc={res.returncode} stderr={res.stderr}"
            calls = _read_calls(log_file)
            assert not any(c["cmd"] == "docker" for c in calls), calls
            psql_calls = [c for c in calls if c["cmd"] == "psql"]
            assert len(psql_calls) == 4, psql_calls
            for c in psql_calls:
                assert c["argv"][:11] == [
                    "-h", "192.168.1.207", "-p", "5432", "-U", "pguser", "-d", "nexus",
                    "-t", "-A", "-q",
                ], c["argv"]
                assert c["pgpassword"] == "pw123", c

    def test_embed_kg_remote_docker_fallback():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            log_file = tmp / "calls.jsonl"
            fake_root = tmp / "nexus"
            _setup_fake_nexus_root(fake_root, log_file)
            bin_dir = _build_hermetic_path(
                tmp / "bin", log_file, include_host_psql=False, docker_running_container="pg_alt"
            )
            env = {
                **_base_shell_env(bin_dir, fake_root),
                "PGHOST": "192.168.1.207",
                "PGPORT": "5434",
                "PGUSER": "embed_u",
                "PGDATABASE": "embed_db",
                "PGPASSWORD": "pw123",
                "PG_DOCKER_CONTAINER": "pg_alt",
            }
            res = subprocess.run(
                ["bash", str(EMBED_SH), "--dry-run"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            assert res.returncode == 0, f"rc={res.returncode} stderr={res.stderr}"
            calls = _read_calls(log_file)
            docker_execs = [c for c in calls if c["cmd"] == "docker" and c["argv"][:1] == ["exec"]]
            assert len(docker_execs) == 1, docker_execs
            assert docker_execs[0]["argv"][:17] == [
                "exec", "-i", "-e", "PGPASSWORD=pw123", "pg_alt", "psql",
                "-h", "192.168.1.207", "-p", "5434", "-U", "embed_u", "-d", "embed_db",
                "-t", "-A", "-q",
            ], docker_execs[0]["argv"]

    # ── 3. bin/check_pg_logging.py ────────────────────────────────────────

    check_mod = _load_module("check_pg_logging_remote_test", CHECK_PG_LOGGING_PY)

    def _run_check_titanium_with_env(env_patch: dict[str, str], which_psql: str | None):
        now = datetime.now(timezone.utc)
        yesterday = (now - timedelta(days=1)).date()
        today = now.date()
        probe = "pglog_probe_test"
        good_line = (
            "2026-12-22 10:00:00.000 UTC [42] db=nexus user=pguser app=psql "
            "client=[local] LOG:  statement: CREATE TABLE t (id int);\n"
        )
        today_line = (
            f"2026-12-23 10:00:00.000 UTC [42] db=nexus user=pguser app=psql "
            f"client=192.168.1.10 LOG:  statement: CREATE TABLE {probe} ();\n"
        )
        captured: list[tuple[list[str], dict | None]] = []

        def fake_run(cmd, **kwargs):
            captured.append((list(cmd), kwargs.get("env")))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as td:
            logdir = Path(td)
            (logdir / check_mod.log_name(yesterday)).write_text(good_line, encoding="utf-8")
            (logdir / check_mod.log_name(today)).write_text(today_line, encoding="utf-8")
            clean_env = {k: v for k, v in os.environ.items()
                         if k not in ("PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE", "PG_DOCKER_CONTAINER")}
            clean_env.update(env_patch)
            with mock.patch.dict(os.environ, clean_env, clear=True), \
                 mock.patch.object(check_mod, "TI_LOGDIR", str(logdir)), \
                 mock.patch.object(check_mod.shutil, "which", return_value=which_psql), \
                 mock.patch.object(check_mod.subprocess, "run", side_effect=fake_run):
                res = check_mod.check_titanium(yesterday, probe)
        return res, captured

    def test_check_pg_logging_local_default():
        res, captured = _run_check_titanium_with_env({}, which_psql="/usr/bin/psql")
        assert res["findings"] == [] and res["live_probe_captured"] is True, res
        assert len(captured) == 1
        cmd, _ = captured[0]
        assert cmd[:9] == [
            "docker", "exec", "pgvector_db", "psql", "-U", "pguser", "-d", "nexus", "-v"
        ], cmd

    def test_check_pg_logging_remote_host_psql():
        res, captured = _run_check_titanium_with_env(
            {
                "PGHOST": "192.168.1.207",
                "PGPORT": "5432",
                "PGUSER": "pguser",
                "PGDATABASE": "nexus",
                "PGPASSWORD": "pw_remote",
            },
            which_psql="/usr/bin/psql",
        )
        assert res["findings"] == [] and res["live_probe_captured"] is True, res
        cmd, run_env = captured[0]
        assert cmd[:10] == [
            "psql", "-h", "192.168.1.207", "-p", "5432",
            "-U", "pguser", "-d", "nexus", "-v",
        ], cmd
        assert run_env is not None and run_env.get("PGPASSWORD") == "pw_remote"

    def test_check_pg_logging_remote_docker_fallback():
        res, captured = _run_check_titanium_with_env(
            {
                "PGHOST": "192.168.1.207",
                "PGPORT": "5435",
                "PGUSER": "admin",
                "PGDATABASE": "nexus_db",
                "PGPASSWORD": "pw_remote",
                "PG_DOCKER_CONTAINER": "pg_custom",
            },
            which_psql=None,
        )
        assert res["findings"] == [] and res["live_probe_captured"] is True, res
        cmd, _ = captured[0]
        assert cmd[:15] == [
            "docker", "exec", "-i", "-e", "PGPASSWORD=pw_remote", "pg_custom", "psql",
            "-h", "192.168.1.207", "-p", "5435", "-U", "admin", "-d", "nexus_db",
        ], cmd

        # Also verify PGPASSWORD omitted when unset
        _, captured2 = _run_check_titanium_with_env(
            {"PGHOST": "192.168.1.207"},
            which_psql=None,
        )
        cmd2, _ = captured2[0]
        assert "-e" not in cmd2 and cmd2[:13] == [
            "docker", "exec", "-i", "pgvector_db", "psql",
            "-h", "192.168.1.207", "-p", "5432", "-U", "pguser", "-d", "nexus",
        ], cmd2

    def test_check_pg_logging_vanadium_isolated_from_pghost():
        now = datetime.now(timezone.utc)
        yesterday = (now - timedelta(days=1)).date()
        seen_scripts: list[str] = []

        def fake_ssh(cmd, **kwargs):
            seen_scripts.append(kwargs.get("input", ""))
            out = (
                f"exists=1\nmtime_epoch={int(now.timestamp())}\n"
                "ddl=2\nddl_attr=2\ntddl=1\ntattr=1\nprobe_ran=1\nprobe_captured=1\n"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        with mock.patch.dict(os.environ, {"PGHOST": "192.168.1.207"}, clear=False), \
             mock.patch.object(check_mod.subprocess, "run", side_effect=fake_ssh):
            res = check_mod.check_vanadium(yesterday, "pglog_probe_vd")
        assert res["findings"] == [] and res["live_probe_captured"] is True, res
        assert "192.168.1.207" not in seen_scripts[0], seen_scripts[0]
        assert "docker exec pgvector_db psql -U pguser -d nexus" in seen_scripts[0]

    # ── 4. bin/lease-probe.py ─────────────────────────────────────────────

    lease_mod = _load_module("lease_probe_remote_test", LEASE_PROBE_PY)

    def _run_discover_roles(env_patch: dict[str, str], which_psql: str | None, rc: int = 0, out: str = "dba\nplanner\n"):
        captured: list[tuple[list[str], dict | None]] = []

        def fake_run(cmd, **kwargs):
            captured.append((list(cmd), kwargs.get("env")))
            return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")

        clean_env = {k: v for k, v in os.environ.items()
                     if k not in ("PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE", "PG_DOCKER_CONTAINER")}
        clean_env.update(env_patch)
        with mock.patch.dict(os.environ, clean_env, clear=True), \
             mock.patch.object(lease_mod.shutil, "which", return_value=which_psql), \
             mock.patch.object(lease_mod.subprocess, "run", side_effect=fake_run):
            roles = lease_mod._discover_roles()
        return roles, captured

    def test_lease_probe_local_default():
        roles, captured = _run_discover_roles({}, which_psql="/usr/bin/psql")
        assert roles == ["dba", "operator", "planner"], roles
        cmd, _ = captured[0]
        assert cmd == [
            "docker", "exec", "-i", "pgvector_db", "psql",
            "-U", "pguser", "-d", "nexus", "-t", "-A", "-c", lease_mod.ROLE_DISCOVERY_SQL,
        ], cmd

    def test_lease_probe_remote_host_psql():
        roles, captured = _run_discover_roles(
            {
                "PGHOST": "192.168.1.207",
                "PGPORT": "5439",
                "PGUSER": "probe_ro",
                "PGDATABASE": "nexus_db",
                "PGPASSWORD": "secret",
            },
            which_psql="/usr/bin/psql",
        )
        assert roles == ["dba", "operator", "planner"], roles
        cmd, run_env = captured[0]
        assert cmd == [
            "psql", "-h", "192.168.1.207", "-p", "5439",
            "-U", "probe_ro", "-d", "nexus_db", "-t", "-A", "-c", lease_mod.ROLE_DISCOVERY_SQL,
        ], cmd
        assert run_env is not None and run_env.get("PGPASSWORD") == "secret"

    def test_lease_probe_remote_docker_fallback_and_degrade():
        roles, captured = _run_discover_roles(
            {
                "PGHOST": "192.168.1.207",
                "PGPASSWORD": "secret",
                "PG_DOCKER_CONTAINER": "pg_sidecar",
            },
            which_psql=None,
        )
        assert roles == ["dba", "operator", "planner"], roles
        cmd, _ = captured[0]
        assert cmd == [
            "docker", "exec", "-i", "-e", "PGPASSWORD=secret", "pg_sidecar", "psql",
            "-h", "192.168.1.207", "-p", "5432", "-U", "pguser", "-d", "nexus",
            "-t", "-A", "-c", lease_mod.ROLE_DISCOVERY_SQL,
        ], cmd

        # Failure degrades cleanly to ["operator"]
        roles_fail, _ = _run_discover_roles(
            {"PGHOST": "192.168.1.207"}, which_psql="/usr/bin/psql", rc=2, out=""
        )
        assert roles_fail == ["operator"], roles_fail

    check("import-knowledge-graph.sh local default (PGHOST unset)", test_import_kg_local_default)
    check("import-knowledge-graph.sh remote PGHOST via host psql", test_import_kg_remote_host_psql)
    check("import-knowledge-graph.sh remote PGHOST via docker exec fallback", test_import_kg_remote_docker_fallback)
    check("embed-knowledge-graph.sh local default (PGHOST empty)", test_embed_kg_local_default)
    check("embed-knowledge-graph.sh remote PGHOST via host psql", test_embed_kg_remote_host_psql)
    check("embed-knowledge-graph.sh remote PGHOST via docker exec fallback", test_embed_kg_remote_docker_fallback)
    check("check_pg_logging.py local default (PGHOST unset)", test_check_pg_logging_local_default)
    check("check_pg_logging.py remote PGHOST via host psql", test_check_pg_logging_remote_host_psql)
    check("check_pg_logging.py remote PGHOST via docker exec fallback", test_check_pg_logging_remote_docker_fallback)
    check("check_pg_logging.py vanadium leg isolated from PGHOST", test_check_pg_logging_vanadium_isolated_from_pghost)
    check("lease-probe.py local default (PGHOST unset)", test_lease_probe_local_default)
    check("lease-probe.py remote PGHOST via host psql", test_lease_probe_remote_host_psql)
    check("lease-probe.py remote PGHOST via docker exec fallback & degrade", test_lease_probe_remote_docker_fallback_and_degrade)

    return passed, failed, skipped


if __name__ == "__main__":
    p, f, s = run()
    print(f"\nremote-pg-scripts_checks: {p} passed, {f} failed, {s} skipped")
    sys.exit(1 if f else 0)
