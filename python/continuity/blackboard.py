"""blackboard — boot-shim slice 2 (thread 88385a46, V192 companion).

Renders the per-role coordination digest from nebula.v_coordination_blackboard
at session start, with a read-through Redis TTL cache.

Design contract (position post 97131e6f, hardening points 1-3):
- READ-ONLY: this module never writes blackboard items. The only write it may
  perform is the deliberate checkpoint advance (advance_checkpoints), which is
  an explicit agent act (--blackboard-advance), never automatic.
- Degrade, never fail: absent view (V192 not applied) -> inert-skip; PG down ->
  degraded; Redis down -> render without cache. Nothing here raises to the
  caller on environmental conditions; the shim's boot is never failed.
- Cache: one key per role (nexus:blackboard:<role>), JSON payload, TTL
  seconds (default 300). Read-through: PG is queried only on miss. Redis
  speaks the house raw-socket protocol (cascade-event-bridge precedent —
  no client dependency).

Bucket vocabulary is To Do lifecycle policy v0.1 (ac2d1382): action-needed,
awaiting-pickup, stale, in-flight, done, unrouted (to-do fold); action-needed,
seen (inbox fold); checkpoint (freshness rows).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import socket

from continuity._pg import resolve_pg_dsn, resolve_redis_endpoint

VIEW = "nebula.v_coordination_blackboard"
TODO_BUCKETS = ("action-needed", "awaiting-pickup", "stale",
                "in-flight", "done", "unrouted")
INBOX_BUCKETS = ("action-needed", "seen")
CACHE_PREFIX = "nexus:blackboard:"
DEFAULT_SCOPE = "default"
DEFAULT_TTL = 300

DIGEST_VERSION = "bb-v0.1"


# ── Redis (zero-dependency, house raw-socket pattern) ────────────────────────

class _BufReader:
    """Buffered socket reader: never loses bytes past a CRLF (a raw recv in
    the line reader would drop bulk payloads arriving in the same segment)."""

    def __init__(self, sock):
        self.sock = sock
        self.buf = b""

    def _fill(self):
        chunk = self.sock.recv(4096)
        if not chunk:
            raise EOFError("redis closed connection")
        self.buf += chunk

    def read_line(self) -> bytes:
        """One CRLF-terminated line, terminator INCLUDED."""
        while b"\r\n" not in self.buf:
            self._fill()
        i = self.buf.index(b"\r\n")
        line, self.buf = self.buf[:i + 2], self.buf[i + 2:]
        return line

    def read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            self._fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


def _redis_cmd(sock, *parts: bytes) -> bytes | None:
    """Send one RESP array command, read one reply (None on nil)."""
    out = [b"*%d\r\n" % len(parts)]
    for p in parts:
        out.append(b"$%d\r\n%s\r\n" % (len(p), p))
    sock.sendall(b"".join(out))
    r = _BufReader(sock)
    line = r.read_line()
    t, rest = line[:1], line[1:-2]
    if t == b"$":
        n = int(rest)
        if n == -1:
            return None
        body = r.read_exact(n)
        r.read_exact(2)  # trailing CRLF
        return body
    if t in (b"+", b":"):
        return rest
    if t == b"-":
        raise RuntimeError(rest.decode(errors="replace"))
    raise RuntimeError(f"unexpected RESP type {t!r}")


class RedisCache:
    """Minimal GET/SET-EX read-through cache. `available` flips False on any
    environmental failure so callers degrade instead of retrying.

    When `host` or `port` is omitted (None), resolves from the environment
    (NEXUS_REDIS_HOST / NEXUS_REDIS_URL / REDIS_HOST / REDIS_URL /
    NEXUS_REDIS_PORT / REDIS_PORT), falling back to localhost:6379.
    """

    def __init__(self, host: str | None = None, port: int | None = None, timeout: float = 1.5):
        env_host, env_port = resolve_redis_endpoint()
        self.host = host if host is not None else env_host
        self.port = int(port) if port is not None else env_port
        self.timeout = timeout
        self.available = True

    def _conn(self):
        s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        s.settimeout(self.timeout)
        return s

    def get(self, key: str):
        if not self.available:
            return None
        try:
            with self._conn() as s:
                return _redis_cmd(s, b"GET", key.encode())
        except Exception:  # noqa: BLE001 — degrade to no-cache
            self.available = False
            return None

    def setex(self, key: str, ttl: int, value: str) -> None:
        if not self.available:
            return
        try:
            with self._conn() as s:
                _redis_cmd(s, b"SET", key.encode(), value.encode(),
                           b"EX", str(int(ttl)).encode())
        except Exception:  # noqa: BLE001
            self.available = False


# ── DB surface ───────────────────────────────────────────────────────────────

def view_present(conn) -> bool:
    """Inert gate: is nebula.v_coordination_blackboard live?"""
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (VIEW,))
        return bool(cur.fetchone()[0])


def canonical_scope(scope: str | None) -> str:
    """Canonical form for coordination isolation scope (default -> 'default')."""
    cleaned = (scope or "").strip()
    return cleaned if cleaned else DEFAULT_SCOPE


def cache_key_for(role: str, scope: str | None = None) -> str:
    """Redis cache key: `nexus:blackboard:<role>` for default scope, or
    `nexus:blackboard:<role>:<scope>` when a non-default scope is active."""
    r = canonical_role(role)
    s = canonical_scope(scope)
    if s == DEFAULT_SCOPE:
        return CACHE_PREFIX + r
    return f"{CACHE_PREFIX}{r}:{s}"


def _is_missing_scope_column_error(exc: Exception) -> bool:
    code = getattr(exc, "pgcode", None)
    if code in ("42703", "42P10"):
        return True
    msg = str(exc).lower()
    return 'column "scope" does not exist' in msg or "no unique or exclusion constraint" in msg


def _to_utc_comparable(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        raw = str(value).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _format_checkpoint_reason(last_reviewed_at) -> str:
    dt = _to_utc_comparable(last_reviewed_at)
    if dt is None or dt.timestamp() == 0:
        return "never reviewed"
    return f"reviewed {dt.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M')}Z"


def fetch_role_rows(conn, role: str, scope: str = DEFAULT_SCOPE) -> list[dict]:
    role = canonical_role(role)
    scope = canonical_scope(scope)
    if scope == DEFAULT_SCOPE:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT item_kind, bucket, title, status_rating, created, reason "
                "FROM nebula.v_coordination_blackboard WHERE routed_role = %s "
                "ORDER BY item_kind, bucket, created DESC NULLS LAST",
                (role,))
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    with conn.cursor() as cur:
        cur.execute(
            "SELECT item_kind, bucket, title, status_rating, created, reason "
            "FROM nebula.v_coordination_blackboard "
            "WHERE routed_role = %s AND item_kind IN ('todo', 'inbox') "
            "ORDER BY item_kind, bucket, created DESC NULLS LAST",
            (role,))
        cols = [d[0] for d in cur.description]
        base_rows = [dict(zip(cols, r)) for r in cur.fetchall()]

        cur.execute(
            "SELECT item_kind, last_reviewed_at, updated_at "
            "FROM nebula.coordination_checkpoints "
            "WHERE role = %s AND scope = %s "
            "ORDER BY item_kind",
            (role, scope))
        cp_rows = cur.fetchall()

    inbox_cp = None
    for kind, last_reviewed_at, _updated_at in cp_rows:
        if kind == "inbox":
            inbox_cp = _to_utc_comparable(last_reviewed_at)
            break

    out: list[dict] = []
    for r in base_rows:
        if r["item_kind"] == "inbox":
            created_dt = _to_utc_comparable(r.get("created"))
            is_new = inbox_cp is None or created_dt is None or created_dt >= inbox_cp
            row_copy = dict(r)
            row_copy["bucket"] = "action-needed" if is_new else "seen"
            row_copy["reason"] = (
                f"newer than {scope} inbox checkpoint"
                if is_new else f"predates {scope} inbox checkpoint"
            )
            out.append(row_copy)
        else:
            out.append(r)

    for kind, last_reviewed_at, _updated_at in cp_rows:
        out.append({
            "item_kind": "checkpoint",
            "bucket": "checkpoint",
            "title": f"{role} ({scope}) / {kind} checkpoint",
            "status_rating": None,
            "created": last_reviewed_at,
            "reason": _format_checkpoint_reason(last_reviewed_at),
        })
    return out


def canonical_role(role: str) -> str:
    """Canonical form for coordination surfaces: lowercase, trimmed.

    nebula.roles stores lowercase names (dba, lead-engineer,
    design-synthesist) and nebula.coordination_checkpoints.role carries a
    FK resolved against them — but callers pass harness-case roles (DBA).
    Before this guard, the mixed-case upsert silently degraded session
    bookkeeping (FK violation swallowed as 'degraded'). Canonicalizing
    here covers every entry point: advance_checkpoints (upsert),
    fetch_role_rows (view read), and the digest cache key.
    """
    return (role or "").strip().lower()


def advance_checkpoints(conn, role: str, model: str | None = None,
                        kinds: tuple[str, ...] = ("inbox", "todo"),
                        scope: str = DEFAULT_SCOPE) -> int:
    """The deliberate agent act: mark every kind reviewed up to now().
    Returns the number of checkpoint rows advanced. Upsert so roles created
    after V192's born-seed still get a row. Role is canonicalized
    (lowercase) before the FK-resolved upsert — mixed-case input used to
    fail the role FK and silently degrade the advance.

    V247 adds `scope` (composite PK `(role, scope, item_kind)`). If V247 is not
    yet applied on the target DB and `scope == 'default'`, gracefully falls back
    to the legacy `(role, item_kind)` upsert; non-default scopes fail loudly so
    they never clobber the default scope's checkpoint."""
    role = canonical_role(role)
    scope = canonical_scope(scope)
    n = 0
    try:
        with conn.cursor() as cur:
            for kind in kinds:
                cur.execute(
                    "INSERT INTO nebula.coordination_checkpoints "
                    " (role, scope, item_kind, last_reviewed_at, reviewed_by_model, note) "
                    "VALUES (%s, %s, %s, now(), %s, 'advanced by boot-shim slice 2') "
                    "ON CONFLICT (role, scope, item_kind) DO UPDATE "
                    " SET last_reviewed_at = now(), reviewed_by_model = EXCLUDED.reviewed_by_model,"
                    "     note = EXCLUDED.note, updated_at = now()",
                    (role, scope, kind, model))
                n += cur.rowcount
        conn.commit()
        return n
    except Exception as exc:
        if not _is_missing_scope_column_error(exc) or scope != DEFAULT_SCOPE:
            raise
        conn.rollback()
        n = 0
        with conn.cursor() as cur:
            for kind in kinds:
                cur.execute(
                    "INSERT INTO nebula.coordination_checkpoints "
                    " (role, item_kind, last_reviewed_at, reviewed_by_model, note) "
                    "VALUES (%s, %s, now(), %s, 'advanced by boot-shim slice 2') "
                    "ON CONFLICT (role, item_kind) DO UPDATE "
                    " SET last_reviewed_at = now(), reviewed_by_model = EXCLUDED.reviewed_by_model,"
                    "     note = EXCLUDED.note, updated_at = now()",
                    (role, kind, model))
                n += cur.rowcount
        conn.commit()
        return n


