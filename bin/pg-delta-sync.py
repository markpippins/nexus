#!/usr/bin/env python3
"""pg-delta-sync.py — Schema-aware PostgreSQL delta export & merge for Nexus failover cutback.

Designed for reconciling writes accumulated on a temporary failover PostgreSQL
instance (e.g., `iridium` during a `titanium` outage) back into the primary
PostgreSQL instance (`titanium`) WITHOUT overwriting newer rows via pg_restore.

Zero third-party Python dependencies (stdlib + `psql`, auto-detecting local
`psql` or `docker exec -i <container> psql`).

Subcommands
-----------
  scan    Read-only audit of tables modified since --since, classified by merge safety.
  export  Produce a SHA-256-checksummed, FK-ordered JSON delta bundle.
  merge   Verify schema parity + conflicts and merge a bundle into target PG.
          Defaults to --dry-run (zero mutations); pass --apply to commit in a
          single transaction.

Table Merge Classes (auto-derived from PostgreSQL system catalogs)
------------------------------------------------------------------
  uuid-append         Non-integer PK + immutable/append-only or SCD4 _history
                      -> INSERT ... ON CONFLICT (pk) DO NOTHING
                      (SCD4 _history also reconciles open recorded_until_dt rows)
  uuid-plus-identity  Non-integer PK + GENERATED ALWAYS/BY DEFAULT AS IDENTITY
                      column (e.g. cascade.events.sequence_number)
                      -> Omit identity column on INSERT so target sequence mints
                         monotonic numbers; dedup on PK (ON CONFLICT DO NOTHING)
  uuid-mutable        Non-integer PK + mutable updated_at/updated column
                      -> INSERT ... ON CONFLICT (pk) DO UPDATE WHERE
                         EXCLUDED.<ts> > target.<ts> (strict LWW)
                      (tackle.role_leases also handles expired ACTIVE conflicts)
  int-sequence        Integer/bigint/smallint PK (sequence collision risk)
                      -> Reported in manifest & skipped by default (manual review)
  excluded            Host-local watermarks, telemetry, migration ledgers, scratch
                      -> Excluded from delta export/merge by default

Usage
-----
  python3 bin/pg-delta-sync.py scan --since 2026-12-19T07:00:00Z
  python3 bin/pg-delta-sync.py export --since 2026-12-19T07:00:00Z --out /tmp/iridium-delta.json
  python3 bin/pg-delta-sync.py merge --bundle /tmp/iridium-delta.json --host 192.168.1.71 --dry-run
  python3 bin/pg-delta-sync.py merge --bundle /tmp/iridium-delta.json --host 192.168.1.71 --apply
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

BUNDLE_FORMAT = "nexus-pg-delta-v1"

EXCLUDED_SCHEMAS_EXACT: Set[str] = {
    "pg_catalog",
    "information_schema",
    "scratch",
    "resolution_test",
}
EXCLUDED_SCHEMA_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"^dbg2_"),
    re.compile(r"^probe\d+_"),
    re.compile(r"^pg_toast"),
    re.compile(r"^pg_temp"),
)

# Operational / watermark / migration-ledger tables never blindly merged
DEFAULT_EXCLUDED_TABLES: Set[str] = {
    "conduit.bridge_checkpoint",
    "tackle.system_logs",
    "public.flyway_schema_history",
    "public.schema_version",
    "nebula.schema_version",
    "conduit.schema_version",
    "tackle.schema_version",
    "resolution.migration_ledger",
    "shrapnel._migration_ledger",
}

# Columns representing future/expiration bounds — never used to detect write time
NON_WRITE_TS_COLS: Set[str] = {
    "valid_to",
    "valid_until",
    "recorded_to",
    "recorded_until",
    "recorded_until_dt",
    "expires_at",
    "window_end",
    "expiration_dt",
    "expired_at",
}
NON_WRITE_TS_RE = re.compile(
    r"(^|_)(until|until_dt|expires_at|expired_at|expiration_dt|window_end|valid_to|recorded_to)$",
    re.IGNORECASE,
)

# Preference order for LWW comparison column on mutable tables
LWW_COL_PRIORITY: Tuple[str, ...] = (
    "updated_at",
    "updated",
    "recorded_on_dt",
    "created_at",
    "event_timestamp",
    "timestamp",
    "acquired_at",
    "created",
)

IMMUTABLE_TRIGGER_RE = re.compile(
    r"(immutab|append_only|no_truncate|reject_.*_mutation)", re.IGNORECASE
)

INTEGER_TYPES: Set[str] = {"smallint", "integer", "bigint", "int2", "int4", "int8"}

OPEN_SENTINEL_CUTOFF = "9999-01-01T00:00:00+00:00"


# ── identifier & SQL quoting helpers ──────────────────────────────────────

def qident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def qtable(schema: str, table: str) -> str:
    return f"{qident(schema)}.{qident(table)}"


def qlit(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def dollar_quote(text: str, tag: str = "DELTA_JSON") -> str:
    t = tag
    idx = 0
    while f"${t}$" in text:
        idx += 1
        t = f"{tag}_{idx}"
    return f"${t}${text}${t}$"


def canonical_sha256(obj: Any) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def is_excluded_schema(schema: str) -> bool:
    if schema in EXCLUDED_SCHEMAS_EXACT:
        return True
    return any(p.search(schema) for p in EXCLUDED_SCHEMA_PATTERNS)


# ── psql execution layer (injectable for hermetic tests) ──────────────────

class PsqlRunner:
    """Thin stdlib runner over `psql` or `docker exec -i <container> psql`."""

    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        user: str = "pguser",
        password: str = "pgpass",
        database: str = "nexus",
        docker_container: Optional[str] = None,
        psql_cmd: Optional[List[str]] = None,
        timeout: int = 120,
    ):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.database = database
        self.docker_container = docker_container
        self.psql_cmd = psql_cmd
        self.timeout = timeout

    def build_command(self) -> Tuple[List[str], Dict[str, str]]:
        env = os.environ.copy()
        if self.psql_cmd:
            cmd = list(self.psql_cmd)
            if self.password:
                env["PGPASSWORD"] = self.password
            return cmd, env

        use_docker = bool(self.docker_container) or (shutil.which("psql") is None)
        if use_docker:
            container = self.docker_container or "pgvector_db"
            cmd = ["docker", "exec", "-i"]
            if self.password:
                cmd.extend(["-e", f"PGPASSWORD={self.password}"])
            cmd.extend([container, "psql", "-X", "-v", "ON_ERROR_STOP=1", "-q", "-t", "-A"])
            if self.host:
                cmd.extend(["-h", self.host])
            if self.port:
                cmd.extend(["-p", str(self.port)])
            cmd.extend(["-U", self.user, "-d", self.database])
            return cmd, env

        cmd = ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-q", "-t", "-A"]
        if self.host:
            cmd.extend(["-h", self.host])
        if self.port:
            cmd.extend(["-p", str(self.port)])
        cmd.extend(["-U", self.user, "-d", self.database])
        if self.password:
            env["PGPASSWORD"] = self.password
        return cmd, env

    def query_json(self, sql: str) -> Any:
        raw = self.exec_sql(sql).strip()
        if not raw:
            return None
        return json.loads(raw)

    def exec_sql(self, sql: str) -> str:
        cmd, env = self.build_command()
        res = subprocess.run(
            cmd,
            input=sql,
            capture_output=True,
            text=True,
            env=env,
            timeout=self.timeout,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            raise RuntimeError(f"psql failed (exit {res.returncode}): {err[:600]}")
        return res.stdout


# ── catalog introspection & classification ────────────────────────────────

CATALOG_SQL = """
WITH base_tables AS (
    SELECT n.nspname AS schema_name,
           c.relname AS table_name,
           c.oid AS relid
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind = 'r'
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
),
cols AS (
    SELECT bt.relid,
           jsonb_agg(
               jsonb_build_object(
                   'name', a.attname,
                   'type', format_type(a.atttypid, a.atttypmod),
                   'not_null', a.attnotnull,
                   'identity', a.attidentity,
                   'generated', a.attgenerated,
                   'has_default', a.atthasdef,
                   'num', a.attnum
               ) ORDER BY a.attnum
           ) AS columns
    FROM base_tables bt
    JOIN pg_attribute a ON a.attrelid = bt.relid
    WHERE a.attnum > 0 AND NOT a.attisdropped
    GROUP BY bt.relid
),
pks AS (
    SELECT con.conrelid AS relid,
           jsonb_agg(a.attname ORDER BY u.ord) AS pk_cols,
           jsonb_agg(format_type(a.atttypid, a.atttypmod) ORDER BY u.ord) AS pk_types
    FROM pg_constraint con
    JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS u(attnum, ord) ON true
    JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = u.attnum
    WHERE con.contype = 'p'
    GROUP BY con.conrelid
),
uniques AS (
    SELECT i.indrelid AS relid,
           jsonb_agg(
               jsonb_build_object(
                   'name', ic.relname,
                   'definition', pg_get_indexdef(i.indexrelid),
                   'partial', (i.indpred IS NOT NULL),
                   'predicate', pg_get_expr(i.indpred, i.indrelid),
                   'cols', (
                       SELECT jsonb_agg(a.attname ORDER BY k.ord)
                       FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
                       LEFT JOIN pg_attribute a
                         ON a.attrelid = i.indrelid AND a.attnum = k.attnum
                       WHERE k.attnum > 0
                   )
               ) ORDER BY ic.relname
           ) AS unique_indexes
    FROM pg_index i
    JOIN pg_class ic ON ic.oid = i.indexrelid
    WHERE i.indisunique AND NOT i.indisprimary AND i.indisvalid
    GROUP BY i.indrelid
),
trigs AS (
    SELECT t.tgrelid AS relid,
           jsonb_agg(t.tgname ORDER BY t.tgname) AS triggers
    FROM pg_trigger t
    WHERE NOT t.tgisinternal
    GROUP BY t.tgrelid
),
fks AS (
    SELECT con.conrelid AS relid,
           jsonb_agg(DISTINCT rn.nspname || '.' || rc.relname) AS parent_tables
    FROM pg_constraint con
    JOIN pg_class rc ON rc.oid = con.confrelid
    JOIN pg_namespace rn ON rn.oid = rc.relnamespace
    WHERE con.contype = 'f' AND con.conrelid <> con.confrelid
    GROUP BY con.conrelid
)
SELECT COALESCE(jsonb_agg(
    jsonb_build_object(
        'schema', bt.schema_name,
        'table', bt.table_name,
        'fqn', bt.schema_name || '.' || bt.table_name,
        'columns', COALESCE(cols.columns, '[]'::jsonb),
        'pk_cols', COALESCE(pks.pk_cols, '[]'::jsonb),
        'pk_types', COALESCE(pks.pk_types, '[]'::jsonb),
        'unique_indexes', COALESCE(uniques.unique_indexes, '[]'::jsonb),
        'triggers', COALESCE(trigs.triggers, '[]'::jsonb),
        'parent_tables', COALESCE(fks.parent_tables, '[]'::jsonb)
    ) ORDER BY bt.schema_name, bt.table_name
), '[]'::jsonb)::text
FROM base_tables bt
LEFT JOIN cols ON cols.relid = bt.relid
LEFT JOIN pks ON pks.relid = bt.relid
LEFT JOIN uniques ON uniques.relid = bt.relid
LEFT JOIN trigs ON trigs.relid = bt.relid
LEFT JOIN fks ON fks.relid = bt.relid;
"""


def classify_table(
    meta: Dict[str, Any],
    excluded_tables: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Classify a table's merge strategy strictly from its PostgreSQL catalog metadata."""
    excl = DEFAULT_EXCLUDED_TABLES if excluded_tables is None else excluded_tables
    schema = meta["schema"]
    table = meta["table"]
    fqn = f"{schema}.{table}"
    cols = meta.get("columns") or []
    pk_cols = list(meta.get("pk_cols") or [])
    pk_types = list(meta.get("pk_types") or [])
    triggers = list(meta.get("triggers") or [])

    col_names = [c["name"] for c in cols]
    identity_cols = [
        c["name"] for c in cols
        if c.get("identity") in ("a", "d") and c["name"] not in pk_cols
    ]
    generated_cols = [c["name"] for c in cols if (c.get("generated") or "") != ""]
    omitted_cols = sorted(set(identity_cols) | set(generated_cols))
    writable_cols = [c["name"] for c in cols if c["name"] not in omitted_cols]

    # Detect timestamp columns that reflect write activity
    write_ts_cols: List[Dict[str, str]] = []
    for c in cols:
        ctype = c.get("type", "")
        cname = c["name"]
        if cname in NON_WRITE_TS_COLS or NON_WRITE_TS_RE.search(cname):
            continue
        if ctype in ("timestamp with time zone", "timestamp without time zone"):
            write_ts_cols.append({"name": cname, "type": ctype})

    lww_col = next((n for n in LWW_COL_PRIORITY if n in col_names), None)
    is_scd4 = (
        table.endswith("_history")
        and "id" in col_names
        and "recorded_on_dt" in col_names
        and "recorded_until_dt" in col_names
    )
    has_immutable_trigger = any(IMMUTABLE_TRIGGER_RE.search(t) for t in triggers)
    has_int_pk = any(t.split("(")[0].strip() in INTEGER_TYPES for t in pk_types)

    if is_excluded_schema(schema) or fqn in excl:
        merge_class = "excluded"
        reason = "excluded schema or operational/watermark/ledger table"
    elif not pk_cols:
        merge_class = "no-pk"
        reason = "table has no primary key; manual merge required"
    elif has_int_pk:
        merge_class = "int-sequence"
        reason = f"integer PK ({', '.join(f'{c}:{t}' for c, t in zip(pk_cols, pk_types))}) risks sequence collision across split hosts"
    elif identity_cols:
        merge_class = "uuid-plus-identity"
        reason = f"UUID/non-int PK with identity column(s) ({', '.join(identity_cols)}) omitted on INSERT so target mints fresh sequence"
    elif is_scd4:
        merge_class = "uuid-append"
        reason = "SCD4 bitemporal _history table (append + open-version recorded_until_dt reconciliation)"
    elif has_immutable_trigger:
        merge_class = "uuid-append"
        reason = "immutable/append-only trigger present (INSERT ... ON CONFLICT DO NOTHING)"
    elif any(c in col_names for c in ("updated_at", "updated")):
        merge_class = "uuid-mutable"
        reason = f"mutable non-int PK table (strict LWW via {lww_col})"
    else:
        merge_class = "uuid-append"
        reason = "append-only non-int PK table (INSERT ... ON CONFLICT DO NOTHING)"

    return {
        "schema": schema,
        "table": table,
        "fqn": fqn,
        "merge_class": merge_class,
        "reason": reason,
        "pk_cols": pk_cols,
        "pk_types": pk_types,
        "writable_cols": writable_cols,
        "omitted_cols": omitted_cols,
        "identity_cols": identity_cols,
        "generated_cols": generated_cols,
        "write_ts_cols": write_ts_cols,
        "lww_col": lww_col,
        "is_scd4": is_scd4,
        "unique_indexes": meta.get("unique_indexes") or [],
        "parent_tables": meta.get("parent_tables") or [],
    }


