#!/usr/bin/env python3
"""Check that the SQL migration ledger and live schema match migration files.

Two checks run against the target database:

1. Ledger coverage. Every sql/V###__*.sql file at or above the enforced
   start version (default V235) has one resolution.migration_ledger row
   (schema_name='sql'), and no such row exists for a missing file.
2. Object match. The enforced migration files are replayed inside a single
   transaction, between catalog fingerprints. The transaction always rolls
   back. If replaying the files changes any schema object (relations, columns,
   constraints, indexes, views, functions, triggers, comments), the live
   objects do not match the migration files and the check exits 1.

The check is read-only in effect: the only writes are inside the rolled-back
transaction (and the temporary fingerprint tables). It needs psql and a
standard libpq target (--host/--port/--user/--dbname or PG* env vars).

Usage:
  PGPASSWORD=pgpass python3 bin/check-migration-ledger.py
  python3 bin/check-migration-ledger.py --dbname nexus --min-version 235
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SQL_DIR = REPO_ROOT / "sql"
MIGRATION_RE = re.compile(r"^V(\d+)__(.+)\.sql$")

# V235 is the first migration batch reconciled into resolution.migration_ledger
# after the ledger stopped at V234. Older historical migrations are outside
# this check's ledger-coverage scope.
DEFAULT_MIN_VERSION = 235

# Fingerprint all non-system relations/functions/triggers/columns/constraints/
# indexes/views/comments. Keys and signatures are deterministic across OIDs.
FINGERPRINT_SELECT = r"""
WITH objects AS (
    SELECT 'relation:' || n.nspname || '.' || c.relname AS k,
           concat_ws(E'\x1f',
               c.relkind::text, c.relpersistence::text,
               c.relrowsecurity::text, c.relforcerowsecurity::text,
               c.relispartition::text,
               COALESCE(array_to_string(c.reloptions, ','), ''),
               COALESCE(obj_description(c.oid, 'pg_class'), '')
           ) AS sig
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
       AND n.nspname NOT LIKE 'pg_temp%'
       AND n.nspname NOT LIKE 'pg_toast_temp%'
       AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')

    UNION ALL

    SELECT 'column:' || n.nspname || '.' || c.relname || '.' || a.attname,
           concat_ws(E'\x1f',
               format_type(a.atttypid, a.atttypmod),
               a.attnotnull::text, a.attidentity::text,
               a.attgenerated::text,
               COALESCE(pg_get_expr(d.adbin, d.adrelid), ''),
               COALESCE(col_description(c.oid, a.attnum), '')
           )
      FROM pg_attribute a
      JOIN pg_class c ON c.oid = a.attrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN pg_attrdef d
        ON d.adrelid = a.attrelid AND d.adnum = a.attnum
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
       AND n.nspname NOT LIKE 'pg_temp%'
       AND n.nspname NOT LIKE 'pg_toast_temp%'
       AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
       AND a.attnum > 0 AND NOT a.attisdropped

    UNION ALL

    SELECT 'constraint:' || n.nspname || '.' || c.relname || '.' || con.conname,
           concat_ws(E'\x1f', con.contype::text, con.convalidated::text,
                     pg_get_constraintdef(con.oid, true))
      FROM pg_constraint con
      JOIN pg_class c ON c.oid = con.conrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
       AND n.nspname NOT LIKE 'pg_temp%'
       AND n.nspname NOT LIKE 'pg_toast_temp%'

    UNION ALL

    SELECT 'index:' || n.nspname || '.' || ic.relname,
           pg_get_indexdef(i.indexrelid)
      FROM pg_index i
      JOIN pg_class ic ON ic.oid = i.indexrelid
      JOIN pg_namespace n ON n.oid = ic.relnamespace
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
       AND n.nspname NOT LIKE 'pg_temp%'
       AND n.nspname NOT LIKE 'pg_toast_temp%'

    UNION ALL

    SELECT 'view:' || n.nspname || '.' || c.relname,
           pg_get_viewdef(c.oid, true)
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
       AND n.nspname NOT LIKE 'pg_temp%'
       AND n.nspname NOT LIKE 'pg_toast_temp%'
       AND c.relkind IN ('v', 'm')

    UNION ALL

    SELECT 'function:' || n.nspname || '.' || p.proname || '('
               || regexp_replace(
                      pg_get_function_identity_arguments(p.oid),
                      '\\s+', ' ', 'g') || ')',
           concat_ws(E'\x1f',
               p.prokind::text, l.lanname,
               pg_get_function_result(p.oid),
               p.provolatile::text, p.proisstrict::text,
               p.prosecdef::text, p.proleakproof::text,
               p.proparallel::text,
               COALESCE(array_to_string(p.proconfig, ','), ''),
               md5(p.prosrc),
               COALESCE(obj_description(p.oid, 'pg_proc'), '')
           )
      FROM pg_proc p
      JOIN pg_namespace n ON n.oid = p.pronamespace
      JOIN pg_language l ON l.oid = p.prolang
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
       AND n.nspname NOT LIKE 'pg_temp%'
       AND n.nspname NOT LIKE 'pg_toast_temp%'
       AND p.prokind IN ('f', 'p')

    UNION ALL

    SELECT 'trigger:' || n.nspname || '.' || c.relname || '.' || t.tgname,
           concat_ws(E'\x1f', pg_get_triggerdef(t.oid, true),
                     t.tgenabled::text)
      FROM pg_trigger t
      JOIN pg_class c ON c.oid = t.tgrelid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
       AND n.nspname NOT LIKE 'pg_temp%'
       AND n.nspname NOT LIKE 'pg_toast_temp%'
       AND NOT t.tgisinternal
)
SELECT k, md5(sig) AS sig FROM objects ORDER BY k
"""


def migration_files(sql_dir: Path, min_version: int = DEFAULT_MIN_VERSION) -> list[Path]:
    files: list[Path] = []
    for path in sorted(sql_dir.glob("V*.sql")):
        match = MIGRATION_RE.match(path.name)
        if match and int(match.group(1)) >= min_version:
            files.append(path)
    return files


def strip_transaction_control(text: str) -> str:
    """Remove top-level BEGIN;/COMMIT; lines so the caller can wrap the file.

    Dollar-quoted function bodies are tracked; a BEGIN; inside a dollar-quoted
    body is not removed. The corpus uses line-standing BEGIN;/COMMIT; outside
    dollar quotes (same shape as test_migration_commit_lint).
    """
    out: list[str] = []
    in_dollar: str | None = None
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if in_dollar is None and stripped in ("BEGIN;", "COMMIT;"):
            continue
        out.append(line)
        # Scan dollar-quote delimiters outside comments on this line.
        comment_at = line.find("--")
        scan = line if comment_at < 0 else line[:comment_at]
        for token in re.findall(r"\$\$|\$[A-Za-z_][A-Za-z0-9_]*\$", scan):
            if in_dollar is None:
                in_dollar = token
            elif token == in_dollar:
                in_dollar = None
    return "".join(out)


def psql_cmd(args: argparse.Namespace, *, tuples_only: bool = True) -> list[str]:
    cmd = ["psql", "-w", "-v", "ON_ERROR_STOP=1"]
    if tuples_only:
        cmd.append("-qAt")
    if args.host:
        cmd += ["-h", args.host]
    if args.port:
        cmd += ["-p", str(args.port)]
    if args.user:
        cmd += ["-U", args.user]
    if args.dbname:
        cmd += ["-d", args.dbname]
    return cmd


def run_psql(args: argparse.Namespace, sql: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("PGCONNECT_TIMEOUT", "15")
    return subprocess.run(
        psql_cmd(args),
        input=sql,
        text=True,
        capture_output=True,
        env=env,
        timeout=300,
    )


def query_lines(args: argparse.Namespace, sql: str) -> list[str]:
    proc = run_psql(args, sql)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip() or "psql failed")
    return [line for line in proc.stdout.splitlines() if line]


def check_ledger(
    args: argparse.Namespace, files: list[Path], labels: set[str]
) -> list[str]:
    errors: list[str] = []
    rows = query_lines(
        args,
        "SELECT migration_label FROM resolution.migration_ledger "
        "WHERE schema_name = 'sql' ORDER BY migration_label;",
    )
    ledger_labels = set(rows)
    expected = {p.stem for p in files}
    for label in sorted(expected - ledger_labels):
        errors.append(f"MISSING_LEDGER_ROW {label}")
    for label in sorted(ledger_labels - expected):
        match = MIGRATION_RE.match(label + ".sql")
        if match and int(match.group(1)) >= args.min_version:
            errors.append(f"EXTRA_LEDGER_ROW {label}")
    return errors


def check_objects(
    args: argparse.Namespace, files: list[Path]
) -> list[str]:
    replay = "\n".join(
        strip_transaction_control(p.read_text(encoding="utf-8")) for p in files
    )
    script = f"""
