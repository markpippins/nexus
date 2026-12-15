"""interactive_turn_subscriber.py — Listens for assembly.comment.created, executes turns.

Subscribes to ``nexus.duality.v1.conversation.>`` via NATS and manages
interactive conversation turns for Duality / Plurality sessions.

For each ``assembly.comment.created`` event it:

1. Checks duality.session_watches: is this thread managed?
2. Finds the target role (the role that should REPLY, not the one who posted)
3. Applies conversation_coordinator doctrine to decide: continue, delegate, close
4. If continue: invokes the agent (opencode via harness-srv or Freebuff path)
5. Posts the agent's response as an Assembly comment
6. Consumes one unit from the role lease
7. Emits governance receipt

Architecture — execution_backend dispatch::

    assembly.comment.created event
        └─→ watch.execution_backend?
                ├─→ 'operator'  → operator service POST /chat (FreeBuff persistent session,
                │                  incremental context — session already owns conversation)
                ├─→ 'harness'   → harness-srv POST /run-direct (OpenCode ephemeral execution,
                │                  full context reconstruction from Assembly + identities)
                └─→ 'freebuff'  → emit conversation.turn.requested on NATS
                                   (direct interactive, session already has context)

Usage::

    DATABASE_URL=postgres://pguser:pgpass@localhost:5432/nexus \\
        NATS_URL=nats://localhost:4222 \\
        HARNESS_SRV_URL=http://localhost:3420 \\
        python3 interactive_turn_subscriber.py
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from typing import Any, Awaitable, Callable

# ── Path setup ──────────────────────────────────────────────────────
try:
    _PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
except NameError:
    _PARENT = os.path.dirname(os.path.dirname(os.path.abspath('.')))
if _PARENT not in sys.path:
    sys.path.insert(0, _PARENT)

from cascade.conversation_coordinator import (
    resolve_conversation_outcome,
    is_terminal,
    close_code_for_outcome,
    OUTCOME_CONTINUE,
    OUTCOME_DELEGATE,
)
from cascade.sol_gate import evaluate_lease_dispatch  # SOL-framed lease gate (v36)
from cascade.watch_gate import evaluate_watch_admission  # SOL-framed watch admission gate (Kiro #2)

# ── Configuration ───────────────────────────────────────────────────
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgres://pguser:pgpass@localhost:5432/nexus",
)
NATS_URL = os.getenv("NATS_URL", "nats://localhost:4222")

HARNESS_SRV_URL = os.getenv("HARNESS_SRV_URL", "http://localhost:3420")
ASSEMBLY_URL = os.getenv("ASSEMBLY_URL", "http://localhost:3107")
NEBULA_URL = os.getenv("NEBULA_URL", "http://localhost:3101")
FORUM_SLUG = os.getenv("DUALITY_FORUM_SLUG", "duality-sessions")

# ── W1 cascade.events consumer config (V227 architect ruling) ────────
EVENT_TYPE_PREFIX = "duality.session."
POLL_INTERVAL = float(os.getenv("CASCADE_POLL_INTERVAL_SECONDS", "1.0"))
BATCH_SIZE = int(os.getenv("CASCADE_POLL_BATCH_SIZE", "200"))
SEEN_CAP = 10_000
OFFSET_FILE = os.getenv(
    "CASCADE_OFFSET_FILE",
    os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "interactive_turn_subscriber.offset.json",
    ),
)
PG_APPLICATION_NAME = os.getenv(
    "CASCADE_PG_APPLICATION_NAME", "cascade-interactive-turn",
)
_POLL_RECONNECT_BASE_S = 1.0
_POLL_RECONNECT_MAX_S = 30.0
_POLL_ROW_MAX_ATTEMPTS = 3
_POLL_ROW_RETRY_DELAY_S = 0.5
_HEALTH_LOG_INTERVAL_S = 60.0
DEAD_LETTER_CAP = 500
DEAD_LETTER_FILE = os.getenv(
    "CASCADE_DEAD_LETTER_FILE",
    OFFSET_FILE + ".deadletter.json",
)
_POLL_SINGLETON_LOCK_SQL = (
    "SELECT pg_try_advisory_lock(hashtext('cascade-interactive-turn-poller'))"
)


def read_offset() -> tuple[int, list[str]]:
    """Return (last_sequence, processed_event_ids oldest-to-newest) from the offset file."""
    try:
        with open(OFFSET_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            ids = data.get("processed_ids", [])
            if not isinstance(ids, list):
                ids = list(ids)
            # normalize/cap defensively while preserving order
            seen: set[str] = set()
            ordered: list[str] = []
            for raw in ids:
                event_id = str(raw)
                if event_id in seen:
                    continue
                seen.add(event_id)
                ordered.append(event_id)
            return int(data.get("last_sequence", 0)), ordered[-SEEN_CAP:]
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        return 0, []


def write_offset(last_sequence: int, processed_ids: list[str]) -> None:
    """Persist the cascade.events cursor and processed event ids (oldest-to-newest)."""
    # Preserve oldest-to-newest order, drop duplicates, cap to newest SEEN_CAP.
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in processed_ids:
        event_id = str(raw)
        if event_id in seen:
            continue
        seen.add(event_id)
        ordered.append(event_id)
    capped = ordered[-SEEN_CAP:]
    tmp = f"{OFFSET_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "last_sequence": int(last_sequence),
                "processed_ids": capped,
            },
            fh,
        )
    os.replace(tmp, OFFSET_FILE)


def read_dead_letters() -> list[dict[str, Any]]:
    """Return dead-letter entries (oldest-to-newest), or [] when absent/invalid."""
    try:
        with open(DEAD_LETTER_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        return []


def _record_dead_letter(
    event_id: str, sequence_number: int, error: BaseException | str,
) -> None:
    """Persist a wakeup that failed all attempts, capped to the newest entries.

    The dead-letter file is the durable record that a wakeup was lost, so a
    skip is visible data rather than a log line that scrolls away. It is
    best-effort: a write failure must not stop the poll loop.
    """
    entries = read_dead_letters()
    entries.append({
        "event_id": str(event_id),
        "sequence_number": int(sequence_number),
        "error": str(error)[:500],
        "failed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    entries = entries[-DEAD_LETTER_CAP:]
    tmp = f"{DEAD_LETTER_FILE}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(entries, fh)
        os.replace(tmp, DEAD_LETTER_FILE)
    except Exception as e:  # noqa: BLE001 — recording must not break polling
        _log("Failed to write dead-letter record for %s: %s", event_id, e)


def _acquire_poller_singleton_lock(pg_conn: Any) -> bool:
    """Try to take the single-instance advisory lock for the poll loop.

    The offset file is single-process state, so a second subscriber must not
    start polling the same stream. The Postgres session advisory lock is
    released automatically when the connection closes.
    """
    with pg_conn.cursor() as cur:
        cur.execute(_POLL_SINGLETON_LOCK_SQL)
        row = cur.fetchone()
    return bool(row and row[0])


def _connect_pg_poll() -> Any:
    """Open an autocommit connection for polling cascade.events."""
    try:
        import psycopg2
        import psycopg2.extensions
    except ImportError as e:
        _log("FATAL: %s — install with: pip install psycopg2-binary", e)
        raise
    conn = psycopg2.connect(
        DATABASE_URL,
        application_name=PG_APPLICATION_NAME,
        connect_timeout=10,
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
    )
    conn.set_isolation_level(
        psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT
    )
    return conn


def _pg_connection_dead(exc: BaseException) -> bool:
    """True when exc means the cascade.events poll connection cannot be reused."""
    if isinstance(exc, (OSError, ValueError)):
        return True
    if type(exc).__module__.split(".")[0] == "psycopg2":
        if type(exc).__name__ in ("InterfaceError", "OperationalError"):
            return getattr(exc, "pgcode", None) is None
    return False


class _CascadeEventPoller:
    """Polls cascade.events for duality.session.* wakeups and dispatches them.

    The cursor is the persisted cascade.events sequence number. When the
    connection dies mid-stream it is replaced and polling resumes from that
    cursor, so wakeups inserted during the outage are still dispatched.
    """

    def __init__(
        self,
        pg_conn: Any,
        nc: Any,
        dispatch: Callable[[Any, Any, str, int], Awaitable[None]],
        *,
        last_sequence: int = 0,
        processed_ids: list[str] | set[str] | None = None,
        connect: Callable[[], Any] | None = None,
    ) -> None:
        self.conn = pg_conn
        self.nc = nc
        self.dispatch = dispatch
        self.last_sequence = int(last_sequence)
        self._processed_order: deque[str] = deque()
        self._processed_members: set[str] = set()
        self.connect = connect or _connect_pg_poll
        self.processed_count = 0
        self.reconnect_count = 0
        self.poll_errors = 0
        self.dispatch_failures = 0
        self._last_health_log = time.monotonic()
        if processed_ids:
            # Preserve order when given an ordered list/tuple; cap to newest SEEN_CAP.
            initial = list(processed_ids)
            for raw in initial[-SEEN_CAP:]:
                event_id = str(raw)
                if event_id in self._processed_members:
                    continue
                self._processed_order.append(event_id)
                self._processed_members.add(event_id)

    @property
    def processed_set(self) -> set[str]:
        """Membership view (compat with existing callers/tests)."""
        return self._processed_members

    @processed_set.setter
    def processed_set(self, value: set[str] | list[str]) -> None:
        self._processed_order.clear()
        self._processed_members.clear()
        initial = list(value) if value else []
        for raw in initial[-SEEN_CAP:]:
            event_id = str(raw)
            if event_id in self._processed_members:
                continue
            self._processed_order.append(event_id)
            self._processed_members.add(event_id)

    def _remember_processed(self, event_id: str) -> bool:
        """Record event_id as processed (oldest-to-newest), capping to SEEN_CAP.

        Returns True when newly added, False when already present.
        """
        if event_id in self._processed_members:
            return False
        self._processed_order.append(event_id)
        self._processed_members.add(event_id)
        while len(self._processed_order) > SEEN_CAP:
            oldest = self._processed_order.popleft()
            self._processed_members.discard(oldest)
        return True

    def _processed_ids(self) -> list[str]:
        """Processed event ids in oldest-to-newest order."""
        return list(self._processed_order)

    def health(self) -> dict[str, int]:
        """Return the poller's observable counters for health checks."""
        return {
            "processed_count": self.processed_count,
            "reconnect_count": self.reconnect_count,
            "poll_errors": self.poll_errors,
            "dispatch_failures": self.dispatch_failures,
            "last_sequence": self.last_sequence,
        }

    def _maybe_log_health(self) -> None:
        now = time.monotonic()
        if now - self._last_health_log < _HEALTH_LOG_INTERVAL_S:
            return
        self._last_health_log = now
        h = self.health()
        _log(
            "health: processed=%d reconnects=%d poll_errors=%d dispatch_failures=%d last_sequence=%d",
            h["processed_count"], h["reconnect_count"], h["poll_errors"],
            h["dispatch_failures"], h["last_sequence"],
        )

    def close(self) -> None:
        conn, self.conn = self.conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001 — closing a dead socket must not raise
                pass

    def _fetch(self) -> list[dict[str, Any]]:
        import psycopg2.extras
        if self.conn is None:
            raise ConnectionError("poller connection is closed")
        with self.conn.cursor(
            cursor_factory=psycopg2.extras.RealDictCursor
        ) as cur:
            cur.execute(
                """
                SELECT event_id, payload, sequence_number
                  FROM cascade.events
                 WHERE sequence_number > %s
                   AND event_type LIKE %s
                 ORDER BY sequence_number
                 LIMIT %s
                """,
                (self.last_sequence, EVENT_TYPE_PREFIX + "%", BATCH_SIZE),
            )
            return list(cur.fetchall())

    def _reconnect(self) -> None:
        self.close()
        try:
            self.conn = self.connect()
        except Exception:
            self.conn = None
            raise
        self.reconnect_count += 1

    async def _process_row(self, row: dict[str, Any]) -> None:
        """Dispatch one cascade.events row with bounded retry and dead-lettering."""
        event_id = str(row["event_id"])
        last_error: BaseException | None = None
        if event_id not in self._processed_members:
            for attempt in range(1, _POLL_ROW_MAX_ATTEMPTS + 1):
                try:
                    payload = row["payload"]
                    if isinstance(payload, str):
                        payload = json.loads(payload)
                    payload = payload or {}
                    thread_id = payload.get("thread_id")
                    seq = payload.get("seq")
                    if thread_id and seq is not None:
                        _log(
                            "cascade.events: session-event (thread=%s seq=%s)",
                            str(thread_id)[:8], seq,
                        )
                        await self.dispatch(
                            self.nc, self.conn, str(thread_id), int(seq),
                        )
                        self.processed_count += 1
                    last_error = None
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    last_error = e
                    if attempt < _POLL_ROW_MAX_ATTEMPTS:
                        _log(
                            "Error processing cascade.events row %s (attempt %d/%d): %s — retrying",
                            event_id, attempt, _POLL_ROW_MAX_ATTEMPTS, e,
                        )
                        await asyncio.sleep(_POLL_ROW_RETRY_DELAY_S)
            if last_error is not None:
                self.dispatch_failures += 1
                _log(
                    "cascade.events row %s failed after %d attempts: %s",
                    event_id, _POLL_ROW_MAX_ATTEMPTS, last_error,
                )
                import traceback
                _log("".join(traceback.format_exception(last_error)))
                _record_dead_letter(
                    event_id, int(row["sequence_number"]), last_error,
                )
        self._remember_processed(event_id)
        self.last_sequence = int(row["sequence_number"])
        # Persist cursor after EACH row so a crash mid-batch does not
        # replay already-handled rows on restart.
        write_offset(self.last_sequence, self._processed_ids())

    async def run(self) -> None:  # noqa: C901
        backoff = _POLL_RECONNECT_BASE_S
        while not _shutdown.is_set():
            if self.conn is None:
                try:
                    await asyncio.to_thread(self._reconnect)
                    _log("cascade.events reconnected (reconnect #%d)",
                         self.reconnect_count)
                    backoff = _POLL_RECONNECT_BASE_S
                except Exception as re:  # noqa: BLE001
                    self.poll_errors += 1
                    _log("cascade.events reconnect failed: %s", re)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, _POLL_RECONNECT_MAX_S)
                    continue
            try:
                rows = await asyncio.to_thread(self._fetch)
                backoff = _POLL_RECONNECT_BASE_S
                if not rows:
                    self._maybe_log_health()
                    await asyncio.sleep(POLL_INTERVAL)
                    continue
                for row in rows:
                    await self._process_row(row)
                    self._maybe_log_health()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.poll_errors += 1
                if _pg_connection_dead(e):
                    _log("cascade.events connection lost (%s) — reconnecting", e)
                    self.close()
                else:
                    _log("cascade.events poll error: %s", e)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _POLL_RECONNECT_MAX_S)