def toposort_tables(tables: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Topologically order tables so FK parents are merged before children.

    Deterministic tie-breaking by FQN; cycles (if any) are appended stably.
    """
    by_fqn = {t["fqn"]: t for t in tables}
    fqns = set(by_fqn)
    indeg: Dict[str, int] = {f: 0 for f in fqns}
    children: Dict[str, List[str]] = defaultdict(list)

    for fqn, t in by_fqn.items():
        for parent in t.get("parent_tables") or []:
            if parent in fqns and parent != fqn:
                children[parent].append(fqn)
                indeg[fqn] += 1

    ready = deque(sorted(f for f, d in indeg.items() if d == 0))
    ordered: List[str] = []
    while ready:
        cur = ready.popleft()
        ordered.append(cur)
        for ch in sorted(children.get(cur, [])):
            indeg[ch] -= 1
            if indeg[ch] == 0:
                ready.append(ch)
                ready = deque(sorted(ready))

    if len(ordered) < len(fqns):
        for rem in sorted(fqns - set(ordered)):
            ordered.append(rem)
    return [by_fqn[f] for f in ordered]


def build_since_predicate(write_ts_cols: List[Dict[str, str]], since_iso: str) -> Optional[str]:
    """Build SQL WHERE clause selecting rows written/updated at or after `since_iso`."""
    if not write_ts_cols:
        return None
    terms = []
    for col in write_ts_cols:
        cname = qident(col["name"])
        if col["type"] == "timestamp without time zone":
            terms.append(f"{cname} >= ({qlit(since_iso)}::timestamptz AT TIME ZONE 'UTC')")
        else:
            terms.append(f"{cname} >= {qlit(since_iso)}::timestamptz")
    return "(" + " OR ".join(terms) + ")"


# ── schema parity fingerprint ─────────────────────────────────────────────

def collect_schema_fingerprint(runner: PsqlRunner) -> Dict[str, Any]:
    """Read all migration/schema_version ledger tables into a deterministic fingerprint."""
    ledgers = runner.query_json("""
        SELECT COALESCE(jsonb_agg(
            jsonb_build_object('schema', table_schema, 'table', table_name)
            ORDER BY table_schema, table_name
        ), '[]'::jsonb)::text
        FROM information_schema.tables
        WHERE table_type = 'BASE TABLE'
          AND table_schema NOT IN ('pg_catalog', 'information_schema', 'scratch')
          AND table_name ~* '(schema_version|migration_ledger|flyway_schema_history)';
    """) or []

    ledger_state: Dict[str, Any] = {}
    for entry in ledgers:
        sch, tbl = entry["schema"], entry["table"]
        fqn = f"{sch}.{tbl}"
        if is_excluded_schema(sch):
            continue
        rows = runner.query_json(f"""
            SELECT jsonb_build_object(
                'count', (SELECT count(*) FROM {qtable(sch, tbl)}),
                'rows_hash', COALESCE(
                    (SELECT md5(string_agg(row_txt, E'\\n' ORDER BY row_txt))
                     FROM (SELECT to_jsonb(t)::text AS row_txt FROM {qtable(sch, tbl)} t) sub),
                    'empty'
                )
            )::text;
        """)
        ledger_state[fqn] = rows

    return {
        "ledgers": ledger_state,
        "sha256": canonical_sha256(ledger_state),
    }


def collect_server_info(runner: PsqlRunner) -> Dict[str, Any]:
    return runner.query_json("""
        SELECT jsonb_build_object(
            'server_version', current_setting('server_version'),
            'wal_level', current_setting('wal_level'),
            'postmaster_start', pg_postmaster_start_time()::text,
            'current_wal_lsn', pg_current_wal_lsn()::text,
            'database', current_database(),
            'now_utc', (now() AT TIME ZONE 'UTC')::text
        )::text;
    """) or {}


# ── scan & export ─────────────────────────────────────────────────────────

def scan_deltas(
    runner: PsqlRunner,
    since_iso: str,
    excluded_tables: Optional[Set[str]] = None,
    include_excluded: bool = False,
) -> Dict[str, Any]:
    catalog = runner.query_json(CATALOG_SQL) or []
    classified = [classify_table(m, excluded_tables=excluded_tables) for m in catalog]

    # Single round-trip per candidate table with timestamp columns, batched via DO/temp table
    candidates = [
        c for c in classified
        if c["write_ts_cols"] and (include_excluded or c["merge_class"] != "excluded")
    ]
    no_ts_active = [
        c["fqn"] for c in classified
        if not c["write_ts_cols"] and c["merge_class"] not in ("excluded",)
    ]

    counts: Dict[str, Dict[str, Any]] = {}
    if candidates:
        parts = []
        for idx, c in enumerate(candidates):
            pred = build_since_predicate(c["write_ts_cols"], since_iso)
            order_col = qident(c["lww_col"] or c["write_ts_cols"][0]["name"])
            parts.append(
                f"SELECT {qlit(c['fqn'])} AS fqn, count(*)::bigint AS cnt, "
                f"max({order_col})::text AS max_ts "
                f"FROM {qtable(c['schema'], c['table'])} WHERE {pred}"
            )
        # Chunk UNION ALL into batches of 40 tables to keep query plans tiny
        for i in range(0, len(parts), 40):
            batch_sql = (
                "SELECT COALESCE(jsonb_agg(row_to_json(q)), '[]'::jsonb)::text "
                "FROM (" + "\nUNION ALL\n".join(parts[i:i + 40]) + ") q WHERE q.cnt > 0;"
            )
            hits = runner.query_json(batch_sql) or []
            for h in hits:
                counts[h["fqn"]] = {"count": int(h["cnt"]), "max_ts": h["max_ts"]}

    # Also check pg_stat_user_tables for updates/deletes on tables without timestamps
    stat_hits = runner.query_json("""
        SELECT COALESCE(jsonb_agg(jsonb_build_object(
            'fqn', schemaname || '.' || relname,
            'ins', n_tup_ins, 'upd', n_tup_upd, 'del', n_tup_del
        )), '[]'::jsonb)::text
        FROM pg_stat_user_tables
        WHERE n_tup_upd > 0 OR n_tup_del > 0;
    """) or []

    results = []
    for c in classified:
        if c["fqn"] in counts:
            entry = dict(c)
            entry["delta_count"] = counts[c["fqn"]]["count"]
            entry["max_ts"] = counts[c["fqn"]]["max_ts"]
            results.append(entry)

    ordered = toposort_tables(results)
    return {
        "since": since_iso,
        "server": collect_server_info(runner),
        "schema_fingerprint": collect_schema_fingerprint(runner),
        "tables": ordered,
        "stat_upd_del": stat_hits,
        "tables_without_timestamp_count": len(no_ts_active),
    }


def export_bundle(
    runner: PsqlRunner,
    since_iso: str,
    excluded_tables: Optional[Set[str]] = None,
    include_int_sequence: bool = False,
    include_excluded: bool = False,
) -> Dict[str, Any]:
    scan = scan_deltas(
        runner,
        since_iso=since_iso,
        excluded_tables=excluded_tables,
        include_excluded=include_excluded,
    )

    exported_tables: List[Dict[str, Any]] = []
    skipped_tables: List[Dict[str, Any]] = []

    for tbl in scan["tables"]:
        mclass = tbl["merge_class"]
        if mclass == "excluded" and not include_excluded:
            skipped_tables.append({
                "fqn": tbl["fqn"],
                "merge_class": mclass,
                "delta_count": tbl["delta_count"],
                "max_ts": tbl["max_ts"],
                "reason": tbl["reason"],
            })
            continue
        if mclass in ("int-sequence", "no-pk") and not include_int_sequence:
            skipped_tables.append({
                "fqn": tbl["fqn"],
                "merge_class": mclass,
                "delta_count": tbl["delta_count"],
                "max_ts": tbl["max_ts"],
                "reason": tbl["reason"],
            })
            continue

        pred = build_since_predicate(tbl["write_ts_cols"], since_iso)
        order_expr = ", ".join(
            [qident(tbl["lww_col"]) + " ASC NULLS LAST"] if tbl["lww_col"] else []
        )
        pk_order = ", ".join(qident(c) + " ASC" for c in tbl["pk_cols"])
        full_order = ", ".join(x for x in (order_expr, pk_order) if x)

        rows = runner.query_json(f"""
            SELECT COALESCE(jsonb_agg(row_to_json(t) ORDER BY {full_order}), '[]'::jsonb)::text
            FROM {qtable(tbl['schema'], tbl['table'])} t
            WHERE {pred};
        """) or []

        # Strip omitted identity/generated columns from exported row dicts cleanly
        omitted_set = set(tbl["omitted_cols"])
        clean_rows = [
            {k: v for k, v in row.items() if k not in omitted_set}
            for row in rows
        ]

        exported_tables.append({
            "schema": tbl["schema"],
            "table": tbl["table"],
            "fqn": tbl["fqn"],
            "merge_class": mclass,
            "reason": tbl["reason"],
            "pk_cols": tbl["pk_cols"],
            "pk_types": tbl["pk_types"],
            "writable_cols": tbl["writable_cols"],
            "omitted_cols": tbl["omitted_cols"],
            "lww_col": tbl["lww_col"],
            "is_scd4": tbl["is_scd4"],
            "unique_indexes": tbl["unique_indexes"],
            "parent_tables": tbl["parent_tables"],
            "row_count": len(clean_rows),
            "rows": clean_rows,
        })

    payload = {
        "bundle_format": BUNDLE_FORMAT,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "exported_from_host": socket.gethostname(),
        "since": since_iso,
        "source": scan["server"],
        "schema_fingerprint": scan["schema_fingerprint"],
        "tables": exported_tables,
        "skipped_tables": skipped_tables,
    }
    return {
        **payload,
        "content_sha256": canonical_sha256(payload),
    }


def verify_bundle_checksum(bundle: Dict[str, Any]) -> Tuple[bool, str]:
    if bundle.get("bundle_format") != BUNDLE_FORMAT:
        return False, f"unsupported bundle_format: {bundle.get('bundle_format')!r}"
    claimed = bundle.get("content_sha256")
    if not claimed:
        return False, "missing content_sha256"
    payload = {k: v for k, v in bundle.items() if k != "content_sha256"}
    actual = canonical_sha256(payload)
    if actual != claimed:
        return False, f"checksum mismatch: claimed={claimed[:16]} actual={actual[:16]}"
    return True, actual


# ── merge SQL generation & preflight / apply ──────────────────────────────

def build_table_preflight_sql(tbl: Dict[str, Any]) -> str:
    """Read-only SQL classifying every incoming row on target DB."""
    sch, name = tbl["schema"], tbl["table"]
    fqn = qtable(sch, name)
    pk_cols = tbl["pk_cols"]
    rows_lit = dollar_quote(json.dumps(tbl["rows"], ensure_ascii=False), "ROWS_JSON")
    pk_join = " AND ".join(f"t.{qident(c)} = s.{qident(c)}" for c in pk_cols)

    # LWW update check for uuid-mutable (handles NULL -> non-NULL updates)
    if tbl["merge_class"] == "uuid-mutable" and tbl.get("lww_col"):
        lww = qident(tbl["lww_col"])
        upd_cond = (
            f"t.{qident(pk_cols[0])} IS NOT NULL AND "
            f"((t.{lww} IS NULL AND s.{lww} IS NOT NULL) OR s.{lww} > t.{lww})"
        )
    else:
        upd_cond = "FALSE"

    # Special role_leases active conflict check
    role_lease_checks = "0::bigint AS active_lease_stale_conflicts, 0::bigint AS active_lease_live_conflicts"
    if tbl["fqn"] == "tackle.role_leases":
        role_lease_checks = f"""
            (SELECT count(*) FROM src s
             JOIN {fqn} t ON t.role = s.role AND t.channel = s.channel AND t.status = 'ACTIVE' AND t.id <> s.id
             WHERE s.status = 'ACTIVE' AND t.expires_at < now())::bigint AS active_lease_stale_conflicts,
            (SELECT count(*) FROM src s
             JOIN {fqn} t ON t.role = s.role AND t.channel = s.channel AND t.status = 'ACTIVE' AND t.id <> s.id
             WHERE s.status = 'ACTIVE' AND t.expires_at >= now())::bigint AS active_lease_live_conflicts
        """

    # SCD4 dual-open-version check
    scd4_checks = "0::bigint AS scd4_older_open_to_close, 0::bigint AS scd4_newer_open_conflicts"
    if tbl.get("is_scd4"):
        scd4_checks = f"""
            (SELECT count(*) FROM src s
             JOIN {fqn} t ON t.id = s.id AND t.recorded_on_dt < s.recorded_on_dt
               AND t.recorded_until_dt >= {qlit(OPEN_SENTINEL_CUTOFF)}::timestamptz
             WHERE s.recorded_until_dt >= {qlit(OPEN_SENTINEL_CUTOFF)}::timestamptz)::bigint AS scd4_older_open_to_close,
            (SELECT count(*) FROM src s
             JOIN {fqn} t ON t.id = s.id AND t.recorded_on_dt > s.recorded_on_dt
               AND t.recorded_until_dt >= {qlit(OPEN_SENTINEL_CUTOFF)}::timestamptz
             WHERE s.recorded_until_dt >= {qlit(OPEN_SENTINEL_CUTOFF)}::timestamptz)::bigint AS scd4_newer_open_conflicts
        """

    # Generic non-PK unique index conflict check (for simple column unique indexes)
    uniq_subqueries = []
    for ui in tbl.get("unique_indexes") or []:
        ucols = [c for c in (ui.get("cols") or []) if c]
        if not ucols:
            continue
        if tbl["fqn"] == "tackle.role_leases" and ui["name"] == "idx_role_leases_active_per_role_channel":
            continue  # handled explicitly above
        u_join = " AND ".join(f"t.{qident(c)} = s.{qident(c)}" for c in ucols)
        not_pk = " OR ".join(f"t.{qident(c)} <> s.{qident(c)}" for c in pk_cols)
        non_null = " AND ".join(f"s.{qident(c)} IS NOT NULL" for c in ucols)
        if ui.get("partial") and ui.get("predicate"):
            pred = ui["predicate"]
            src_rel = f"(SELECT * FROM src WHERE ({pred})) s"
            tgt_rel = f"(SELECT * FROM {fqn} WHERE ({pred})) t"
        else:
            src_rel = "src s"
            tgt_rel = f"{fqn} t"
        uniq_subqueries.append(
            f"jsonb_build_object('index', {qlit(ui['name'])}, 'conflicts', ("
            f"SELECT count(*) FROM {src_rel} JOIN {tgt_rel} ON ({u_join}) AND ({not_pk}) "
            f"WHERE {non_null}))"
        )
    uniq_expr = (
        "jsonb_build_array(" + ", ".join(uniq_subqueries) + ")"
        if uniq_subqueries else "'[]'::jsonb"
    )

    return f"""
    WITH src AS (
        SELECT (json_populate_record(NULL::{fqn}, elem)).*
        FROM json_array_elements({rows_lit}::json) AS elem
    ),
    joined AS (
        SELECT s.*,
               (t.{qident(pk_cols[0])} IS NULL) AS is_new,
               ({upd_cond}) AS would_update
        FROM src s
        LEFT JOIN {fqn} t ON {pk_join}
    )
    SELECT jsonb_build_object(
        'incoming', (SELECT count(*) FROM src),
        'would_insert', (SELECT count(*) FROM joined WHERE is_new),
        'would_update', (SELECT count(*) FROM joined WHERE NOT is_new AND would_update),
        'would_skip', (SELECT count(*) FROM joined WHERE NOT is_new AND NOT would_update),
        'active_lease_stale_conflicts', (SELECT active_lease_stale_conflicts FROM (SELECT {role_lease_checks}) rl),
        'active_lease_live_conflicts', (SELECT active_lease_live_conflicts FROM (SELECT {role_lease_checks}) rl),
        'scd4_older_open_to_close', (SELECT scd4_older_open_to_close FROM (SELECT {scd4_checks}) sc),
        'scd4_newer_open_conflicts', (SELECT scd4_newer_open_conflicts FROM (SELECT {scd4_checks}) sc),
        'unique_index_checks', {uniq_expr}
    )::text;
    """


def build_table_apply_sql(
    tbl: Dict[str, Any],
    expire_stale_leases: bool = True,
) -> str:
    """Generate idempotent, type-safe SQL block for one table (runs inside outer tx)."""
    sch, name = tbl["schema"], tbl["table"]
    fqn = qtable(sch, name)
    pk_cols = tbl["pk_cols"]
    writable_cols = tbl["writable_cols"]
    rows_lit = dollar_quote(json.dumps(tbl["rows"], ensure_ascii=False), "ROWS_JSON")
    col_list = ", ".join(qident(c) for c in writable_cols)
    src_col_list = ", ".join(f"s.{qident(c)}" for c in writable_cols)
    pk_list = ", ".join(qident(c) for c in pk_cols)

    stmts: List[str] = []

    # 1. Optional stale-lease expiration before inserting an ACTIVE role_leases row
    if tbl["fqn"] == "tackle.role_leases" and expire_stale_leases:
        stmts.append(f"""
        WITH incoming_active AS (
            SELECT (json_populate_record(NULL::{fqn}, elem)).*
            FROM json_array_elements({rows_lit}::json) AS elem
        )
        UPDATE {fqn} t
        SET status = 'EXPIRED',
            release_reason = 'expired',
            updated_at = now()
        FROM incoming_active s
        WHERE s.status = 'ACTIVE'
          AND t.role = s.role
          AND t.channel = s.channel
          AND t.status = 'ACTIVE'
          AND t.id <> s.id
          AND t.expires_at < now();
        """)

    # 2. SCD4 open-version closure when incoming _history row supersedes an older open row
    if tbl.get("is_scd4"):
        stmts.append(f"""
        WITH incoming_open AS (
            SELECT (json_populate_record(NULL::{fqn}, elem)).*
            FROM json_array_elements({rows_lit}::json) AS elem
        )
        UPDATE {fqn} t
        SET recorded_until_dt = s.recorded_on_dt
        FROM incoming_open s
        WHERE s.recorded_until_dt >= {qlit(OPEN_SENTINEL_CUTOFF)}::timestamptz
          AND t.id = s.id
          AND t.recorded_on_dt < s.recorded_on_dt
          AND t.recorded_until_dt >= {qlit(OPEN_SENTINEL_CUTOFF)}::timestamptz;
        """)

    # 3. Main INSERT ... ON CONFLICT
    non_pk = [c for c in writable_cols if c not in pk_cols]
    if tbl["merge_class"] == "uuid-mutable" and tbl.get("lww_col") and non_pk:
        lww = qident(tbl["lww_col"])
        set_clause = ", ".join(f"{qident(c)} = EXCLUDED.{qident(c)}" for c in non_pk)
        conflict_clause = (
            f"ON CONFLICT ({pk_list}) DO UPDATE SET {set_clause} "
            f"WHERE ({fqn}.{lww} IS NULL AND EXCLUDED.{lww} IS NOT NULL) "
            f"OR EXCLUDED.{lww} > {fqn}.{lww}"
        )
    else:
        conflict_clause = f"ON CONFLICT ({pk_list}) DO NOTHING"

    stmts.append(f"""
    WITH src AS (
        SELECT (json_populate_record(NULL::{fqn}, elem)).*
        FROM json_array_elements({rows_lit}::json) AS elem
    ),
    applied AS (
        INSERT INTO {fqn} ({col_list})
        SELECT {src_col_list} FROM src s
        {conflict_clause}
        RETURNING (xmax = 0) AS was_inserted
    )
    INSERT INTO _delta_merge_receipt (fqn, incoming, inserted, updated)
    SELECT {qlit(tbl['fqn'])},
           (SELECT count(*) FROM src),
           count(*) FILTER (WHERE was_inserted),
           count(*) FILTER (WHERE NOT was_inserted)
    FROM applied;
    """)

    return "\n".join(stmts)


def merge_bundle(
    runner: PsqlRunner,
    bundle: Dict[str, Any],
    apply: bool = False,
    rehearse: bool = False,
    allow_schema_drift: bool = False,
    expire_stale_leases: bool = True,
    replication_role: str = "origin",
) -> Tuple[int, Dict[str, Any]]:
    """Run pre-flight checks and optionally rehearse (ROLLBACK) or apply (COMMIT) in one tx."""
    if apply and rehearse:
        return 2, {"status": "refused", "reason": "apply and rehearse are mutually exclusive"}
    ok_sum, sum_detail = verify_bundle_checksum(bundle)
    if not ok_sum:
        return 1, {"status": "refused", "reason": f"bundle integrity failed: {sum_detail}"}

    target_info = collect_server_info(runner)
    target_fp = collect_schema_fingerprint(runner)
    source_fp = bundle.get("schema_fingerprint") or {}

    blockers: List[str] = []
    warnings: List[str] = []

    # 1. Schema parity gate (R9)
    schema_match = target_fp.get("sha256") == source_fp.get("sha256")
    if not schema_match:
        msg = (
            f"schema fingerprint mismatch: source={str(source_fp.get('sha256'))[:12]} "
            f"target={str(target_fp.get('sha256'))[:12]}"
        )
        if allow_schema_drift:
            warnings.append(f"{msg} (overridden via --allow-schema-drift)")
        else:
            blockers.append(msg)

    # 2. Target catalog compatibility check
    target_catalog = {m["fqn"]: m for m in (runner.query_json(CATALOG_SQL) or [])}
    tables = bundle.get("tables") or []
    preflight_reports: List[Dict[str, Any]] = []

    for tbl in tables:
        fqn = tbl["fqn"]
        if tbl["merge_class"] in ("int-sequence", "no-pk"):
            blockers.append(f"{fqn}: merge_class={tbl['merge_class']} cannot be auto-merged safely")
            continue
        tmeta = target_catalog.get(fqn)
        if not tmeta:
            blockers.append(f"{fqn}: table does not exist on target")
            continue
        target_cols = {c["name"] for c in (tmeta.get("columns") or [])}
        missing_cols = [c for c in tbl["writable_cols"] if c not in target_cols]
        if missing_cols:
            blockers.append(f"{fqn}: missing columns on target: {', '.join(missing_cols)}")
            continue
        if not tbl.get("rows"):
            preflight_reports.append({
                "fqn": fqn, "merge_class": tbl["merge_class"],
                "incoming": 0, "would_insert": 0, "would_update": 0, "would_skip": 0,
            })
            continue

        pf = runner.query_json(build_table_preflight_sql(tbl)) or {}
        pf["fqn"] = fqn
        pf["merge_class"] = tbl["merge_class"]
        preflight_reports.append(pf)

        if pf.get("active_lease_live_conflicts", 0) > 0:
            blockers.append(
                f"{fqn}: {pf['active_lease_live_conflicts']} live (unexpired) ACTIVE role_lease conflict(s) on target"
            )
        if pf.get("active_lease_stale_conflicts", 0) > 0 and not expire_stale_leases:
            blockers.append(
                f"{fqn}: {pf['active_lease_stale_conflicts']} stale ACTIVE role_lease conflict(s) (pass --expire-stale-leases)"
            )
        if pf.get("scd4_newer_open_conflicts", 0) > 0:
            blockers.append(
                f"{fqn}: {pf['scd4_newer_open_conflicts']} SCD4 open row(s) on target are NEWER than incoming"
            )
        for uchk in pf.get("unique_index_checks") or []:
            if int(uchk.get("conflicts", 0)) > 0:
                blockers.append(
                    f"{fqn}: {uchk['conflicts']} non-PK unique-index collision(s) on {uchk['index']}"
                )

    mode = "apply" if apply else ("rehearse" if rehearse else "dry-run")
    report: Dict[str, Any] = {
        "mode": mode,
        "bundle_sha256": bundle["content_sha256"],
        "bundle_since": bundle.get("since"),
        "source_host": bundle.get("exported_from_host"),
        "target": target_info,
        "schema_parity": schema_match,
        "warnings": warnings,
        "blockers": blockers,
        "skipped_in_bundle": bundle.get("skipped_tables") or [],
        "preflight": preflight_reports,
    }

    if blockers:
        report["status"] = "blocked"
        return 1, report

    if not apply and not rehearse:
        report["status"] = "dry-run-ok"
        return 0, report

    # Build single atomic transaction (ROLLBACK for rehearse, COMMIT for apply)
    tx_parts = ["BEGIN;"]
    if replication_role != "origin":
        tx_parts.append(f"SET LOCAL session_replication_role = {qlit(replication_role)};")
    tx_parts.append("""
        CREATE TEMP TABLE _delta_merge_receipt (
            fqn text NOT NULL,
            incoming bigint NOT NULL,
            inserted bigint NOT NULL,
            updated bigint NOT NULL
        ) ON COMMIT DROP;
    """)
    for tbl in tables:
        if tbl.get("rows"):
            tx_parts.append(build_table_apply_sql(tbl, expire_stale_leases=expire_stale_leases))
    tx_parts.append("""
        SELECT COALESCE(jsonb_agg(jsonb_build_object(
            'fqn', fqn,
            'incoming', incoming,
            'inserted', inserted,
            'updated', updated,
            'skipped', incoming - inserted - updated
        )), '[]'::jsonb)::text FROM _delta_merge_receipt;
    """)
    tx_parts.append("COMMIT;" if apply else "ROLLBACK;")

    raw_out = runner.exec_sql("\n".join(tx_parts)).strip()
    # Last non-empty line is the JSON array from SELECT
    json_line = next((ln for ln in reversed(raw_out.splitlines()) if ln.strip().startswith("[")), "[]")
    applied_rows = json.loads(json_line)

    if apply:
        report["status"] = "applied"
        report["applied_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        report["applied"] = applied_rows
    else:
        report["status"] = "rehearse-ok"
        report["rehearsed"] = applied_rows
    return 0, report


# ── CLI formatting & entry point ──────────────────────────────────────────

def _add_conn_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--host", default=os.environ.get("PGHOST"), help="PostgreSQL host")
    p.add_argument("--port", type=int, default=int(os.environ["PGPORT"]) if os.environ.get("PGPORT") else None, help="PostgreSQL port")
    p.add_argument("--user", default=os.environ.get("PGUSER", "pguser"), help="PostgreSQL user")
    p.add_argument("--password", default=os.environ.get("PGPASSWORD", "pgpass"), help="PostgreSQL password")
    p.add_argument("--db", default=os.environ.get("PGDATABASE", "nexus"), help="PostgreSQL database")
    p.add_argument("--docker-container", default=os.environ.get("PG_DOCKER_CONTAINER"), help="Run psql via `docker exec -i <name> psql`")
    p.add_argument("--psql-cmd", default=None, help="Explicit psql command string override")


def _runner_from_args(args: argparse.Namespace) -> PsqlRunner:
    return PsqlRunner(
        host=args.host,
        port=args.port,
        user=args.user,
        password=args.password,
        database=args.db,
        docker_container=args.docker_container,
        psql_cmd=shlex.split(args.psql_cmd) if args.psql_cmd else None,
    )


def _print_scan_human(scan: Dict[str, Any]) -> None:
    srv = scan["server"]
    print(f"== pg-delta-sync scan (since {scan['since']}) ==")
    print(f"  DB: {srv.get('database')} | PG {srv.get('server_version')} | wal_level={srv.get('wal_level')} | lsn={srv.get('current_wal_lsn')}")
    print(f"  Schema fingerprint: {scan['schema_fingerprint']['sha256'][:16]} ({len(scan['schema_fingerprint']['ledgers'])} ledgers)")
    print(f"  Modified tables ({len(scan['tables'])}):")
    for t in scan["tables"]:
        print(
            f"    - {t['fqn']:36s} class={t['merge_class']:18s} "
            f"rows={t['delta_count']:<6d} max={t['max_ts']}"
        )


def _print_merge_human(report: Dict[str, Any]) -> None:
    print(f"== pg-delta-sync merge ({report.get('mode')}) -> {report.get('status')} ==")
    print(f"  Bundle sha256: {str(report.get('bundle_sha256'))[:16]} | since={report.get('bundle_since')} | schema_parity={report.get('schema_parity')}")
    for w in report.get("warnings") or []:
        print(f"  [WARN]  {w}")
    for b in report.get("blockers") or []:
        print(f"  [BLOCK] {b}")
    for pf in report.get("preflight") or []:
        print(
            f"  [PRE]   {pf['fqn']:34s} class={pf['merge_class']:18s} "
            f"in={pf['incoming']} ins={pf['would_insert']} upd={pf['would_update']} skip={pf['would_skip']}"
        )
    for ap in report.get("applied") or []:
        print(
            f"  [APPLY] {ap['fqn']:34s} in={ap['incoming']} "
            f"inserted={ap['inserted']} updated={ap['updated']} skipped={ap['skipped']}"
        )
    for rh in report.get("rehearsed") or []:
        print(
            f"  [REH]   {rh['fqn']:34s} in={rh['incoming']} "
            f"inserted={rh['inserted']} updated={rh['updated']} skipped={rh['skipped']} (rolled back)"
        )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Schema-aware PostgreSQL delta export & merge for Nexus failover cutback",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Read-only scan of post-cutoff writes")
    _add_conn_args(p_scan)
    p_scan.add_argument("--since", required=True, help="ISO-8601 UTC cutoff (e.g. 2026-12-19T07:00:00Z)")
    p_scan.add_argument("--include-excluded", action="store_true", help="Include excluded operational/telemetry tables")
    p_scan.add_argument("--exclude-table", action="append", default=[], help="Additional schema.table to exclude")
    p_scan.add_argument("--json", action="store_true", help="Emit JSON report")

    p_exp = sub.add_parser("export", help="Export SHA-256-verified FK-ordered delta bundle")
    _add_conn_args(p_exp)
    p_exp.add_argument("--since", required=True, help="ISO-8601 UTC cutoff")
    p_exp.add_argument("--out", required=True, help="Output bundle JSON path")
    p_exp.add_argument("--include-int-sequence", action="store_true", help="Include int-sequence tables (unsafe for auto-merge)")
    p_exp.add_argument("--include-excluded", action="store_true", help="Include excluded operational tables")
    p_exp.add_argument("--exclude-table", action="append", default=[], help="Additional schema.table to exclude")

    p_mrg = sub.add_parser("merge", help="Preflight and optionally apply a delta bundle into target PG")
    _add_conn_args(p_mrg)
    p_mrg.add_argument("--bundle", required=True, help="Path to delta bundle JSON")
    mode_grp = p_mrg.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", default=True, help="Preflight only, zero mutations (default)")
    mode_grp.add_argument("--rehearse", action="store_true", default=False, help="Run full merge SQL inside BEGIN...ROLLBACK (zero committed changes)")
    mode_grp.add_argument("--apply", action="store_true", default=False, help="Apply merge inside a single COMMIT transaction")
    p_mrg.add_argument("--allow-schema-drift", action="store_true", help="Proceed even if schema ledger fingerprint differs")
    p_mrg.add_argument("--no-expire-stale-leases", action="store_true", help="Refuse instead of expiring past-due ACTIVE role_leases")
    p_mrg.add_argument("--replication-role", choices=["origin", "replica"], default="origin", help="PostgreSQL session_replication_role (default: origin)")
    p_mrg.add_argument("--receipt-out", default=None, help="Optional path to write JSON merge receipt")
    p_mrg.add_argument("--json", action="store_true", help="Emit JSON report")

    args = parser.parse_args(argv)
    runner = _runner_from_args(args)

    if args.cmd == "scan":
        excl = DEFAULT_EXCLUDED_TABLES | set(args.exclude_table)
        scan = scan_deltas(runner, since_iso=args.since, excluded_tables=excl, include_excluded=args.include_excluded)
        if args.json:
            print(json.dumps(scan, indent=2))
        else:
            _print_scan_human(scan)
        return 0

    if args.cmd == "export":
        excl = DEFAULT_EXCLUDED_TABLES | set(args.exclude_table)
        bundle = export_bundle(
            runner,
            since_iso=args.since,
            excluded_tables=excl,
            include_int_sequence=args.include_int_sequence,
            include_excluded=args.include_excluded,
        )
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(bundle, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({
            "out": str(out_path),
            "content_sha256": bundle["content_sha256"],
            "exported_tables": [
                {"fqn": t["fqn"], "class": t["merge_class"], "rows": t["row_count"]}
                for t in bundle["tables"]
            ],
            "skipped_tables": bundle["skipped_tables"],
        }, indent=2))
        return 0

    if args.cmd == "merge":
        bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8"))
        rc, report = merge_bundle(
            runner,
            bundle=bundle,
            apply=bool(args.apply),
            rehearse=bool(args.rehearse),
            allow_schema_drift=bool(args.allow_schema_drift),
            expire_stale_leases=not bool(args.no_expire_stale_leases),
            replication_role=args.replication_role,
        )
        if args.receipt_out:
            rp = Path(args.receipt_out)
            rp.parent.mkdir(parents=True, exist_ok=True)
            rp.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            _print_merge_human(report)
        return rc

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
