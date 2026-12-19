#!/usr/bin/env python3
"""Repeatable PostgreSQL restore drill with V240 and ledger-drift checks.

The drill restores the latest scheduled `nexus` backup into a fresh scratch
database, verifies the V240 recovery objects and a rolled-back recovery sweep
probe, runs `bin/check-migration-ledger.py` against the restored database, and
always drops the scratch database and temporary files.

By default the latest `nexus__YYYYMMDD_HHMMSS.dump` is downloaded from the
backup host (vanadium:pg-backups/titanium). Use --backup PATH to drill a local
archive instead. Production databases are never modified; the scratch name is
validated and an existing database is never reused or dropped.

Usage:
  PGPASSWORD=pgpass python3 bin/restore-drill.py
  PGPASSWORD=pgpass python3 bin/restore-drill.py --backup /path/to/nexus.dump
  PGPASSWORD=pgpass python3 bin/restore-drill.py --scratch-db restore_drill_1

Exit codes: 0 drill passed; 1 restore, object, drift, or cleanup failure.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECK_SCRIPT = REPO_ROOT / "bin" / "check-migration-ledger.py"
BACKUP_NAME_RE = re.compile(r"^nexus__\d{8}_\d{6}\.dump$")
SCRATCH_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
RESERVED_DATABASES = {"nexus", "postgres", "template0", "template1"}

V240_OBJECT_KEYS = (
    "table|resolution.work_request_recovery_event",
    "index|resolution.idx_work_request_recovery_event_sweep",
    "index|resolution.idx_work_request_recovery_event_claim",
    "index|resolution.idx_work_request_recovery_event_request",
    "trigger|resolution.work_request_recovery_event.trg_work_request_recovery_event_append_only",
    "function|resolution.forbid_work_request_recovery_event_mutation()",
    "function|resolution.work_request_claim_revision_guard()",
    "function|resolution.work_request_claim_bind_revision(p_claim_id uuid, p_revision_id uuid)",
    "function|resolution.work_request_recovery_sweep(p_actor text, p_stale_after interval)",
    "view|resolution.work_request_inflight_status",
    "view|resolution.work_request_registry_health",
)


def _sql_values(keys) -> str:
    return ", ".join("('" + k.replace("'", "''") + "')" for k in keys)


V240_CATALOG_SQL = f"""
WITH expected(k) AS (VALUES {_sql_values(V240_OBJECT_KEYS)}),
objects AS (
    SELECT 'table|' || n.nspname || '.' || c.relname AS k
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'resolution' AND c.relkind = 'r'
    UNION ALL
    SELECT 'view|' || n.nspname || '.' || c.relname
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'resolution' AND c.relkind IN ('v', 'm')
    UNION ALL
    SELECT 'index|' || n.nspname || '.' || c.relname
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'resolution' AND c.relkind = 'i'
    UNION ALL
    SELECT 'trigger|' || n.nspname || '.' || c.relname || '.' || t.tgname
      FROM pg_trigger t
      JOIN pg_class c ON c.oid = t.tgrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = 'resolution' AND NOT t.tgisinternal
    UNION ALL
    SELECT 'function|' || n.nspname || '.' || p.proname || '(' ||
           regexp_replace(pg_get_function_identity_arguments(p.oid),
                          '\\s+', ' ', 'g') || ')'
      FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
     WHERE n.nspname = 'resolution' AND p.prokind IN ('f', 'p')
)
SELECT e.k
  FROM expected e
  JOIN objects o ON o.k = e.k
 ORDER BY e.k;
"""

V240_VIEW_PROBE_SQL = """
SELECT (SELECT count(*) FROM resolution.work_request_recovery_event)
       || '|'
       || (SELECT count(*) FROM resolution.work_request_inflight_status)
       || '|'
       || (SELECT count(*) FROM resolution.work_request_registry_health);
"""

V240_RECOVERY_COUNT_SQL = (
    "SELECT count(*) FROM resolution.work_request_recovery_event;"
)

V240_SWEEP_PROBE_SQL = """
BEGIN;
SELECT count(*)
  FROM resolution.work_request_recovery_sweep(
      'restore-drill-probe', interval '15 minutes');