# Author-of-record fallback for Assembly projections when the acting role
# has no Assembly user (inspector C1, post 5d45f921). Legacy behavior
# hardcoded the engineer UUID for every role; the resolver below now maps
# role -> postedById and falls back ONLY here, loudly logged.
ASSEMBLY_FALLBACK_POSTED_BY_ID = os.getenv(
    "ASSEMBLY_FALLBACK_POSTED_BY_ID",
    "af069ff6-760c-44cb-a0d4-11517164169b",  # engineer — legacy C1 default
)

# ── Logging ─────────────────────────────────────────────────────────

def _log(msg: str, *args: Any) -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    print(f"[{ts}] [interactive-turn] {msg % args}", flush=True)


# ── Signal handling ─────────────────────────────────────────────────

_shutdown = asyncio.Event()
_seen: set[str] = set()
_SEEN_CAP = 10_000


def _remember(event_id: str) -> None:
    if event_id not in _seen and len(_seen) >= _SEEN_CAP:
        _seen.pop()
    _seen.add(event_id)


def _signal_handler() -> None:
    _log("Shutdown signal received — draining...")
    _shutdown.set()


# ═══════════════════════════════════════════════════════════════════════
#  Database helpers
# ═══════════════════════════════════════════════════════════════════════

def _query_watches(pg_conn: Any, thread_id: str) -> list[dict[str, Any]]:
    """Return all active watch rows for a thread."""
    with pg_conn.cursor() as cur:
        cur.execute(
            """SELECT id, thread_id, forum_slug, role, lease_id,
                      max_turns, turn_count, idle_timeout_ms,
                      last_activity, status, execution_backend
               FROM duality.session_watches
               WHERE thread_id = %s::uuid AND status = 'active'
               ORDER BY role""",
            (thread_id,),
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def _lease_valid(lease: dict[str, Any] | None) -> bool:
    """True when the lease is usable.

    Mirrors the coordinator's R1 lease governance (inverted). The role_leases
    queries already filter status='ACTIVE', so the checks here are the None
    case, budget exhaustion, and window expiry.
    """
    if lease is None:
        return False
    if lease.get("status") in ("EXPIRED", "RELEASED"):
        return False
    budget = lease.get("budget_units") or 0
    consumed = lease.get("consumed_units") or 0
    if budget > 0 and consumed >= budget:
        return False
    expires_at = lease.get("expires_at") or lease.get("window_end")
    if expires_at:
        if isinstance(expires_at, str):
            expires_at = datetime.datetime.fromisoformat(
                expires_at.replace("Z", "+00:00")
            )
        if expires_at.timestamp() * 1000 < time.time() * 1000:
            return False
    return True


def _lease_failure_reason(lease: dict[str, Any] | None) -> str:
    """Exact R1 reason strings — identical to conversation_coordinator."""
    if lease is None:
        return "No active role lease"
    status = lease.get("status", "")
    if status in ("EXPIRED", "RELEASED"):
        return f"Role lease status={status}"
    budget = lease.get("budget_units") or 0
    consumed = lease.get("consumed_units") or 0
    remaining = max(0, budget - consumed)
    if budget > 0 and remaining <= 0:
        return f"Role lease exhausted ({consumed}/{budget} units consumed)"
    expires_at = lease.get("expires_at")
    if expires_at:
        if isinstance(expires_at, str):
            expires_at = datetime.datetime.fromisoformat(
                expires_at.replace("Z", "+00:00")
            )
        if expires_at.timestamp() * 1000 < time.time() * 1000:
            return f"Role lease expired at {expires_at.isoformat()}"
    return "No active role lease"


def _query_lease(
    pg_conn: Any,
    lease_id: str,
    role: str | None = None,
    backend: str | None = None,
) -> dict[str, Any] | None:
    """Return the exact active lease bound to a watch, or None.

    Role and channel are checked here as a second admission boundary for
    direct database-created watches. A lease ID alone is not authority if it
    belongs to another role or execution channel.
    """
    if not lease_id:
        return None
    predicates = ["id = %s::uuid", "status = 'ACTIVE'"]
    params: list[Any] = [lease_id]
    if role:
        predicates.append(f"role = %s")
        params.append(role)
    if backend == "freebuff":
        predicates.append("channel = 'interactive'")
    with pg_conn.cursor() as cur:
        cur.execute(
            f"""SELECT id, role, channel, model,
                      budget_units, consumed_units,
                      status, window_end, expires_at, release_reason
               FROM tackle.role_leases
               WHERE {' AND '.join(predicates)}""",
            params,
        )
        cols = [d[0] for d in cur.description]
        row = cur.fetchone()
        return dict(zip(cols, row)) if row else None


def _query_active_lease_for_role(pg_conn: Any, role: str) -> dict[str, Any] | None:
    """Deprecated compatibility helper; role-level fallback is forbidden.

    Lease authority must come from ``session_watches.lease_id``. This helper
    remains available to old callers during the migration window, but returns
    no lease so an unbound watch fails closed instead of drifting to another
    active lease.
    """
    return None


def _bump_turn_count(pg_conn: Any, watch_id: str) -> None:
    """Increment turn_count and update last_activity."""
    with pg_conn.cursor() as cur:
        cur.execute(
            """UPDATE duality.session_watches
               SET turn_count = turn_count + 1,
                   last_activity = now(),
                   updated_at = now()
               WHERE id = %s::uuid""",
            (watch_id,),
        )
    pg_conn.commit()


def _touch_watch_activity(pg_conn: Any, watch_id: str) -> None:
    """Update last_activity only — used when a turn is NOT consumed.

    The leased-mode gate failure is not a turn: touching last_activity keeps
    the watch fresh for idle sweeps while leaving turn_count (and thus the
    max_turns budget) untouched.
    """
    with pg_conn.cursor() as cur:
        cur.execute(
            """UPDATE duality.session_watches
               SET last_activity = now(),
                   updated_at = now()
               WHERE id = %s::uuid""",
            (watch_id,),
        )
    pg_conn.commit()


def _close_watch(
    pg_conn: Any,
    watch_id: str,
    reason: str,
    close_code: str = "natural",
) -> None:
    """Mark a watch as closed with a structured close code (#8).

    The terminal outcome is mapped to a controlled close code (V130
    CHECK: lease_revoked / lease_exhausted / lease_expired / turns / agent /
    idle / natural) persisted on the row and carried in the watch.status
    envelope, so closure is queryable without parsing free text. A
    lease-expired closure flips the row status to ``expired`` (in the V096
    status CHECK); everything else closes as ``closed``. The free-text
    ``reason`` remains for human detail only.
    """
    status = "expired" if close_code == "lease_expired" else "closed"
    with pg_conn.cursor() as cur:
        cur.execute(
            """UPDATE duality.session_watches
               SET status = %s,
                   closed_reason = %s,
                   updated_at = now()
               WHERE id = %s::uuid
               RETURNING thread_id""",
            (status, close_code, watch_id),
        )
        row = cur.fetchone()
    pg_conn.commit()
    _log("Watch %s closed (%s): %s", watch_id[:8], close_code, reason)
    # Emit a durable watch.status envelope so SSE subscribers see the
    # session close (P1 item 4). Idempotent via event_key.
    if row:
        _record_session_event(
            pg_conn,
            thread_id=str(row[0]),
            watch_id=watch_id,
            event_type="watch.status",
            event_key=f"watch.closed:{watch_id}",
            payload={"status": status, "closeCode": close_code,
                     "reason": reason[:500]},
        )


# ═══════════════════════════════════════════════════════════════════════
#  Session event log (P1 items 4-5)
# ═══════════════════════════════════════════════════════════════════════
# Durable, append-only per-thread stream in duality.session_events backing
# the replayable SSE endpoint GET /api/duality/sessions/:id/events?after=<seq>.
# Each row is a typed envelope with a monotonic sequence and a UNIQUE
# event_key — the durable dedup key. Writers INSERT ... ON CONFLICT DO
# NOTHING, so duplicate delivery (NATS + PG LISTEN ingresses, subscriber
# restart) cannot double-emit; the log is replayable history.

def _record_session_event(
    pg_conn: Any,
    thread_id: str,
    event_type: str,
    event_key: str,
    payload: dict[str, Any] | None = None,
    turn_id: str | None = None,
    watch_id: str | None = None,
) -> bool:
    """Append a typed envelope to duality.session_events (idempotent).

    event_key is the durable dedup key: a re-delivered event is a no-op via
    ON CONFLICT (event_key) DO NOTHING. Returns True when this call
    performed the insert, False when the event was already recorded (durable
    dedup hit). Never raises — event recording is best-effort so a log
    write failure cannot break turn execution (returns True on error so
    callers do not treat a failed log write as a duplicate).
    """
    try:
        with pg_conn.cursor() as cur:
            cur.execute(
                """INSERT INTO duality.session_events
                     (thread_id, turn_id, watch_id, event_type, event_key, payload)
                   VALUES (%s::uuid, %s::uuid, %s::uuid, %s, %s, %s)
                   ON CONFLICT (event_key) DO NOTHING
                   RETURNING seq""",
                (thread_id, turn_id, watch_id, event_type, event_key,
                 json.dumps(payload or {})),
            )
            inserted = cur.fetchone() is not None
        pg_conn.commit()
        return inserted
    except Exception as e:
        _log("Failed to record session event %s: %s", event_key, e)
        return True


# ═══════════════════════════════════════════════════════════════════════
#  Turn/job state envelope (P0-1 item 3)
# ═══════════════════════════════════════════════════════════════════════
# One durable row per turn in duality.session_turns, keyed by turn_id,
# transitioning accepted → running → completed | failed | timed_out |
# cancelled. The UI renders this server-side state instead of inferring
# turn lifecycle from comment count. Rows are never deleted.

_TURN_STATE_COLUMNS = {
    "accepted": "accepted_at",
    "running": "running_at",
    "completed": "completed_at",
    "failed": "failed_at",
    "timed_out": "timed_out_at",
    "cancelled": "cancelled_at",
}


def _create_turn(
    pg_conn: Any,
    thread_id: str,
    watch_id: str,
    role: str,
    backend: str,
    request_comment_id: str | None,
    execution_plan_version: str | None = None,
    lease_id: str | None = None,
) -> str:
    """Create a turn row in 'accepted' state. Returns turn_id."""
    with pg_conn.cursor() as cur:
        cur.execute(
            """INSERT INTO duality.session_turns
                 (thread_id, watch_id, lease_id, role, execution_backend, state,
                  request_comment_id, subscriber_id, execution_plan_version,
                  accepted_at, created_at, updated_at)
               VALUES (%s::uuid, %s::uuid, %s::uuid, %s, %s, 'accepted',
                       %s::uuid, 'cascade-interactive-turn', %s,
                       now(), now(), now())
               RETURNING id""",
            (thread_id, watch_id, lease_id, role, backend,
             request_comment_id, execution_plan_version),
        )
        turn_id = cur.fetchone()[0]
    pg_conn.commit()
    _log("Turn %s created (thread=%s role=%s backend=%s state=accepted)",
         str(turn_id)[:8], str(thread_id)[:8], role, backend)
    # Emit the turn.accepted envelope (P1 item 4) — idempotent via event_key.
    _record_session_event(
        pg_conn,
        thread_id=thread_id,
        turn_id=str(turn_id),
        watch_id=watch_id,
        event_type="turn.accepted",
        event_key=f"turn.accepted:{turn_id}",
        payload={
            "role": role,
            "backend": backend,
            "request_comment_id": request_comment_id,
            "execution_plan_version": execution_plan_version,
            "lease_id": lease_id,
        },
    )
    return str(turn_id)


def _set_turn_state(
    pg_conn: Any,
    turn_id: str,
    state: str,
    failure_detail: str | None = None,
    response_comment_id: str | None = None,
    job_id: str | None = None,
    execution_plan_version: str | None = None,
) -> None:
    """Transition a turn to a new state, stamping its *_at timestamp.

    Only forward transitions are applied (a completed turn is never
    rewritten to running): the state column is guarded so a stale event
    cannot regress an already-terminal turn.
    """
    from_column = _TURN_STATE_COLUMNS.get(state)
    if not from_column:
        _log("Turn %s: unknown state %r — ignoring", turn_id[:8], state)
        return
    sets = ["state = %s", f"{from_column} = now()", "updated_at = now()"]
    params: list[Any] = [state]
    if failure_detail is not None:
        sets.append("failure_detail = %s")
        params.append(failure_detail[:2000])
    if response_comment_id is not None:
        sets.append("response_comment_id = %s")
        params.append(response_comment_id)
    if job_id is not None:
        sets.append("job_id = %s")
        params.append(job_id)
    if execution_plan_version is not None:
        sets.append("execution_plan_version = %s")
        params.append(execution_plan_version)
    with pg_conn.cursor() as cur:
        cur.execute(
            f"""UPDATE duality.session_turns
               SET {', '.join(sets)}
               WHERE id = %s::uuid
                 AND state = ANY(ARRAY['accepted','running']::text[])
               RETURNING thread_id, role, execution_backend, lease_id""",
            params + [turn_id],
        )
        row = cur.fetchone()
    pg_conn.commit()
    _log("Turn %s → %s", turn_id[:8], state)
    # Emit the matching typed envelope (P1 item 4): running → turn.started,
    # completed/failed/timed_out/cancelled → the terminal type. Idempotent
    # via event_key; skipped when the transition was rejected (already
    # terminal / unknown turn) or for 'accepted' (emitted at _create_turn).
    # Envelopes are self-describing: role + backend ride along so the SSE
    # consumer can render the envelope without an extra turn fetch.
    event_type = {
        "running": "turn.started",
        "completed": "turn.completed",
        "failed": "turn.failed",
        "timed_out": "turn.timed_out",
        "cancelled": "turn.cancelled",
    }.get(state)
    if row and event_type:
        payload: dict[str, Any] = {
            "role": row[1],
            "backend": row[2],
            "lease_id": str(row[3]) if row[3] else None,
        }
        if failure_detail is not None:
            payload["failure_detail"] = failure_detail[:2000]
        if response_comment_id is not None:
            payload["response_comment_id"] = response_comment_id
        if job_id is not None:
            payload["job_id"] = job_id
        if execution_plan_version is not None:
            payload["execution_plan_version"] = execution_plan_version
        _record_session_event(
            pg_conn,
            thread_id=str(row[0]),
            turn_id=turn_id,
            event_type=event_type,
            event_key=f"turn.{state}:{turn_id}",
            payload=payload,
        )


def _consume_lease(role: str) -> None:
    """POST /api/role-leases/consume on nebula (best-effort)."""
    try:
        body = json.dumps({"role": role, "channel": "interactive"}).encode()
        req = urllib.request.Request(
            f"{NEBULA_URL}/api/role-leases/consume",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read())
            _log("Lease consumed for %s: consumed=%s", role,
                 data.get("consumed", data.get("consumed_units", "?")))
    except Exception as e:
        _log("Lease consume failed for %s: %s", role, e)


# ═══════════════════════════════════════════════════════════════════════
#  Agent invocation
# ═══════════════════════════════════════════════════════════════════════

OPERATOR_SVC_URL = os.getenv("OPERATOR_SVC_URL", "http://localhost:3018")


def _invoke_agent_operator(
    role: str,
    prompt: str,
    model: str | None,
    timeout_ms: int = 300_000,
) -> dict[str, Any]:
    """Invoke an agent via the operator service POST /chat.

    This is the FreeBuff path — the operator service maintains a
    persistent provider session. We only pass the new interaction
    (not the full thread history), since the session already has
    the conversation context.

    Returns { exit_code, stdout, stderr } matching harness-srv shape.
    """
    body = json.dumps({
        "role": role,
        "message": prompt,
        "session_id": None,  # stateless turn-by-turn
        "log_level": "ERROR",
    }).encode()

    req = urllib.request.Request(
        f"{OPERATOR_SVC_URL}/chat",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_ms // 1000 + 30) as resp:
            data = json.loads(resp.read())
            response_text = data.get("response", "") or ""
            if data.get("error"):
                return {"exit_code": 1, "stdout": "", "stderr": data["error"]}
            return {"exit_code": 0, "stdout": response_text, "stderr": ""}
    except urllib.error.HTTPError as e:
        # Same as the harness path: surface the service's error body rather
        # than the generic 'HTTP Error N'.
        try:
            detail = (
                json.loads(e.read().decode("utf-8", "replace")).get("error")
                or str(e)
            )
        except Exception:
            detail = str(e)
        _log("Operator invocation failed for %s (HTTP %s): %s",
             role, e.code, str(detail))
        return {"exit_code": 1, "stdout": "", "stderr": str(detail)[:500]}
    except Exception as e:
        _log("Operator invocation failed for %s: %s", role, e)
        return {"exit_code": 1, "stdout": "", "stderr": str(e)}


def _extract_opencode_text(stdout: str) -> str:
    """Extract assistant text from an opencode `--format json` event stream.

    opencode emits JSON-lines events (step_start / text / reasoning / ...);
    posting the raw envelope as a conversation response is unreadable. This
    collects every `{"type":"text","part":{"text":...}}` payload and joins
    them.

    The whole stream is scanned rather than gating on the first character:
    opencode may emit a leading non-JSON banner/notice line, and the earlier
    gate (`stdout.lstrip().startswith("{")`) made extraction bail out and
    post the raw event envelopes to the session thread. If the stream is not
    JSON at all it is returned unchanged; if it is a JSON stream but the
    agent produced no text events (e.g. a tool-only turn), a readable marker
    is returned instead of raw envelopes.
    """
    if not stdout:
        return stdout
    texts: list[str] = []
    json_events = 0
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        json_events += 1
        if ev.get("type") == "text":
            part = ev.get("part") or {}
            t = part.get("text")
            if isinstance(t, str) and t.strip():
                texts.append(t)
    if json_events:
        return "\n".join(texts) if texts else "(agent produced no text output this turn)"
    return stdout


def _extract_opencode_trace(stdout: str) -> str:
    """Extract the agent's reasoning trace from an opencode `--format json`
    event stream.

    opencode emits `reasoning` events alongside `text` events (shape mirrors
    text: `{"type":"reasoning","part":{"text":...}}`; some versions put the
    text at the top level). The response extractor drops them — this collects
    them so the "agent thinking" trace can be surfaced in the UI the way
    Freebuff shows it. Returns joined reasoning text, or "" when the stream
    carries none (tool-only turns, non-JSON output, older agents).
    """
    if not stdout:
        return ""
    parts: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") != "reasoning":
            continue
        part = ev.get("part") or {}
        t = part.get("text") if isinstance(part, dict) else None
        if not isinstance(t, str):
            t = ev.get("text")  # older envelope shape: top-level text
        if isinstance(t, str) and t.strip():
            parts.append(t)
    return "\n\n".join(parts)


def _extract_opencode_error(stdout: str) -> str:
    """Extract a provider/API error message from an opencode `--format json`
    event stream.

    opencode reports provider failures (e.g. a 429 rate-limit) as a
    `{"type":"error","error":{"name":..,"data":{"message":..,
    "statusCode":..}}}` envelope on stdout — not stderr — so the raw stream
    is the only place the real cause lives. This pulls the message + status
    out so a failed turn surfaces "Rate limit exceeded …" instead of
    "(agent produced no text output this turn)".
    """
    if not stdout:
        return ""
    msgs: list[str] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") != "error":
            continue
        err = ev.get("error") or {}
        if not isinstance(err, dict):
            continue
        data = err.get("data")
        data = data if isinstance(data, dict) else err
        msg = data.get("message")
        if not isinstance(msg, str):
            msg = err.get("message")
        if not isinstance(msg, str) or not msg.strip():
            continue
        status = data.get("statusCode") or err.get("statusCode") or err.get("status")
        msgs.append(f"opencode error ({status}): {msg}" if status else f"opencode error: {msg}")
    return "\n".join(msgs)


def _compose_failure_detail(
    stderr: str, stdout: str, exit_code: int, job_id: str | None = None,
    harness_state: str | None = None,
) -> str:
    """Build an actionable '[system] Agent … encountered an error:' detail.

    Never returns empty: falls back from stderr to the stdout tail to an
    explicit 'no-output' marker, and appends the harness job id when known.
    Without this, an exit-code failure with empty stderr posts a bare
    'encountered an error:' prefix and the user never sees why.
    """
    if stderr.strip():
        detail = stderr[:500]
        # harness-srv now reports timeouts honestly (exit 124 + marker in
        # stderr). The user wants the partial output the agent produced
        # before the wall — append the stdout tail when the marker is there.
        if "timeout after" in stderr.lower() and stdout.strip():
            detail = f"{detail}\nlast output: {stdout[-400:]}"
    elif stdout.strip():
        # stdout here is whatever the invoke function returned on failure —
        # it is normally already reduced to assistant text, but may be raw
        # opencode event envelopes if extraction bailed. Last-resort anyway.
        detail = f"(no stderr; exit {exit_code}) last output: {stdout[-400:]}"
    else:
        detail = f"exit code {exit_code} with no output"
    # harness-srv classifies state from the run's own stream, so a job can be
    # `failed` under a zero exit status (provider-error envelope, or a final
    # step cut off by a token limit). Say which, or the detail reads like a
    # success that somehow took the failure path.
    if harness_state in ("failed", "timed_out") and exit_code == 0:
        detail = f"harness reported state={harness_state} with exit 0: {detail}"
    if job_id:
        detail = f"{detail} [job {job_id}]"
    return detail


async def _invoke_agent_harness(
    role: str,
    prompt: str,
    model: str | None = None,
    timeout_ms: int = 600_000,
) -> dict[str, Any]:
    """Invoke an agent via harness-srv's async job contract (P1 item 6).

    POST /run-direct { async: true } returns 202 {job_id, state} and the
    job runs in the background; the subscriber polls GET /jobs/:jobId until
    terminal and reads the envelope — which preserves the RAW accumulated
    stdout (partial output on timeout/failure) and exact exit/timeout
    metadata. This replaces the old blocking-only contract: the subscriber
    no longer holds an HTTP connection open for the whole run.

    Returns { exit_code, stdout, stderr, trace, job_id }.
    """
    body = json.dumps({
        "role": role,
        "prompt": prompt,
        **({"model": model} if model else {}),
        "timeout_ms": timeout_ms,
        "channel": "duality",
        "async": True,
    }).encode()

    req = urllib.request.Request(
        f"{HARNESS_SRV_URL}/run-direct",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    def _result(data: dict[str, Any]) -> dict[str, Any]:
        raw = data.get("stdout", "") or ""
        plan = data.get("plan") or {}
        stderr = data.get("stderr", "") or ""
        # harness-srv now surfaces opencode error envelopes into stderr, but
        # keep a fallback here for stale/older harness-srv builds: extract the
        # error message from the raw stream so the real cause (e.g. a 429
        # rate-limit) is never hidden behind "no text output".
        opencode_err = _extract_opencode_error(raw)
        if opencode_err and opencode_err not in stderr:
            stderr = f"{opencode_err}\n{stderr}".strip()
        return {
            "exit_code": data.get("exit_code", 0),
            # The harness's own verdict (completed | failed | timed_out |
            # cancelled). `exit_code` is the child's status, not a judgement:
            # a run can exit 0 and still be failed (see harness-srv
            # src/terminal.ts). None on older harness builds.
            "state": data.get("state"),
            "stop_reason": data.get("stop_reason"),
            # opencode --format json emits a JSON-lines event stream;
            # reduce it to the assistant's text so the conversation
            # response is readable rather than raw event envelopes.
            "stdout": _extract_opencode_text(raw),
            # Keep the reasoning trace ("agent thinking") for the UI —
            # extracted from the RAW stream, not the reduced stdout.
            "trace": _extract_opencode_trace(raw),
            "stderr": stderr,
            "job_id": data.get("job_id"),
            # P1 item 7 — the Tackle-resolved versioned execution plan.
            "plan_version": plan.get("plan_version"),
        }

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            accepted = json.loads(resp.read())
        job_id = accepted.get("job_id")
        if not job_id or resp.status != 202:
            if accepted.get("error"):
                return {
                    "exit_code": 1, "stdout": "", "stderr": accepted["error"],
                    "job_id": job_id,
                }
            return _result(accepted)  # sync-shaped response (older server)
    except urllib.error.HTTPError as e:
        # 4xx/5xx from harness-srv: urllib raises before reading the body,
        # so the real reason (e.g. 'No active config_bundle found for role X')
        # would be lost behind 'HTTP Error 400'. Read the JSON error field
        # and the job id so failures stay traceable in harness-srv logs.
        job_id = None
        try:
            err_data = json.loads(e.read().decode("utf-8", "replace"))
            detail = err_data.get("error") or str(e)
            job_id = err_data.get("job_id")
        except Exception:
            detail = str(e)
        _log("Harness invocation failed for %s (HTTP %s): %s",
             role, e.code, str(detail))
        return {
            "exit_code": 1, "stdout": "", "stderr": str(detail)[:500],
            "job_id": job_id,
        }
    except Exception as e:
        _log("Harness invocation failed for %s: %s", role, e)
        return {"exit_code": 1, "stdout": "", "stderr": str(e)}

    # ── Poll the job envelope until terminal (or the deadline) ──────
    deadline = time.time() + (timeout_ms / 1000) + 60  # 60s grace for start
    last_envelope: dict[str, Any] = {}
    terminal_states = {"completed", "failed", "timed_out", "cancelled"}
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                f"{HARNESS_SRV_URL}/jobs/{job_id}", timeout=30
            ) as resp:
                last_envelope = (json.loads(resp.read()) or {}).get("job", {})
        except Exception as e:
            _log("Job %s poll failed: %s", str(job_id)[:8], e)
            await asyncio.sleep(1.0)
            continue
        state = last_envelope.get("state", "")
        if state in terminal_states:
            if state == "cancelled":
                return {
                    "exit_code": 137,
                    "stdout": _extract_opencode_text(last_envelope.get("stdout", "") or ""),
                    "trace": _extract_opencode_trace(last_envelope.get("stdout", "") or ""),
                    "stderr": last_envelope.get("stderr") or "interrupted by user request",
                    "job_id": job_id,
                }
            return _result(last_envelope)
        await asyncio.sleep(1.0)

    # Deadline exceeded — the job never reached terminal. Report honestly
    # as a timeout (exit 124) and preserve the partial output produced so
    # far (P1 item 6: partial output + exact exit metadata).
    _log("Job %s did not finish within %sms — reporting timeout",
         str(job_id)[:8], timeout_ms)
    partial = last_envelope.get("stdout", "") or ""
    return {
        "exit_code": 124,
        "stdout": _extract_opencode_text(partial),
        "trace": _extract_opencode_trace(partial),
        "stderr": f"harness job {job_id} did not finish within {timeout_ms}ms — partial output below",
        "job_id": job_id,
    }


async def _emit_turn_requested(
    nc: Any,
    thread_id: str,
    role: str,
    comment_role: str,
    lease_id: str | None,
    turn_id: str,
) -> bool:
    """Emit conversation.turn.requested on NATS for freebuff backends.

    The FreeBuff session already owns its context — we just need to
    signal that a new interaction is available. The session picks up
    the pointer and responds within its existing continuity.

    Subject: nexus.duality.v1.conversation.turn.requested
    Payload: { event_type, thread_id, role, comment_role, timestamp }

    Returns True if published successfully, False on failure.
    """
    try:
        payload = json.dumps({
            "event_type": "conversation.turn.requested",
            "thread_id": thread_id,
            "role": role,
            "comment_role": comment_role,
            "lease_id": str(lease_id) if lease_id else None,
            "turn_id": turn_id,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }).encode()
        await nc.publish("nexus.duality.v1.conversation.turn.requested", payload)
        _log("turn.requested published for %s (thread=%s, replied_by=%s)",
             role, thread_id[:8], comment_role)
        return True
    except Exception as e:
        _log("Failed to publish turn.requested for %s: %s", role, e)
        return False


def _resolve_posted_by_id(pg_conn: Any, role: str | None) -> tuple[str, str]:
    """Resolve the Assembly author UUID for a comment's acting role.

    Inspector C1 (discussions post 5d45f921): posting every session
    response under one hardcoded UUID attributed Architect/Critic/Reviewer
    statements of record to engineer — an attribution-integrity violation
    at the persistence layer (I2 origin gating).

    Resolution: case-insensitive alias match on assembly.users (the DBA
    user is 'DBA', role strings arrive lowercase). Returns
    (posted_by_id, provenance) where provenance is 'role' when the role's
    own user resolved, or 'fallback' when it did not — fallback keeps the
    comment postable but the caller logs it loudly so absent-identity is
    visible data, never silent misattribution.
    """
    r = (role or "").strip()
    if r and r != "system":
        try:
            with pg_conn.cursor() as cur:
                cur.execute(
                    "SELECT id::text FROM assembly.users "
                    "WHERE lower(alias) = lower(%s) LIMIT 1",
                    (r,),
                )
                row = cur.fetchone()
            if row and row[0]:
                return str(row[0]), "role"
        except Exception as e:
            _log("postedById lookup failed for role %s: %s", r, e)
    else:
        # 'system' (and unknown) roles have no Assembly user by design:
        # recorded under the fallback with explicit provenance.
        pass
    _log("postedById fallback (no Assembly user for role %r) -> %s",
         r, ASSEMBLY_FALLBACK_POSTED_BY_ID[:8])
    return ASSEMBLY_FALLBACK_POSTED_BY_ID, "fallback"


def _post_assembly_comment(
    pg_conn: Any,
    thread_id: str,
    body_text: str,
    role: str,
    model: str | None = None,
) -> str | None:
    """Project an agent response — event FIRST, then the Assembly comment.

    P2 item 9 (inversion): duality.session_events is the source of truth;
    the Assembly comment is a rendering projection. The typed envelope is
    written first (its NOTIFY pushes to SSE subscribers), then the comment
    is projected via the Assembly add_comment path, and the rendered comment
    id is linked back onto the event payload. Returns the ASSEMBLY comment
    id (so the turn envelope's response_comment_id resolves in the thread
    history), or None when the projection failed — the event survives either
    way.

    Authorship (inspector C1): postedById resolves from the acting role's
    Assembly user so statements of record persist under the identity that
    produced them. 'system' and unmapped roles fall back explicitly (see
    _resolve_posted_by_id) — never silently.
    """
    event_type = "thinking" if role == "thinking" else "comment.created"
    canonical_id = str(uuid.uuid4())

    # 1. Event FIRST — the durable source of truth (append-only).
    _record_session_event(
        pg_conn=pg_conn,
        thread_id=thread_id,
        event_type=event_type,
        event_key=f"comment:{canonical_id}",
        payload={
            "comment_id": canonical_id,
            "role": role,
            "model": model,
            "excerpt": body_text[:200],
        },
    )

    # 2. Project the Assembly comment (render).
    try:
        posted_by_id, _provenance = _resolve_posted_by_id(pg_conn, role)
        payload = {
            "body": body_text,
            "postedById": posted_by_id,
            "role": role,
            "model": model or "freebuff/deepseek-v4-flash",
        }
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{ASSEMBLY_URL}/api/forums/threads/{thread_id}/comments",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read())
            comment_id = result.get("id")
    except Exception as e:
        _log("Failed to project Assembly comment (event preserved): %s", e)
        return None

    # 3. Link the rendered comment id back onto the event payload.
    if comment_id:
        try:
            with pg_conn.cursor() as cur:
                cur.execute(
                    """UPDATE duality.session_events
                       SET payload = payload || %s::jsonb
                       WHERE event_key = %s""",
                    (json.dumps({"assembly_comment_id": comment_id}),
                     f"comment:{canonical_id}"),
                )
            pg_conn.commit()
        except Exception as e:
            _log("Failed to link assembly_comment_id onto event: %s", e)
    return comment_id


# ═══════════════════════════════════════════════════════════════════════
#  Thread context builders
# ═══════════════════════════════════════════════════════════════════════

# One-shot execution frame for the harness backend. Prepended to every
# run-direct prompt: persona files / AGENTS.md bake in an interactive
# session-start ritual (clock-in, inbox check, service verification,
# pipeline-health scans, persona re-fetch) that eats the whole execution
# budget in an ephemeral single-turn run. An ephemeral run has no session
# to boot — say so explicitly so the agent answers instead of ritualizing.
_HARNESS_ONESHOT_PREAMBLE = (
    "You are a ONE-SHOT harnessed invocation of the **{role}** role — an "
    "ephemeral single-turn run with NO persistent session.\n\n"
    "Session-start rituals DO NOT APPLY. Do NOT clock in or out, check your "
    "inbox or forum todos, verify services, run boot or pipeline-health "
    "checks, or re-fetch personas. The harness sets HARNESS_ROLE and "
    "HARNESS_JOB_ID for identification only.\n\n"
    "Answer the user's latest message directly and stop when done.\n"
)

def _build_thread_context(pg_conn: Any, thread_id: str, role: str) -> str:
    """Fetch recent thread comments and format as LLM prompt context.

    Used by the 'harness' backend — full reconstruction for ephemeral
    OpenCode execution that has no persistent conversational context.
    """
    with pg_conn.cursor() as cur:
        cur.execute(
            """SELECT c.role, c.text, c.created,
                      u.alias AS author
               FROM assembly.comments c
               LEFT JOIN assembly.users u ON u.id = c.posted_by_id
               WHERE c.post_id = %s::uuid
                 AND (c.role IS NULL OR c.role <> 'thinking')
               ORDER BY c.created DESC
               LIMIT 30""",
            (thread_id,),
        )
        rows = cur.fetchall()

    if not rows:
        return (
            _HARNESS_ONESHOT_PREAMBLE.format(role=role)
            + f"You are the **{role}**. No prior conversation. Respond to the user's message."
        )

    # Build in chronological order (oldest first)
    rows.reverse()
    lines = [f"You are the **{role}**. Here is the conversation so far:\n"]
    for r in rows:
        comment_role = r[0] or "user"
        author = r[2] or comment_role
        text = (r[1] or "")[:2000]  # truncate very long comments
        lines.append(f"**{author}** ({comment_role}): {text}\n")

    lines.append(f"\nAs the **{role}**, respond to the latest message above.")
    lines.append(
        "When you are done, include CONVERSATION_CLOSED if the topic is fully "
        "resolved, or DELEGATE <role>: <instruction> to hand off to another agent."
    )
    return _HARNESS_ONESHOT_PREAMBLE.format(role=role) + "\n".join(lines)


def _build_incremental_context(
    pg_conn: Any,
    thread_id: str,
    role: str,
    comment_role: str,
) -> str:
    """Build minimal context for the operator (FreeBuff) backend.

    The operator service maintains a persistent provider session — it
    already owns the conversation history. We only pass the latest
    interaction, not the full thread reconstruction.
    """
    with pg_conn.cursor() as cur:
        cur.execute(
            """SELECT c.role, c.text, u.alias AS author
               FROM assembly.comments c
               LEFT JOIN assembly.users u ON u.id = c.posted_by_id
               WHERE c.post_id = %s::uuid
                 AND (c.role IS NULL OR c.role <> 'thinking')
               ORDER BY c.created DESC
               LIMIT 1""",
            (thread_id,),
        )
        row = cur.fetchone()

    if row:
        author = row[2] or row[0] or "user"
        text = (row[1] or "")[:3000]
        return f"**{author}** ({row[0] or 'user'}): {text}\n\nAs the **{role}**, respond to this message."
    else:
        return f"You are the **{role}**. Respond to the user's message."


# ═══════════════════════════════════════════════════════════════════════
#  Event handling
# ═══════════════════════════════════════════════════════════════════════

def _normalize_comment_event(
    data: dict[str, Any],
) -> dict[str, Any] | None:
    """Normalize both kernel-transition and duality-conversation envelopes.

    Kernel transition path:
        pg_notify payload → _build_envelope → CanonicalEnvelope
        → NATS on nexus.kernel.v1.transition.assembly.comment.created
        Shape: { type, payload: { raw: { payload: { thread_id, role, forum_slug } } } }

    Duality conversation path:
        Direct NATS publish on nexus.duality.v1.conversation.assembly.comment.created
        Shape: { event_type, payload: { thread_id, role, forum_slug } }

    Returns normalized dict with { thread_id, comment_role, forum_slug } or None.
    """
    # ── Kernel transition envelope (deeply nested via _build_envelope) ──
    raw = data.get("payload", {}).get("raw", {})
    if raw and raw.get("event_type") == "assembly.comment.created":
        inner = raw.get("payload", {})
        if isinstance(inner, dict) and inner.get("thread_id"):
            return {
                "thread_id": inner["thread_id"],
                "comment_role": inner.get("role", ""),
                "forum_slug": inner.get("forum_slug", ""),
                "comment_id": inner.get("comment_id", ""),
            }

    # ── Duality conversation envelope (flat) ──
    payload = data.get("payload", {}) or {}
    inner = (
        payload.get("payload", payload)
        if isinstance(payload, dict) else payload
    )
    if isinstance(inner, dict) and inner.get("thread_id"):
        return {
            "thread_id": inner["thread_id"],
            "comment_role": inner.get("role", ""),
            "forum_slug": inner.get("forum_slug", ""),
            "comment_id": inner.get("comment_id", ""),
        }

    return None


async def handle_comment_created(
    nc: Any,
    pg_conn: Any,
    event_envelope: dict[str, Any],
    already_recorded: bool = False,
) -> None:
    """Process an assembly.comment.created event.

    1. Dedup via _seen set (protects both PG LISTEN and NATS paths)
    2. Query watch table → find target roles
    3. For each watch: coordinator → continue/delegate/close
    4. If continue: invoke agent → post response → consume lease

    already_recorded=True (P2 item 9) marks the session-event ingress: the
    comment.created row in duality.session_events was written FIRST by the
    /messages endpoint (the event stream is the source of truth), so the
    durable dedup-claim step below is skipped — the row's presence IS the
    claim, and the event must be DISPATCHED rather than treated as a
    duplicate delivery.
    """
    # ── Dedup (protects both PG LISTEN and NATS paths) ──
    dedup_id = event_envelope.get("aggregate_id") or event_envelope.get("event_id", "")
    if dedup_id and dedup_id in _seen:
        return

    normalized = _normalize_comment_event(event_envelope)
    if not normalized:
        _log("Could not normalize comment event — skipping")
        return

    if dedup_id:
        _remember(dedup_id)

    thread_id = normalized["thread_id"]
    comment_role = normalized["comment_role"]
    forum_slug = normalized["forum_slug"]
    request_comment_id = normalized.get("comment_id") or None

    # ── Guard: never process system-level comments (error reports, etc).
    # These are posted by the subscriber itself when an agent fails;
    # re-processing them would create an infinite error loop.
    if comment_role == "system":
        return

    if not thread_id:
        _log("Missing thread_id in event — skipping")
        return

    # Only process duality-sessions forum threads
    if forum_slug and forum_slug != FORUM_SLUG:
        return

    _log("Processing comment on thread %s (forum=%s, role=%s)",
         thread_id[:8], forum_slug or "?", comment_role)

    # 1. Find active watches for this thread
    watches = _query_watches(pg_conn, thread_id)
    if not watches:
        return  # thread not managed

    # ── Durable dedup gate (P1 item 5) ──────────────────────────────
    # The comment.created row in duality.session_events doubles as the
    # durable dedup record for both ingresses (PG LISTEN + NATS) and across
    # subscriber restarts — the process-local _seen set above is only a fast
    # path. Inserting with ON CONFLICT DO NOTHING is the claim: a duplicate
    # delivery finds the row already present and is skipped. The comment's
    # own event_key means the log is exactly the replayable history.
    if request_comment_id and not already_recorded:
        # The comment.created row in duality.session_events doubles as the
        # durable dedup claim: an insert that conflicts (ON CONFLICT DO
        # NOTHING) means this comment was already processed — skip without
        # re-executing the turn. (The session-event ingress skips this: the
        # row already exists because it IS the source, P2 item 9.)
        claimed = _record_session_event(
            pg_conn,
            thread_id=thread_id,
            event_type="comment.created",
            event_key=f"comment:{request_comment_id}",
            payload={
                "comment_id": request_comment_id,
                "role": comment_role,
                "forum_slug": forum_slug,
            },
        )
        if not claimed:
            _log("Comment %s already processed — durable dedup skip",
                 str(request_comment_id)[:8])
            return

    for watch in watches:
        watch_role = watch["role"]
        watch_id = watch["id"]

        # Skip if the comment was posted BY the watch's own role
        # (don't reply to yourself)
        if comment_role and comment_role == watch_role:
            continue

        # ── Watch admission gate (Kiro #2 — SOL-framed watch admission) ──
        # Every watch is evaluated against the SOL proposition "watch may
        # consume event", framed on its own execution_backend. The outcome
        # is recorded into peb.transactions (record-then-act, PEB-forward
        # Phase 1) before dispatch. Turn-count/idle pre-flights are NOT
        # enforced here (enforce_preflights=False): those are the
        # coordinator's R2/R4 guarded-closure paths, which close the watch
        # after a response. A refused watch (ungoverned backend / non-active
        # status that slipped past the SQL filter) is a fail-closed skip —
        # it must not dispatch.
        watch_admitted, watch_reason = evaluate_watch_admission(
            watch, now_ms=int(time.time() * 1000), enforce_preflights=False,
        )
        if not watch_admitted:
            _log("Watch %s: admission refused (%s) — skipping dispatch",
                 watch_id[:8], watch_reason)
            continue

        _log("Watch %s: role=%s turn=%s/%s",
             watch_id[:8], watch_role,
             watch.get("turn_count", 0), watch.get("max_turns", "?"))

        # 2. Check the watch's explicit lease binding. There is no role-level
        # fallback: rebinding to another active lease would make the turn's
        # authority non-deterministic and permit lease drift.
        backend = watch.get("execution_backend", "operator")
        lease = _query_lease(
            pg_conn,
            watch.get("lease_id"),
            role=watch_role,
            backend=backend,
        )

        # ── Invoke the agent (backend dispatch) ──────────────────
        plan_version = lease.get("model") if lease else None
        # P1 item 7: for the harness (ephemeral opencode) backend the
        # Tackle-resolved execution plan is authoritative — the lease model
        # is a Freebuff concept and must NOT be stamped as the plan (a stale
        # or bare lease model would bypass the canonical resolver). The
        # resolved plan version is filled in from the harness result below.
        initial_plan = None if backend == "harness" else plan_version

        # ── Turn envelope (P0-1 item 3) ──────────────────────────
        # Create the turn in 'accepted' state up front so the UI sees the
        # request has been picked up (rather than inferring from a comment
        # count). The terminal transition is written at each outcome below.
        turn_id = _create_turn(
            pg_conn, thread_id, watch_id, watch_role, backend,
            request_comment_id, execution_plan_version=initial_plan,
            lease_id=watch.get("lease_id"),
        )

        # ── Leased-mode gate (R1 hard stop, pre-invocation) ──────
        # 'freebuff' is the LEASED interactive path: an agent must have
        # acquired an ACTIVE role lease AND be in a polling loop for the
        # turn to run. Without one the send fails immediately with the
        # exact reason — no silent 90s timeout while nobody picks up the
        # NATS turn.requested.
        #
        # The watch is deliberately kept OPEN on this failure: closing it
        # orphans the session (the UI could no longer resume it, so the
        # error history became unreachable and messages looked like they
        # vanished). Staying active means every send to a lease-less role
        # fails fast with the same visible reason until a lease is issued.
        #
        # The gate failure is NOT a consumed turn: last_activity is touched
        # (so idle sweeps keep the session fresh while the user tries) but
        # turn_count is left alone — a lease-less role that keeps failing
        # must not burn its 20-turn budget on failures that never ran.
        if backend == "freebuff":
            admitted, reason = evaluate_lease_dispatch(lease)
        if backend == "freebuff" and not admitted:
            _log("Watch %s: leased role %s has no valid lease — failing turn (%s)",
                 watch_id[:8], watch_role, reason)
            _post_assembly_comment(
                pg_conn,
                thread_id,
                f"[system] Agent {watch_role} encountered an error: {reason}",
                "system",
            )
            _set_turn_state(pg_conn, turn_id, "failed", failure_detail=reason)
            _touch_watch_activity(pg_conn, watch_id)
            continue

        if backend == "freebuff":
            # FreeBuff session already owns context — emit pointer event.
            # The session polls Assembly directly (duality-ui polling loop).
            # We do NOT bump turn_count here — the session owns its own
            # accounting. Lease consumption also handled by the session.
            # The turn stays 'accepted': the freebuff session owns the
            # reply, so the subscriber cannot observe completion.
            await _emit_turn_requested(
                nc, thread_id, watch_role, comment_role,
                watch.get("lease_id"), turn_id,
            )
            continue

        # Build context appropriate for the backend
        if backend == "harness":
            # Full reconstruction for ephemeral OpenCode execution
            prompt = _build_thread_context(pg_conn, thread_id, watch_role)
        else:
            # operator: incremental — just the new comment, session has context
            prompt = _build_incremental_context(pg_conn, thread_id, watch_role, comment_role)

        _set_turn_state(pg_conn, turn_id, "running",
                        execution_plan_version=initial_plan)
        _log("Invoking %s via %s backend...", watch_role, backend)
        if backend == "harness":
            # No model override — harness-srv resolves the canonical Tackle
            # execution plan (P1 item 7).
            result = await _invoke_agent_harness(
                role=watch_role,
                prompt=prompt,
            )
        else:
            result = _invoke_agent_operator(
                role=watch_role,
                prompt=prompt,
                model=plan_version,
            )

        stdout = result.get("stdout", "") or ""
        exit_code = result.get("exit_code", 1)
        harness_state = result.get("state")

        # Trust the harness's classification when it gives one: exit 0 alone
        # means the runner terminated normally, not that the turn succeeded.
        if exit_code != 0 or harness_state in ("failed", "timed_out"):
            stderr = result.get("stderr", "") or ""
            stdout = result.get("stdout", "") or ""
            _log("Agent %s failed (exit=%s, state=%s): %s",
                 watch_role, exit_code, harness_state, stderr[:200])
            detail = _compose_failure_detail(
                stderr, stdout, exit_code, result.get("job_id"), harness_state
            )
            _post_assembly_comment(
                pg_conn,
                thread_id,
                f"[system] Agent {watch_role} encountered an error: {detail}",
                "system",
            )
            # Distinguish a timeout (harness exit 124 / 'timeout after' in
            # stderr) from a plain failure so the envelope carries the
            # honest terminal state.
            if (
                exit_code == 124
                or harness_state == "timed_out"
                or "timeout" in (stderr or "").lower()
            ):
                _set_turn_state(pg_conn, turn_id, "timed_out",
                                failure_detail=detail, job_id=result.get("job_id"),
                                execution_plan_version=result.get("plan_version"))
            else:
                _set_turn_state(pg_conn, turn_id, "failed",
                                failure_detail=detail, job_id=result.get("job_id"),
                                execution_plan_version=result.get("plan_version"))
            _bump_turn_count(pg_conn, watch_id)
            continue

        # 4.5. Post the agent's reasoning trace ("thinking") BEFORE the
        #     response so the thread reads thinking → answer, matching the
        #     Freebuff UX. Only the harness (opencode JSON event stream)
        #     path carries reasoning today; leased freebuff sessions own
        #     their context and emit none here.
        trace = result.get("trace") or ""
        if isinstance(trace, str) and trace.strip():
            _post_assembly_comment(
                pg_conn,
                thread_id, trace[:4000], "thinking",
                model=lease.get("model") if lease else None,
            )
            _log("Posted reasoning trace for %s (%d chars)",
                 watch_role, min(len(trace), 4000))

        # 5. Post agent response
        response_preview = stdout[:3000]
        response_comment_id = _post_assembly_comment(
            pg_conn,
            thread_id, response_preview, watch_role,
            model=lease.get("model") if lease else None,
        )
        if response_comment_id:
            _log("Posted response as comment %s", response_comment_id[:8])

        # 5.5. Turn envelope: mark the turn completed with the response
        #      comment id so the UI can link request → response.
        _set_turn_state(pg_conn, turn_id, "completed",
                        response_comment_id=response_comment_id,
                        job_id=result.get("job_id"),
                        execution_plan_version=result.get("plan_version"))

        # 6. Re-check coordinator with the actual response.
        #    Harness (cloud executor) needs no role lease — it launches
        #    opencode/codex/gemini with a prompt. Treat its lease as
        #    always-valid so R1 doesn't close the watch after one turn.
        lease_for_resolution = (
            {"status": "ACTIVE", "budget_units": None,
             "consumed_units": 0, "expires_at": None}
            if backend == "harness"
            else lease
        )
        post_resolution = resolve_conversation_outcome(
            watch=watch,
            lease=lease_for_resolution,
            last_agent_response=stdout,
            now_ms=int(time.time() * 1000),
        )
        _log("Post-response coordinator: %s → %s (%s)",
             watch_role, post_resolution.outcome, post_resolution.reason)

        if is_terminal(post_resolution.outcome):
            _close_watch(
                pg_conn,
                watch_id,
                post_resolution.reason,
                close_code=close_code_for_outcome(post_resolution.outcome),
            )
        else:
            _bump_turn_count(pg_conn, watch_id)

        # 7. Consume lease unit — the harness backend accounts for itself
        #    (harness-srv increments consumed_units on exit 0 via
        #    incrementConsumedUnits), so only the operator backend needs the
        #    subscriber-side consume. Without this guard each successful
        #    harness turn double-counts (2 units per turn).
        if backend != "harness":
            _consume_lease(watch_role)


# ═══════════════════════════════════════════════════════════════════════
#  Session-event ingress (P2 item 9 — event stream is the dispatch source)
# ═══════════════════════════════════════════════════════════════════════
# The durable duality.session_events log is the canonical transport for user
# messages: the /messages endpoint writes a comment.created envelope FIRST
# (source), then projects the Assembly comment (render). This ingress LISTENs
# on the duality_session_events channel (fired by the V113 AFTER INSERT
# trigger) and dispatches the turn from the typed envelope — the Assembly
# comment is no longer the dispatch trigger, only a projection.

def _fetch_session_event(
    pg_conn: Any,
    thread_id: str,
    seq: int,
) -> dict[str, Any] | None:
    """Fetch one duality.session_events row by (thread_id, seq).

    Returns the row as a dict with payload decoded to a dict (JSONB comes
    back from psycopg2 as a string unless a typecaster is registered), or
    None when the row does not exist.
    """
    with pg_conn.cursor() as cur:
        cur.execute(
            """SELECT seq, thread_id, turn_id, watch_id, event_type, payload,
                      created_at
               FROM duality.session_events
               WHERE thread_id = %s::uuid AND seq = %s
               LIMIT 1""",
            (thread_id, seq),
        )
        cols = [d[0] for d in cur.description]
        row = cur.fetchone()
    if not row:
        return None
    event = dict(zip(cols, row))
    payload = event.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = {}
    event["payload"] = payload if isinstance(payload, dict) else {}
    return event


async def _handle_session_event(
    nc: Any,
    pg_conn: Any,
    thread_id: str,
    seq: int,
) -> None:
    """Dispatch a turn from a duality.session_events NOTIFY (P2 item 9).

    Only comment.created envelopes are dispatch triggers (turn.* / thinking /
    watch.status envelopes are observation-only). The subscriber's own agent
    response also lands as a comment.created envelope with role == the watch
    role — the self-reply guard inside handle_comment_created skips it, so no
    dispatch loop. System/thinking roles are skipped up front.
    """
    event = await asyncio.to_thread(_fetch_session_event, pg_conn, thread_id, seq)
    if not event:
        return
    if event["event_type"] != "comment.created":
        return
    payload = event["payload"]
    role = payload.get("role", "") or ""
    if role in ("system", "thinking"):
        return
    comment_id = payload.get("comment_id", "") or ""

    # Build a duality-conversation-shaped envelope so handle_comment_created
    # normalizes it via the flat branch. already_recorded=True because the
    # event row already exists (it IS the source — no durable dedup claim).
    envelope: dict[str, Any] = {
        "event_id": f"session-event:{seq}",
        "payload": {
            "thread_id": thread_id,
            "role": role,
            "comment_id": comment_id,
            "forum_slug": "",
        },
    }
    _log("session-event %s: comment.created (thread=%s, role=%s)",
         seq, thread_id[:8], role)
    await handle_comment_created(nc, pg_conn, envelope, already_recorded=True)


# ═══════════════════════════════════════════════════════════════════════
#  Main loop
# ═══════════════════════════════════════════════════════════════════════
# NATS is publish-only after P2 item 9: the subscriber emits
# conversation.turn.requested for freebuff sessions but no longer SUBSCRIBES
# to assembly.comment.created — that was the legacy transport, and the single
# dispatch ingress is the durable duality_session_events stream. Removing the
# subscription eliminates the duplicate PG+NATS delivery path (items 5/10).

async def run_interactive_turn_subscriber() -> None:  # noqa: C901
    """Main loop: poll cascade.events for session-event wakeups, dispatch turns.

    One event source:
    The durable ``duality.session_events`` stream is the dispatch source
    (P2 item 9). The /messages endpoint writes a comment.created envelope
    first; the V113/V227 AFTER INSERT trigger enqueues a wakeup onto
    ``cascade.events`` (event_type ``duality.session.<event_type>``); this
    loop polls that bus from a persisted sequence offset, fetches the
    source row by (thread_id, seq) and dispatches turns. NATS is
    publish-only (conversation.turn.requested for freebuff sessions); the
    legacy assembly.comment.created subscription was removed so there is
    no second ingress to double-deliver (item 5/10).
    """
    try:
        import psycopg2
        import psycopg2.extensions
        import psycopg2.extras
    except ImportError as e:
        _log("FATAL: %s — install with: pip install psycopg2-binary", e)
        sys.exit(1)

    try:
        import nats
    except ImportError as e:
        _log("FATAL: %s — install with: pip install nats-py", e)
        sys.exit(1)

    # ── Connect to PostgreSQL ──
    # application_name tags this connection so liveness probes (nebula-srv
    # /api/cascade/subscriber-status → pg_stat_activity) can tell whether the
    # subscriber daemon is alive before a user sends a message.
    _log("Connecting to PostgreSQL...")
    pg_conn = _connect_pg_poll()
    if not _acquire_poller_singleton_lock(pg_conn):
        _log(
            "FATAL: another cascade interactive-turn subscriber holds the "
            "poll lock — refusing to start (the offset file is single-process state)"
        )
        pg_conn.close()
        return
    _log("PostgreSQL connected (poller singleton lock held)")

    # ── Poll cascade.events for duality.session.* wakeups ──
    # P2 item 9: the durable event stream is the transport; Assembly comments
    # are a projection. The V113/V227 AFTER INSERT trigger inserts a wakeup
    # row onto cascade.events with payload {thread_id, seq, event_key}; we
    # fetch the typed envelope from duality.session_events and dispatch it.
    last_sequence, processed_ids = read_offset()
    processed_set = set(processed_ids)
    if not os.path.exists(OFFSET_FILE):
        # First run after conversion: start at the head so historical session
        # events are not replayed as fresh turns.
        with pg_conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(MAX(sequence_number), 0) FROM cascade.events"
            )
            last_sequence = int(cur.fetchone()[0])
        write_offset(last_sequence, [])
    _log("Polling cascade.events every %ss for %s%% from sequence %s; offset=%s",
         POLL_INTERVAL, EVENT_TYPE_PREFIX, last_sequence, OFFSET_FILE)

    # ── Connect to NATS (publish-only: conversation.turn.requested) ──
    _log("Connecting to NATS at %s...", NATS_URL)
    nc = await nats.connect(NATS_URL, name="interactive_turn_subscriber")
    _log("NATS connected (publish-only)")

    _log("Forum: %s | Harness: %s", FORUM_SLUG, HARNESS_SRV_URL)

    # ── cascade.events polling loop ──
    poller = _CascadeEventPoller(
        pg_conn,
        nc,
        _handle_session_event,
        last_sequence=last_sequence,
        processed_ids=processed_set,
    )
    pg_task = asyncio.create_task(poller.run())

    # ── Wait for shutdown ──
    try:
        await _shutdown.wait()
    except asyncio.CancelledError:
        pass
    finally:
        _log("Shutting down — %d events processed", poller.processed_count)
        pg_task.cancel()
        try:
            await pg_task
        except asyncio.CancelledError:
            pass
        await nc.drain()
        poller.close()
        _log("Connections closed")


# ── Entry point ─────────────────────────────────────────────────────

def main() -> None:
    """Entry point — installs signal handlers and runs the async loop."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except NotImplementedError:
            pass

    _log("Starting Interactive Turn Subscriber...")
    _log("NATS: %s (publish-only) | Harness: %s", NATS_URL, HARNESS_SRV_URL)
    try:
        loop.run_until_complete(run_interactive_turn_subscriber())
    except KeyboardInterrupt:
        _log("Interrupted")
    finally:
        loop.close()
        _log("Interactive Turn Subscriber stopped")


if __name__ == "__main__":
    main()
