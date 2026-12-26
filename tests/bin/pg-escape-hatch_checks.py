#!/usr/bin/env python3
"""Hermetic unit & regression tests for bin/pg-escape-hatch.sh.

No real PostgreSQL, Docker, or Nebula connections are made.
Verifies:
  1. Host mode succeeds when bare host pg_dump/psql/pg_restore match server major 17
     (and never invokes docker).
  2. Host mode fails closed when host pg_dump is 16 < server 17 and no running
     docker fallback exists.
  3. Explicit PG_CLIENT_MODE=host never falls back to Docker even when a local
     pgvector_db container is running.
  4. Auto mode falls back to local docker (pgvector_db) when host pg_dump/psql
     are absent and PGHOST=localhost, producing verified dump + sha256 +
     last-backup.json.
  5. Auto mode falls back to local docker when host pg_dump is 16 < server 17
     and PGHOST=localhost, without attempting a skewed host dump.
  6. Auto mode does NOT fall back to local docker when PGHOST is remote
     (192.168.1.207), whether host client is skewed or absent.
  7. Docker mode strictly enforces the R4 version guard (fails closed on
     container client 16 < server 17) and cleans up partial/rejected artifacts.
  8. Dry-run works cleanly in Docker fallback mode without writing artifacts.

Usage:
    python3 tests/bin/pg-escape-hatch_checks.py
    python3 tests/run_all.py bin
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

NEXUS_ROOT = Path(__file__).resolve().parent.parent.parent
ESCAPE_HATCH_SH = NEXUS_ROOT / "bin" / "pg-escape-hatch.sh"

SYSTEM_UTILS = (
    "awk",
    "basename",
    "bash",
    "cat",
    "cut",
    "date",
    "dirname",
    "du",
    "env",
    "find",
    "findmnt",
    "flock",
    "grep",
    "head",
    "mkdir",
    "mountpoint",
    "readlink",
    "rm",
    "sed",
    "sh",
    "sha256sum",
    "stat",
    "tail",
    "tee",
    "tr",
    "wc",
)


def _make_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _build_hermetic_path(
    bin_dir: Path,
    log_file: Path,
    *,
    include_host_clients: bool = True,
    host_pg_dump_version: str = "17.12",
    host_server_num: str = "170012",
    host_pg_dump_rc: int = 0,
    host_pg_restore_rc: int = 0,
    host_payload: bytes = b"PGDMP-HOST-ARCHIVE-V17\n",
    include_docker: bool = True,
    docker_running_container: str = "pgvector_db",
    docker_pg_dump_version: str = "17.12",
    docker_server_num: str = "170012",
    docker_pg_dump_rc: int = 0,
    docker_pg_restore_rc: int = 0,
    docker_payload: bytes = b"PGDMP-DOCKER-ARCHIVE-V17\n",
    fail_on_docker: bool = False,
) -> Path:
    """Create a hermetic PATH directory with stubbed PG clients, docker, and curl."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    for util in SYSTEM_UTILS:
        found = shutil.which(util)
        if found:
            target = bin_dir / util
            if not target.exists():
                target.symlink_to(found)

    py_exe = sys.executable

    # Best-effort Nebula incident stub: records calls and succeeds silently.
    _make_executable(
        bin_dir / "curl",
        f"""#!{py_exe}
import json, sys
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"cmd": "curl", "argv": sys.argv[1:]}}) + "\\n")
sys.exit(0)
""",
    )

    if include_host_clients:
        _make_executable(
            bin_dir / "psql",
            f"""#!{py_exe}
import json, os, sys
entry = {{"cmd": "psql", "argv": sys.argv[1:], "pgpassword": os.environ.get("PGPASSWORD")}}
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")
print({host_server_num!r})
sys.exit(0)
""",
        )
        _make_executable(
            bin_dir / "pg_dump",
            f"""#!{py_exe}
import json, os, sys
argv = sys.argv[1:]
entry = {{"cmd": "pg_dump", "argv": argv, "pgpassword": os.environ.get("PGPASSWORD")}}
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")
if "--version" in argv:
    print("pg_dump (PostgreSQL) " + {host_pg_dump_version!r})
    sys.exit(0)
out_path = None
for i, arg in enumerate(argv):
    if arg == "--file" and i + 1 < len(argv):
        out_path = argv[i + 1]
if out_path is not None:
    with open(out_path, "wb") as out_fh:
        out_fh.write({host_payload!r})
sys.exit({host_pg_dump_rc!r})
""",
        )
        _make_executable(
            bin_dir / "pg_restore",
            f"""#!{py_exe}
import json, sys
argv = sys.argv[1:]
entry = {{"cmd": "pg_restore", "argv": argv}}
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")
if {host_pg_restore_rc!r} == 0:
    print("; Archive TOC ok")
sys.exit({host_pg_restore_rc!r})
""",
        )

    if include_docker:
        _make_executable(
            bin_dir / "docker",
            f"""#!{py_exe}
import json, os, sys
argv = sys.argv[1:]
stdin_bytes = b"" if sys.stdin.isatty() else sys.stdin.buffer.read()
entry = {{
    "cmd": "docker",
    "argv": argv,
    "stdin_len": len(stdin_bytes),
    "stdin_sha256": __import__("hashlib").sha256(stdin_bytes).hexdigest() if stdin_bytes else None,
}}
with open({str(log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")
if {fail_on_docker!r}:
    sys.stderr.write("unexpected docker invocation\\n")
    sys.exit(99)
if argv and argv[0] == "ps":
    running = {docker_running_container!r}
    if running:
        print(running)
    sys.exit(0)
if argv and argv[0] == "exec":
    # Skip exec options (-i, -e K=V) and container name to locate inner command
    i = 1
    while i < len(argv):
        if argv[i] == "-i":
            i += 1
        elif argv[i] == "-e":
            i += 2
        else:
            break
    container = argv[i] if i < len(argv) else ""
    inner = argv[i + 1:] if i + 1 < len(argv) else []
    if container != {docker_running_container!r}:
        sys.stderr.write(f"No such container: {{container}}\\n")
        sys.exit(1)
    if inner[:1] == ["pg_dump"]:
        if "--version" in inner:
            print("pg_dump (PostgreSQL) " + {docker_pg_dump_version!r})
            sys.exit(0)
        sys.stdout.buffer.write({docker_payload!r})
        sys.stdout.buffer.flush()
        sys.exit({docker_pg_dump_rc!r})
    if inner[:1] == ["psql"]:
        print({docker_server_num!r})
        sys.exit(0)
    if inner[:1] == ["pg_restore"]:
        if {docker_pg_restore_rc!r} == 0:
            if not stdin_bytes:
                sys.stderr.write("empty archive on stdin\\n")
                sys.exit(1)
            print("; Archive TOC ok")
        sys.exit({docker_pg_restore_rc!r})
sys.stderr.write(f"unhandled docker argv: {{argv}}\\n")
sys.exit(2)
""",
        )

    return bin_dir