def advance_role_checkpoints(role: str, dsn: str | None = None, model: str | None = None,
                             conn_factory=None,
                             kinds: tuple[str, ...] = ("inbox", "todo"),
                             scope: str = DEFAULT_SCOPE) -> dict:
    """Standalone end-of-turn advance (session-protocol v2, R17.1).

    Checkpoints only — no digest, no other boot work. Returns
      {status: ok, advanced: n} | {status: degraded, reason}
    and never raises on environmental conditions. conn_factory is
    injectable for hermetic tests (defaults to real psycopg2, 5s timeout);
    psycopg2 absent without an injected factory degrades honestly rather
    than crashing (CI-hermeticity pitfall #15). When `dsn` is omitted or
    empty, resolves from NEXUS_BLACKBOARD_DSN / NEXUS_DB_DSN / PGHOST.
    """
    resolved_dsn = (dsn or "").strip() or resolve_pg_dsn()
    norm_scope = canonical_scope(scope)
    try:
        import psycopg2  # noqa: F401 — needed by the default factory only
    except ImportError:
        if conn_factory is None:
            return {"status": "degraded", "reason": "psycopg2 unavailable"}
    if conn_factory is None:
        def conn_factory(dsn_, _psycopg2=psycopg2):
            return _psycopg2.connect(dsn_, connect_timeout=5)
    try:
        conn = conn_factory(resolved_dsn)
        try:
            n = advance_checkpoints(conn, role, model, kinds=kinds, scope=norm_scope)
        finally:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        res: dict = {"status": "ok", "advanced": n}
        if norm_scope != DEFAULT_SCOPE:
            res["scope"] = norm_scope
        return res
    except Exception as e:  # noqa: BLE001 — degraded, never turn-fatal
        return {"status": "degraded", "reason": f"{e.__class__.__name__}: {e}"}


