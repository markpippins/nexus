"""Shared PostgreSQL & Redis endpoint resolution and SQL execution for continuity.

Supports both single-host local Docker deployments (``docker exec -i pgvector_db
psql ...``) and distributed fleet hosts configured via ``NEXUS_DB_DSN`` or
libpq ``PGHOST``/``PGPORT``/``PGDATABASE``/``PGUSER``/``PGPASSWORD`` (typically
loaded from ``~/.config/nexus/fleet.env`` by ``bin/freebuff-boot.py``).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any, Callable, List, Mapping, Optional, Tuple
from urllib.parse import quote, urlparse, urlunsplit


def _format_pg_uri(authority: str, db: str) -> str:
    return urlunsplit(("postgresql", authority, f"/{db}", "", ""))


DEFAULT_PG_DSN = _format_pg_uri("pguser@localhost:5432", "nexus")
DEFAULT_PSQL = [
    "docker", "exec", "-i", "pgvector_db", "psql",
    "-U", "pguser", "-d", "nexus", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
]
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def build_pg_dsn_from_env(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Build a PostgreSQL DSN from libpq PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD."""
    e = os.environ if env is None else env
    host = (e.get("PGHOST") or "").strip()
    if not host:
        return None
    port = (e.get("PGPORT") or "5432").strip() or "5432"
    db = (e.get("PGDATABASE") or "nexus").strip() or "nexus"
    user = (e.get("PGUSER") or "pguser").strip() or "pguser"
    cred = e.get("PGPASSWORD")
    host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
    u = quote(user, safe="")
    d = quote(db, safe="")
    authority = f"{u}:{quote(cred, safe='')}@{host_part}:{port}" if cred else f"{u}@{host_part}:{port}"
    return _format_pg_uri(authority, d)