ROLLBACK;
"""


class DrillError(RuntimeError):
    """A drill step failed; the message is printed and cleanup still runs."""


def _text(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value or ""


def _tail(proc: subprocess.CompletedProcess) -> str:
    detail = _text(proc.stderr).strip() or _text(proc.stdout).strip()
    lines = [line.strip() for line in detail.splitlines() if line.strip()]
    return lines[-1][:400] if lines else f"exit code {proc.returncode}"


def real_run(cmd, *, env=None, timeout=None, stdout=None):
    """Run one subprocess. With stdout set, capture it as raw bytes to that file."""
    if stdout is not None:
        return subprocess.run(
            cmd, env=env, timeout=timeout, stdout=stdout, stderr=subprocess.PIPE
        )
    return subprocess.run(
        cmd, env=env, timeout=timeout, capture_output=True, text=True
    )


def invoke(runner, cmd, *, env=None, timeout=None, stdout=None):
    try:
        return runner(cmd, env=env, timeout=timeout, stdout=stdout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            cmd, 124, "", f"timed out after {timeout}s"
        )
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def valid_scratch_name(name: str) -> bool:
    return bool(SCRATCH_NAME_RE.match(name)) and name not in RESERVED_DATABASES


def default_scratch_name(now: dt.datetime | None = None, pid: int | None = None) -> str:
    now = now or dt.datetime.now(dt.timezone.utc)
    pid = os.getpid() if pid is None else pid
    return f"restore_drill_{now.strftime('%Y%m%d_%H%M%S')}_{pid}"


def select_latest_backup(names: list[str]) -> str | None:
    valid = [n.strip() for n in names if BACKUP_NAME_RE.match(n.strip())]
    return max(valid) if valid else None


def pg_conn_args(args: argparse.Namespace) -> list[str]:
    out: list[str] = []
    if args.host:
        out += ["-h", args.host]
    if args.port:
        out += ["-p", str(args.port)]
    if args.user:
        out += ["-U", args.user]
    return out


def psql_query(args, runner, dbname: str, sql: str, env: dict, *, timeout: int = 120):
    cmd = [
        "psql", "-w", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
        *pg_conn_args(args), "-d", dbname, "-c", sql,
    ]
    return invoke(runner, cmd, env=env, timeout=timeout)


def resolve_backup(args, runner, env, workdir: Path) -> tuple[Path, str]:
    if args.backup:
        path = Path(args.backup).expanduser()
        if not path.is_file():
            raise DrillError(f"backup file not found: {path}")
        return path, str(path)

    remote_dir = args.remote_dir.rstrip("/")
    ls_cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
        args.remote_host,
        f"cd {shlex.quote(remote_dir)} && ls -1 nexus__*.dump",
    ]
    proc = invoke(runner, ls_cmd, env=env, timeout=60)
    if proc.returncode != 0:
        raise DrillError(
            f"could not list backups on {args.remote_host}:{remote_dir}: {_tail(proc)}"
        )
    latest = select_latest_backup(_text(proc.stdout).splitlines())
    if latest is None:
        raise DrillError(
            f"no nexus__YYYYMMDD_HHMMSS.dump backup on {args.remote_host}:{remote_dir}"
        )
    remote_path = f"{remote_dir}/{latest}"
    print(f"restore-drill: latest backup on {args.remote_host}: {remote_path}", flush=True)
    local_path = workdir / latest
    cat_cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
        args.remote_host, "cat " + shlex.quote(remote_path),
    ]
    with open(local_path, "wb") as fh:
        proc = invoke(
            runner, cat_cmd, env=env, timeout=args.download_timeout, stdout=fh
        )
    if proc.returncode != 0:
        raise DrillError(
            f"could not download {args.remote_host}:{remote_path}: {_tail(proc)}"
        )
    if local_path.stat().st_size == 0:
        raise DrillError(f"downloaded backup is empty: {args.remote_host}:{remote_path}")
    return local_path, f"{args.remote_host}:{remote_path}"


def verify_v240(args, runner, env) -> None:
    proc = psql_query(args, runner, args.scratch_db, V240_CATALOG_SQL, env)
    if proc.returncode != 0:
        raise DrillError(f"V240 catalog query failed: {_tail(proc)}")
    found = {line.strip() for line in _text(proc.stdout).splitlines() if line.strip()}
    missing = sorted(set(V240_OBJECT_KEYS) - found)
    if missing:
        raise DrillError(
            "V240 object verification failed; missing: " + ", ".join(missing)
        )

    proc = psql_query(args, runner, args.scratch_db, V240_VIEW_PROBE_SQL, env)
    if proc.returncode != 0:
        raise DrillError(f"V240 view probe failed: {_tail(proc)}")
    counts = _text(proc.stdout).strip().split("|")
    if len(counts) != 3 or not all(c.strip().isdigit() for c in counts):
        raise DrillError(
            f"V240 view probe returned unexpected output: {_text(proc.stdout).strip()!r}"
        )

    proc = psql_query(args, runner, args.scratch_db, V240_RECOVERY_COUNT_SQL, env)
    if proc.returncode != 0 or not _text(proc.stdout).strip().isdigit():
        raise DrillError(f"V240 recovery_event count failed: {_tail(proc)}")
    before = int(_text(proc.stdout).strip())

    proc = psql_query(args, runner, args.scratch_db, V240_SWEEP_PROBE_SQL, env)
    if proc.returncode != 0:
        raise DrillError(f"V240 recovery sweep probe failed: {_tail(proc)}")
    if _text(proc.stdout).strip() != "1":
        raise DrillError(
            f"V240 recovery sweep probe returned unexpected output: "
            f"{_text(proc.stdout).strip()!r}"
        )

    proc = psql_query(args, runner, args.scratch_db, V240_RECOVERY_COUNT_SQL, env)
    if proc.returncode != 0 or not _text(proc.stdout).strip().isdigit():
        raise DrillError(f"V240 after-probe count failed: {_tail(proc)}")
    after = int(_text(proc.stdout).strip())
    if after != before:
        raise DrillError(
            "V240 recovery sweep probe changed recovery_event count after rollback "
            f"({before} -> {after})"
        )

    print(
        f"restore-drill: V240 objects OK ({len(V240_OBJECT_KEYS)} objects; "
        f"views queried; sweep rolled back, recovery_event rows={before})",
        flush=True,
    )


def run_drift_check(args, runner, env) -> str:
    cmd = [sys.executable, str(CHECK_SCRIPT)]
    if args.host:
        cmd += ["--host", args.host]
    if args.port:
        cmd += ["--port", str(args.port)]
    if args.user:
        cmd += ["--user", args.user]
    cmd += ["--dbname", args.scratch_db]
    proc = invoke(runner, cmd, env=env, timeout=args.drift_timeout)
    if proc.returncode != 0:
        detail = _text(proc.stderr).strip() or _text(proc.stdout).strip() or _tail(proc)
        raise DrillError(f"migration ledger drift check failed: {detail}")
    return _text(proc.stdout).strip()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--backup",
        help="local nexus dump to restore (default: latest dump on --remote-host)",
    )
    parser.add_argument(
        "--remote-host", default="vanadium",
        help="ssh host holding scheduled backups (default: vanadium)",
    )
    parser.add_argument(
        "--remote-dir", default="pg-backups/titanium",
        help="backup directory on --remote-host, relative to remote home or absolute",
    )
    parser.add_argument("--host", default="localhost", help="PostgreSQL host")
    parser.add_argument("--port", default="5432", help="PostgreSQL port")
    parser.add_argument("--user", default="pguser", help="PostgreSQL user")
    parser.add_argument(
        "--scratch-db",
        help="scratch database name (default: restore_drill_<UTC timestamp>_<pid>)",
    )
    parser.add_argument("--jobs", type=int, default=4, help="pg_restore parallel jobs")
    parser.add_argument("--download-timeout", type=int, default=1800)
    parser.add_argument("--restore-timeout", type=int, default=3600)
    parser.add_argument("--drift-timeout", type=int, default=900)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, runner=real_run) -> int:
    args = parse_args(argv)
    if not args.scratch_db:
        args.scratch_db = default_scratch_name()
    if not valid_scratch_name(args.scratch_db):
        print(
            f"restore-drill: invalid scratch database name {args.scratch_db!r}; "
            "use lowercase letters, digits, and underscore, and never a production name",
            file=sys.stderr,
        )
        return 1

    env = dict(os.environ)
    env.setdefault("PGCONNECT_TIMEOUT", "15")
    workdir = Path(tempfile.mkdtemp(prefix="restore-drill-"))
    failures: list[str] = []
    created = False
    scratch_db = args.scratch_db

    try:
        backup_path, backup_label = resolve_backup(args, runner, env, workdir)
        print(f"restore-drill: backup source: {backup_label}", flush=True)

        proc = invoke(
            runner, ["pg_restore", "--list", str(backup_path)],
            env=env, timeout=args.download_timeout,
        )
        if proc.returncode != 0:
            raise DrillError(f"backup archive is unreadable: {_tail(proc)}")

        proc = psql_query(
            args, runner, "postgres",
            "SELECT 1 FROM pg_database WHERE datname = '"
            + scratch_db.replace("'", "''") + "';",
            env,
        )
        if proc.returncode != 0:
            raise DrillError(f"could not check scratch database existence: {_tail(proc)}")
        if _text(proc.stdout).strip():
            raise DrillError(
                f"scratch database {scratch_db} already exists; refusing to reuse or drop it"
            )

        proc = invoke(
            runner, ["createdb", "-w", *pg_conn_args(args), scratch_db],
            env=env, timeout=120,
        )
        if proc.returncode != 0:
            raise DrillError(f"could not create scratch database {scratch_db}: {_tail(proc)}")
        created = True
        print(f"restore-drill: scratch database {scratch_db} created", flush=True)

        proc = invoke(
            runner,
            [
                "pg_restore", "-w", *pg_conn_args(args),
                "-d", scratch_db, "-j", str(args.jobs),
                "--no-owner", "--no-privileges", "--exit-on-error",
                str(backup_path),
            ],
            env=env, timeout=args.restore_timeout,
        )
        if proc.returncode != 0:
            raise DrillError(f"pg_restore failed: {_tail(proc)}")
        print("restore-drill: restore OK", flush=True)

        try:
            verify_v240(args, runner, env)
        except DrillError as exc:
            failures.append(str(exc))
            print(f"restore-drill: FAIL — {exc}", file=sys.stderr, flush=True)

        try:
            summary = run_drift_check(args, runner, env)
            if summary:
                print(f"restore-drill: migration ledger drift check: {summary}", flush=True)
            else:
                print("restore-drill: migration ledger drift check: PASS", flush=True)
        except DrillError as exc:
            failures.append(str(exc))
            print(f"restore-drill: FAIL — {exc}", file=sys.stderr, flush=True)

    except DrillError as exc:
        failures.append(str(exc))
        print(f"restore-drill: FAIL — {exc}", file=sys.stderr, flush=True)
    except Exception as exc:  # keep cleanup guaranteed on unexpected errors
        failures.append(f"unexpected error: {exc}")
        print(f"restore-drill: FAIL — unexpected error: {exc}", file=sys.stderr, flush=True)
    finally:
        if created:
            proc = invoke(
                runner,
                ["dropdb", "-w", *pg_conn_args(args), "--if-exists", "--force", scratch_db],
                env=env, timeout=120,
            )
            if proc.returncode == 0:
                print(f"restore-drill: scratch database {scratch_db} dropped", flush=True)
            else:
                msg = f"could not drop scratch database {scratch_db}: {_tail(proc)}"
                failures.append(msg)
                print(f"restore-drill: FAIL — {msg}", file=sys.stderr, flush=True)
        shutil.rmtree(workdir, ignore_errors=True)

    if failures:
        print(
            f"restore-drill: FAIL — {len(failures)} failure(s)",
            file=sys.stderr, flush=True,
        )
        return 1
    print("restore-drill: PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