# ── render ───────────────────────────────────────────────────────────────────

def render_digest(rows: list[dict], role: str, scope: str = DEFAULT_SCOPE) -> dict:
    """Pure function: rows -> digest. Bucket-order stability pinned by tests."""
    norm_scope = canonical_scope(scope)
    d: dict = {"digest_version": DIGEST_VERSION, "role": role,
               "todo": {b: [] for b in TODO_BUCKETS},
               "inbox": {"action-needed": [], "seen_count": 0},
               "checkpoints": {}}
    if norm_scope != DEFAULT_SCOPE:
        d["scope"] = norm_scope
    for r in rows:
        kind, bucket = r["item_kind"], r["bucket"]
        if kind == "checkpoint":
            d["checkpoints"][r["title"]] = r["reason"]
        elif kind == "todo" and bucket in d["todo"]:
            d["todo"][bucket].append(
                {"title": r["title"], "rating": r["status_rating"],
                 "age_created": str(r["created"]), "reason": r["reason"]})
        elif kind == "inbox":
            if bucket == "action-needed":
                d["inbox"]["action-needed"].append(
                    {"title": r["title"], "reason": r["reason"]})
            else:
                d["inbox"]["seen_count"] += 1
    d["counts"] = {
        "todo_action_needed": len(d["todo"]["action-needed"]),
        "todo_awaiting_pickup": len(d["todo"]["awaiting-pickup"]),
        "todo_stale": len(d["todo"]["stale"]),
        "todo_in_flight": len(d["todo"]["in-flight"]),
        "todo_unrouted": len(d["todo"]["unrouted"]),
        "inbox_action_needed": len(d["inbox"]["action-needed"]),
        "inbox_seen": d["inbox"]["seen_count"],
        "checkpoints_never_reviewed": sum(
            1 for v in d["checkpoints"].values() if "never" in str(v)),
    }
    return d