BEGIN;
CREATE TEMP TABLE _migration_ledger_before ON COMMIT DROP AS
{FINGERPRINT_SELECT};
{replay}
CREATE TEMP TABLE _migration_ledger_after ON COMMIT DROP AS
{FINGERPRINT_SELECT};
SELECT 'CHANGED|' || b.k
  FROM _migration_ledger_before b
  JOIN _migration_ledger_after a ON a.k = b.k
 WHERE b.sig IS DISTINCT FROM a.sig
UNION ALL
SELECT 'MISSING|' || b.k
  FROM _migration_ledger_before b
 WHERE NOT EXISTS (SELECT 1 FROM _migration_ledger_after a WHERE a.k = b.k)
UNION ALL
SELECT 'ADDED|' || a.k
  FROM _migration_ledger_after a
 WHERE NOT EXISTS (SELECT 1 FROM _migration_ledger_before b WHERE b.k = a.k)
ORDER BY 1;
ROLLBACK;
"""
    proc = run_psql(args, script)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        return [f"REPLAY_FAILED {detail.splitlines()[-1] if detail else 'psql failed'}"]
    return [line for line in proc.stdout.splitlines() if line.strip()]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", help="PostgreSQL host (default: PGHOST/localhost)")
    parser.add_argument("--port", help="PostgreSQL port (default: PGPORT/5432)")
    parser.add_argument("--user", help="PostgreSQL user (default: PGUSER)")
    parser.add_argument("--dbname", help="PostgreSQL database (default: PGDATABASE/nexus)")
    parser.add_argument("--min-version", type=int, default=DEFAULT_MIN_VERSION,
                        help=f"first enforced V-number (default {DEFAULT_MIN_VERSION})")
    parser.add_argument("--sql-dir", type=Path, default=DEFAULT_SQL_DIR,
                        help="directory holding V###__*.sql files")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    files = migration_files(args.sql_dir, args.min_version)
    if not files:
        print(f"migration ledger check: FAIL — no V* migration files >= V{args.min_version} in {args.sql_dir}",
              file=sys.stderr)
        return 1
    try:
        ledger_errors = check_ledger(args, files, {p.stem for p in files})
        if ledger_errors:
            for line in ledger_errors:
                print(line, file=sys.stderr)
            print(f"migration ledger check: FAIL — {len(ledger_errors)} ledger error(s)", file=sys.stderr)
            return 1
        object_errors = check_objects(args, files)
        if object_errors:
            for line in object_errors:
                print(line, file=sys.stderr)
            print(f"migration ledger check: FAIL — {len(object_errors)} object mismatch(es)", file=sys.stderr)
            return 1
    except RuntimeError as exc:
        print(f"migration ledger check: ERROR — {exc}", file=sys.stderr)
        return 2

    print(
        f"migration ledger check: PASS — {len(files)} ledger row(s) present; "
        f"{len(files)} migration file(s) replayed with 0 object changes"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