def resolve_remote_pg_dsn(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Return an explicit/remote PostgreSQL DSN if configured, else None.

    Returns a DSN when ``NEXUS_DB_DSN`` or ``NEXUS_PG_DSN`` is set, or when
    ``PGHOST`` points at a non-local host (anything other than localhost,
    127.0.0.1, or ::1). Returns None when no remote DB target is configured,
    preserving the single-host Docker fallback.
    """
    e = os.environ if env is None else env
    for key in ("NEXUS_DB_DSN", "NEXUS_PG_DSN"):
        val = (e.get(key) or "").strip()
        if val:
            return val
    host = (e.get("PGHOST") or "").strip()
    if host and host.lower() not in _LOCAL_HOSTS:
        return build_pg_dsn_from_env(e)
    return None


def resolve_pg_dsn(
    env: Optional[Mapping[str, str]] = None,
    *,
    prefer_blackboard: bool = True,
) -> str:
    """Resolve a PostgreSQL DSN for direct client connections (e.g. psycopg2).

    Precedence (when ``prefer_blackboard=True``):
      NEXUS_BLACKBOARD_DSN > NEXUS_DB_DSN > NEXUS_PG_DSN > PGHOST* > localhost default
    """
    e = os.environ if env is None else env
    keys = (
        ("NEXUS_BLACKBOARD_DSN", "NEXUS_DB_DSN", "NEXUS_PG_DSN")
        if prefer_blackboard
        else ("NEXUS_DB_DSN", "NEXUS_PG_DSN", "NEXUS_BLACKBOARD_DSN")
    )
    for key in keys:
        val = (e.get(key) or "").strip()
        if val:
            return val
    from_pg = build_pg_dsn_from_env(e)
    if from_pg:
        return from_pg
    return DEFAULT_PG_DSN


def _parse_port(raw: Optional[str], default: int = 6379) -> int:
    try:
        val = int((raw or "").strip())
        return val if val > 0 else default
    except (TypeError, ValueError):
        return default


def resolve_redis_endpoint(env: Optional[Mapping[str, str]] = None) -> Tuple[str, int]:
    """Resolve Redis (host, port) from fleet/env configuration.

    Precedence:
      NEXUS_REDIS_HOST > NEXUS_REDIS_URL > REDIS_HOST > REDIS_URL > localhost
    with port from the URL (when present), else NEXUS_REDIS_PORT > REDIS_PORT > 6379.
    """
    e = os.environ if env is None else env
    fallback_port = _parse_port(e.get("NEXUS_REDIS_PORT") or e.get("REDIS_PORT"), 6379)

    nexus_host = (e.get("NEXUS_REDIS_HOST") or "").strip()
    if nexus_host:
        return nexus_host, fallback_port

    nexus_url = (e.get("NEXUS_REDIS_URL") or "").strip()
    if nexus_url:
        parsed = urlparse(nexus_url if "://" in nexus_url else f"redis://{nexus_url}")
        return parsed.hostname or "localhost", parsed.port or fallback_port

    redis_host = (e.get("REDIS_HOST") or "").strip()
    if redis_host:
        return redis_host, fallback_port

    redis_url = (e.get("REDIS_URL") or "").strip()
    if redis_url:
        parsed = urlparse(redis_url if "://" in redis_url else f"redis://{redis_url}")
        return parsed.hostname or "localhost", parsed.port or fallback_port

    return "localhost", fallback_port


def psql_args(
    env: Optional[Mapping[str, str]] = None,
    *,
    default_psql: Optional[List[str]] = None,
) -> List[str]:
    """Resolve the psql argv for subprocess SQL execution."""
    e = os.environ if env is None else env
    override = [a for a in e.get("CONTINUITY_PSQL_ARGS", "").split("\x1f") if a]
    if override:
        return override
    remote_dsn = resolve_remote_pg_dsn(e)
    if remote_dsn:
        psql_bin = shutil.which("psql")
        if psql_bin:
            return [psql_bin, remote_dsn, "-X", "-qAt", "-v", "ON_ERROR_STOP=1"]
    return list(default_psql if default_psql is not None else DEFAULT_PSQL)


def _format_cell(val: Any) -> str:
    """Format one DB cell to match ``psql -X -qAt`` rendering (booleans as t/f)."""
    if val is None:
        return ""
    if isinstance(val, bool):
        return "t" if val else "f"
    return str(val)


def _format_psycopg2_rows(rows: List[Tuple[Any, ...]]) -> str:
    return "\n".join(
        "|".join(_format_cell(cell) for cell in row)
        for row in rows
    ).strip()


def _with_connect_timeout(dsn: str, timeout: int) -> str:
    """Attach libpq connect_timeout to a URI or conninfo DSN if not already set."""
    if "connect_timeout" in dsn:
        return dsn
    if "://" in dsn:
        sep = "&" if "?" in dsn else "?"
        return f"{dsn}{sep}connect_timeout={int(timeout)}"
    return f"{dsn} connect_timeout={int(timeout)}"


def exec_sql_psycopg2(dsn: str, sql: str, timeout: int = 5) -> str:
    """Execute one SQL statement via psycopg2, returning ``psql -qAt``-formatted output."""
    import psycopg2  # type: ignore

    conn = psycopg2.connect(_with_connect_timeout(dsn, timeout))
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            if cur.description is None:
                conn.commit()
                return ""
            rows = cur.fetchall()
            conn.commit()
            return _format_psycopg2_rows(rows)
    except Exception as e:
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        pgcode = getattr(e, "pgcode", None)
        msg = str(e).strip()
        if pgcode and pgcode not in msg:
            msg = f"{msg} ({pgcode})"
        raise RuntimeError(msg[:300]) from e
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _run_psql_cmd(cmd: List[str], sql: str) -> str:
    r = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "psql error").strip()[:300])
    return r.stdout.strip()


def default_exec_fn(
    env: Optional[Mapping[str, str]] = None,
    *,
    default_psql: Optional[List[str]] = None,
) -> Callable[[str], str]:
    """Return a SQL executor honoring CONTINUITY_PSQL_ARGS, remote PG env, or Docker fallback.

    Routing precedence:
      1. ``CONTINUITY_PSQL_ARGS`` (explicit override — always wins).
      2. Remote/explicit PG target (``NEXUS_DB_DSN``, ``NEXUS_PG_DSN``, or non-local
         ``PGHOST``): prefer ``psycopg2`` if importable, else local ``psql`` binary
         against the DSN. Never falls back to local ``docker exec pgvector_db``
         when a remote database is configured.
      3. Single-host local fallback: ``docker exec -i pgvector_db psql ...``.
    """
    def exec_fn(sql: str) -> str:
        e = os.environ if env is None else env
        override = [a for a in e.get("CONTINUITY_PSQL_ARGS", "").split("\x1f") if a]
        if override:
            return _run_psql_cmd(override, sql)

        remote_dsn = resolve_remote_pg_dsn(e)
        if remote_dsn:
            try:
                import psycopg2  # noqa: F401
                has_psycopg2 = True
            except ImportError:
                has_psycopg2 = False
            if has_psycopg2:
                return exec_sql_psycopg2(remote_dsn, sql)
            psql_bin = shutil.which("psql")
            if psql_bin:
                return _run_psql_cmd(
                    [psql_bin, remote_dsn, "-X", "-qAt", "-v", "ON_ERROR_STOP=1"],
                    sql,
                )
            raise RuntimeError(
                "remote PostgreSQL configured via NEXUS_DB_DSN/PGHOST, "
                "but neither psycopg2 nor psql is available"
            )

        cmd = list(default_psql if default_psql is not None else DEFAULT_PSQL)
        return _run_psql_cmd(cmd, sql)

    return exec_fn