def format_digest(d: dict) -> str:
    """Human-facing one-screen summary (the shim prints this, then the JSON)."""
    c = d["counts"]
    scope = d.get("scope")
    label = f"{d['role']}:{scope}" if scope and scope != DEFAULT_SCOPE else d["role"]
    lines = [f"blackboard [{label}]: "
             f"todo action-needed={c['todo_action_needed']} "
             f"awaiting-pickup={c['todo_awaiting_pickup']} "
             f"stale={c['todo_stale']} in-flight={c['todo_in_flight']} "
             f"unrouted={c['todo_unrouted']} | "
             f"inbox new={c['inbox_action_needed']} "
             f"seen={c['inbox_seen']}"]
    for item in d["todo"]["action-needed"][:5]:
        lines.append(f"  ! {item['title'][:90]}")
    for item in d["inbox"]["action-needed"][:5]:
        lines.append(f"  + {item['title'][:90]}")
    if c["todo_stale"]:
        for item in d["todo"]["stale"][:3]:
            lines.append(f"  ~ STALE {item['title'][:85]}")
    if c["checkpoints_never_reviewed"]:
        lines.append(f"  · {c['checkpoints_never_reviewed']} checkpoint(s) never reviewed")
    return "\n".join(lines)


# ── entry point ──────────────────────────────────────────────────────────────

def render_role_digest(role: str, dsn: str | None = None, cache: RedisCache | None = None,
                       cache_ttl: int = DEFAULT_TTL, advance: bool = False,
                       model: str | None = None,
                       conn_factory=None,
                       scope: str = DEFAULT_SCOPE) -> dict:
    """One call for the shim: inert-gate -> cache -> PG -> digest -> advance.

    Returns a result dict:
      {status: ok|inert-skip|degraded, digest?, format?, reason?, cache: hit|miss|off}
    Never raises on environmental conditions. conn_factory is injectable for
    hermetic tests (defaults to a real psycopg2 connect with 5s timeout).
    When `dsn` is omitted or empty, resolves from NEXUS_BLACKBOARD_DSN /
    NEXUS_DB_DSN / PGHOST.
    """
    resolved_dsn = (dsn or "").strip() or resolve_pg_dsn()
    norm_scope = canonical_scope(scope)
    try:
        import psycopg2  # noqa: F401 — needed by the default factory only
    except ImportError:
        if conn_factory is None:
            return {"status": "degraded", "reason": "psycopg2 unavailable",
                    "cache": "off"}

    if conn_factory is None:
        def conn_factory(dsn_, _psycopg2=psycopg2):
            return _psycopg2.connect(dsn_, connect_timeout=5)

    role = canonical_role(role)
    try:
        conn = conn_factory(resolved_dsn)
    except Exception as e:  # noqa: BLE001
        return {"status": "degraded",
                "reason": f"pg connect failed: {e.__class__.__name__}",
                "cache": "off"}

    try:
        if not view_present(conn):
            return {"status": "inert-skip",
                    "reason": f"{VIEW} absent — V192 staged inert, apply on operator go",
                    "cache": "off"}

        key = cache_key_for(role, norm_scope)
        cached = cache.get(key) if cache else None
        if cached:
            digest = json.loads(cached)
            src = "hit"
        else:
            rows = fetch_role_rows(conn, role, scope=norm_scope)
            digest = render_digest(rows, role, scope=norm_scope)
            src = "miss"
            if cache is not None:
                cache.setex(key, cache_ttl, json.dumps(digest, default=str))

        if advance:
            digest["checkpoints_advanced"] = advance_checkpoints(
                conn, role, model, scope=norm_scope)
            if cache is not None and src == "miss":
                cache.setex(key, cache_ttl, json.dumps(digest, default=str))

        return {"status": "ok", "digest": digest,
                "format": format_digest(digest), "cache": src}
    except Exception as e:  # noqa: BLE001 — degraded, never boot-fatal
        return {"status": "degraded", "reason": f"{e.__class__.__name__}: {e}",
                "cache": "off"}
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