def _read_calls(log_file: Path) -> list[dict]:
    if not log_file.exists():
        return []
    return [
        json.loads(line)
        for line in log_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _run_escape_hatch(
    tmp: Path,
    bin_dir: Path,
    extra_env: dict[str, str] | None = None,
    args: tuple[str, ...] = (),
) -> tuple[subprocess.CompletedProcess[str], Path, str]:
    backup_dir = tmp / "backups"
    env = {
        "PATH": str(bin_dir),
        "HOME": str(tmp),
        "BACKUP_DIR": str(backup_dir),
        "LOCK_FILE": str(tmp / "pg-escape-hatch.lock"),
        "PG_DUMP_CLUSTER_LOCK": str(tmp / "pg-dump-cluster.lock"),
        "NEBULA_URL": "http://127.0.0.1:9/api/agent-records",
        "PGUSER": "pguser",
        "PGPASSWORD": "secret_pw",
        "PGDATABASE": "nexus",
    }
    if extra_env:
        env.update(extra_env)
    res = subprocess.run(
        ["bash", str(ESCAPE_HATCH_SH), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    log_path = backup_dir / "pg-escape-hatch.log"
    log_text = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    return res, backup_dir, log_text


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

    # ── 1. Host mode succeeds when host client matches server major 17 ────

    def test_host_mode_succeeds_matching_major_17():
        payload = b"PGDMP-HOST-ARCHIVE-17.12\n"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=True,
                host_pg_dump_version="17.12",
                host_server_num="170012",
                host_payload=payload,
                fail_on_docker=True,
            )
            res, bk, log_text = _run_escape_hatch(tmp, bin_dir, {"PGHOST": "localhost"})
            assert res.returncode == 0, f"rc={res.returncode} out={res.stdout} err={res.stderr}"
            calls = _read_calls(calls_log)
            assert not any(c["cmd"] == "docker" for c in calls), f"docker should not be called: {calls}"

            dumps = sorted(bk.glob("nexus__*.dump"))
            manifests = sorted(bk.glob("manifest__*.sha256"))
            assert len(dumps) == 1, dumps
            assert len(manifests) == 1, manifests
            assert dumps[0].read_bytes() == payload

            expected_sha = hashlib.sha256(payload).hexdigest()
            manifest_sha = manifests[0].read_text(encoding="utf-8").split()[0]
            assert manifest_sha == expected_sha, (manifest_sha, expected_sha)

            stamp = json.loads((bk / "last-backup.json").read_text(encoding="utf-8"))
            assert stamp["file"] == dumps[0].name
            assert stamp["sha256"] == expected_sha
            assert stamp["database"] == "nexus"
            assert stamp["tier"] == "local-escape-hatch"
            assert stamp["client_mode"] == "host"
            assert "pg client 17.x >= server 17.x — version guard ok" in log_text
            assert "complete (ok)" in log_text

    # ── 2. Host mode fails closed on skew when no docker fallback exists ──

    def test_host_mode_fails_closed_on_skew_no_docker():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=True,
                host_pg_dump_version="16.4",
                host_server_num="170012",
                docker_running_container="",
            )
            res, bk, log_text = _run_escape_hatch(tmp, bin_dir, {"PGHOST": "localhost"})
            assert res.returncode == 1, f"expected rc=1, got {res.returncode}"
            calls = _read_calls(calls_log)
            dump_calls = [c for c in calls if c["cmd"] == "pg_dump" and "--version" not in c["argv"]]
            assert not dump_calls, f"skewed dump must never be attempted: {dump_calls}"
            assert not list(bk.glob("nexus__*.dump"))
            assert not (bk / "last-backup.json").exists()
            assert "FAIL: pg client/server major skew: host pg_dump 16.x < server 17.x" in log_text
            assert "postgresql-client-17" in log_text

    # ── 3. Explicit PG_CLIENT_MODE=host never falls back to Docker ────────

    def test_explicit_host_mode_never_falls_back_to_docker():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=True,
                host_pg_dump_version="16.4",
                host_server_num="170012",
                docker_running_container="pgvector_db",
                fail_on_docker=True,
            )
            res, bk, log_text = _run_escape_hatch(
                tmp, bin_dir, {"PGHOST": "localhost", "PG_CLIENT_MODE": "host"}
            )
            assert res.returncode == 1, f"expected rc=1, got {res.returncode}"
            calls = _read_calls(calls_log)
            assert not any(c["cmd"] == "docker" for c in calls), f"host mode called docker: {calls}"
            assert not list(bk.glob("nexus__*.dump"))
            assert not (bk / "last-backup.json").exists()
            assert "FAIL: pg client/server major skew: host pg_dump 16.x < server 17.x" in log_text

    # ── 4. Auto mode falls back to docker when host client is absent ──────

    def test_auto_mode_docker_fallback_when_host_absent():
        payload = b"PGDMP-DOCKER-FALLBACK-ABSENT-HOST\n"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=False,
                docker_running_container="pgvector_db",
                docker_pg_dump_version="17.12",
                docker_server_num="170012",
                docker_payload=payload,
            )
            res, bk, log_text = _run_escape_hatch(tmp, bin_dir, {"PGHOST": "localhost"})
            assert res.returncode == 0, f"rc={res.returncode} out={res.stdout} err={res.stderr}"

            dumps = sorted(bk.glob("nexus__*.dump"))
            manifests = sorted(bk.glob("manifest__*.sha256"))
            assert len(dumps) == 1, dumps
            assert len(manifests) == 1, manifests
            assert dumps[0].read_bytes() == payload

            expected_sha = hashlib.sha256(payload).hexdigest()
            manifest_sha = manifests[0].read_text(encoding="utf-8").split()[0]
            assert manifest_sha == expected_sha, (manifest_sha, expected_sha)

            stamp = json.loads((bk / "last-backup.json").read_text(encoding="utf-8"))
            assert stamp["file"] == dumps[0].name
            assert stamp["sha256"] == expected_sha
            assert stamp["database"] == "nexus"
            assert stamp["tier"] == "local-escape-hatch"
            assert stamp["client_mode"] == "docker"

            calls = _read_calls(calls_log)
            docker_execs = [c for c in calls if c["cmd"] == "docker" and c["argv"][:1] == ["exec"]]
            dump_exec = [c for c in docker_execs if "--format=custom" in c["argv"]]
            restore_exec = [c for c in docker_execs if "pg_restore" in c["argv"]]
            assert len(dump_exec) == 1, docker_execs
            assert dump_exec[0]["argv"] == [
                "exec", "-e", "PGPASSWORD=secret_pw", "pgvector_db",
                "pg_dump", "-U", "pguser", "-d", "nexus", "--format=custom",
            ], dump_exec[0]["argv"]
            assert len(restore_exec) == 1, docker_execs
            assert restore_exec[0]["argv"] == [
                "exec", "-i", "pgvector_db", "pg_restore", "--list",
            ], restore_exec[0]["argv"]
            assert restore_exec[0]["stdin_sha256"] == expected_sha
            assert "pg client 17.x >= server 17.x (docker:pgvector_db) — version guard ok" in log_text
            assert "complete (ok)" in log_text

    # ── 5. Auto mode falls back to docker when host pg_dump is 16 < 17 ────

    def test_auto_mode_docker_fallback_when_host_older_16_vs_17():
        payload = b"PGDMP-DOCKER-FALLBACK-FROM-SKEW\n"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=True,
                host_pg_dump_version="16.4",
                host_server_num="170012",
                docker_running_container="pgvector_db",
                docker_pg_dump_version="17.12",
                docker_server_num="170012",
                docker_payload=payload,
            )
            res, bk, log_text = _run_escape_hatch(tmp, bin_dir, {"PGHOST": "localhost"})
            assert res.returncode == 0, f"rc={res.returncode} out={res.stdout} err={res.stderr}"

            calls = _read_calls(calls_log)
            host_real_dumps = [c for c in calls if c["cmd"] == "pg_dump" and "--version" not in c["argv"]]
            assert not host_real_dumps, f"skewed host pg_dump must not dump: {host_real_dumps}"
            assert not any(c["cmd"] == "pg_restore" for c in calls), "host pg_restore must not run"

            dumps = sorted(bk.glob("nexus__*.dump"))
            assert len(dumps) == 1 and dumps[0].read_bytes() == payload
            stamp = json.loads((bk / "last-backup.json").read_text(encoding="utf-8"))
            assert stamp["client_mode"] == "docker"
            assert stamp["sha256"] == hashlib.sha256(payload).hexdigest()
            assert "host pg_dump 16.x < server 17.x; falling back to docker container 'pgvector_db'" in log_text

    # ── 6. Auto mode does NOT fall back to local docker for remote PGHOST ─

    def test_auto_mode_no_docker_fallback_for_remote_pghost():
        # Subcase A: remote PGHOST with skewed host client (16 < 17)
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=True,
                host_pg_dump_version="16.4",
                host_server_num="170012",
                docker_running_container="pgvector_db",
                fail_on_docker=True,
            )
            res, bk, log_text = _run_escape_hatch(tmp, bin_dir, {"PGHOST": "192.168.1.207"})
            assert res.returncode == 1, f"expected rc=1, got {res.returncode}"
            calls = _read_calls(calls_log)
            assert not any(c["cmd"] == "docker" for c in calls), f"remote PGHOST called docker: {calls}"
            assert not list(bk.glob("nexus__*.dump"))
            assert "host pg_dump 16.x < server 17.x" in log_text

        # Subcase B: remote PGHOST with host clients completely absent
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=False,
                docker_running_container="pgvector_db",
                fail_on_docker=True,
            )
            res, bk, log_text = _run_escape_hatch(tmp, bin_dir, {"PGHOST": "192.168.1.207"})
            assert res.returncode == 1, f"expected rc=1, got {res.returncode}"
            calls = _read_calls(calls_log)
            assert not any(c["cmd"] == "docker" for c in calls), f"remote PGHOST called docker: {calls}"
            assert not list(bk.glob("nexus__*.dump"))
            assert "cannot determine versions" in log_text

    # ── 7. Docker mode enforces R4 guard and cleans up failed artifacts ───

    def test_docker_mode_enforces_r4_guard_and_cleanup():
        # Subcase A: container client 16 < container server 17 -> fail closed
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=False,
                docker_running_container="pgvector_db",
                docker_pg_dump_version="16.8",
                docker_server_num="170012",
            )
            res, bk, log_text = _run_escape_hatch(tmp, bin_dir, {"PGHOST": "localhost"})
            assert res.returncode == 1, f"expected rc=1, got {res.returncode}"
            calls = _read_calls(calls_log)
            assert not any("--format=custom" in c["argv"] for c in calls if c["cmd"] == "docker")
            assert not list(bk.glob("nexus__*.dump"))
            assert "docker:pgvector_db pg_dump 16.x < server 17.x" in log_text

        # Subcase B: forced PG_CLIENT_MODE=docker with custom container; pg_dump fails -> partial $OUT removed
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=True,
                docker_running_container="custom_pg",
                docker_pg_dump_version="17.12",
                docker_server_num="170012",
                docker_pg_dump_rc=2,
            )
            res, bk, log_text = _run_escape_hatch(
                tmp,
                bin_dir,
                {"PG_CLIENT_MODE": "docker", "PG_DOCKER_CONTAINER": "custom_pg"},
            )
            assert res.returncode == 1
            assert not list(bk.glob("nexus__*.dump")), "partial dump must be cleaned up"
            assert not (bk / "last-backup.json").exists()
            assert "FAIL: pg_dump pipeline failed (docker:custom_pg)" in log_text

        # Subcase C: forced PG_CLIENT_MODE=docker; pg_restore --list rejects archive -> artifact removed
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=False,
                docker_running_container="pgvector_db",
                docker_pg_dump_version="17.12",
                docker_server_num="170012",
                docker_pg_restore_rc=1,
            )
            res, bk, log_text = _run_escape_hatch(tmp, bin_dir, {"PG_CLIENT_MODE": "docker"})
            assert res.returncode == 1
            assert not list(bk.glob("nexus__*.dump")), "unverified dump must be removed"
            assert not (bk / "last-backup.json").exists()
            assert "FAIL: pg_restore --list rejected" in log_text

    # ── 8. Dry-run works cleanly in Docker fallback mode ──────────────────

    def test_dry_run_docker_fallback_mode():
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            calls_log = tmp / "calls.jsonl"
            bin_dir = _build_hermetic_path(
                tmp / "bin",
                calls_log,
                include_host_clients=False,
                docker_running_container="pgvector_db",
                docker_pg_dump_version="17.12",
                docker_server_num="170012",
            )
            res, bk, log_text = _run_escape_hatch(
                tmp, bin_dir, {"PGHOST": "localhost"}, args=("--dry-run",)
            )
            assert res.returncode == 0, f"rc={res.returncode} out={res.stdout} err={res.stderr}"
            calls = _read_calls(calls_log)
            assert not any("--format=custom" in c["argv"] for c in calls if c["cmd"] == "docker")
            assert not any("pg_restore" in c["argv"] for c in calls if c["cmd"] == "docker")
            assert sorted(p.name for p in bk.iterdir()) == ["pg-escape-hatch.log"]
            assert "pg client 17.x >= server 17.x (docker:pgvector_db) — version guard ok" in log_text
            assert "[dry] would docker exec pgvector_db pg_dump -Fc nexus" in log_text
            assert "[dry] complete" in log_text

    check("host mode succeeds when host client matches server major 17", test_host_mode_succeeds_matching_major_17)
    check("host mode fails closed on skew (16 < 17) without docker fallback", test_host_mode_fails_closed_on_skew_no_docker)
    check("PG_CLIENT_MODE=host never falls back to docker", test_explicit_host_mode_never_falls_back_to_docker)
    check("auto mode falls back to docker when host client absent", test_auto_mode_docker_fallback_when_host_absent)
    check("auto mode falls back to docker when host pg_dump is 16 < 17", test_auto_mode_docker_fallback_when_host_older_16_vs_17)
    check("auto mode does NOT fall back to local docker for remote PGHOST", test_auto_mode_no_docker_fallback_for_remote_pghost)
    check("docker mode enforces R4 guard and cleans up failed artifacts", test_docker_mode_enforces_r4_guard_and_cleanup)
    check("dry-run works cleanly in docker fallback mode", test_dry_run_docker_fallback_mode)

    return passed, failed, skipped


if __name__ == "__main__":
    p, f, s = run()
    print(f"\npg-escape-hatch_checks: {p} passed, {f} failed, {s} skipped")
    sys.exit(1 if f else 0)
