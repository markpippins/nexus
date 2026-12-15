"""kernel_subscriber.py — cascade.events consumer for kernel transitions.

W1 (plan 8261677): the subscriber no longer LISTENs on the
``kernel_transition_committed`` channel. ``kernel.trg_notify_transition``
enqueues each committed transition onto ``cascade.events`` with
``event_type = 'kernel.transition.committed'``; this process polls that bus
from a persisted sequence offset, dedups on ``event_id``, and publishes each
transition as a CanonicalEnvelope over NATS.

This is the bridge between the **PostgreSQL Semantic Kernel** (the
append-only event log) and **Cascade** (the orchestration runtime that
responds to events).

    # Terminal 1 — Cascade file poller (existing)
    python3 main.py

    # Terminal 2 — Kernel cascade.events subscriber
    DATABASE_URL=postgres://pguser:pgpass@localhost:5432/nexus python3 kernel_subscriber.py

Architecture::

    PostgreSQL                              Python                     NATS
    kernel.transition_event                 kernel_subscriber.py       ──→ CanonicalEnvelope
        │  AFTER INSERT trigger                  │                          on subject:
        │  ──→ INSERT cascade.events             │                          kernel.transition.committed
        │                                       │
        └────────────── poll cascade.events ─────┘
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from typing import Any

# ── Path setup ──────────────────────────────────────────────────────
_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PARENT not in sys.path:
    sys.path.insert(0, _PARENT)

# ── Configuration ───────────────────────────────────────────────────
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgres://pguser:pgpass@localhost:5432/nexus",
)
NATS_URL = os.getenv("NATS_URL")
EVENT_TYPE = "kernel.transition.committed"
POLL_INTERVAL = float(os.getenv("CASCADE_POLL_INTERVAL_SECONDS", "1.0"))
OFFSET_FILE = os.getenv(
    "CASCADE_OFFSET_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "kernel_subscriber.offset.json"),
)
BATCH_SIZE = int(os.getenv("CASCADE_POLL_BATCH_SIZE", "200"))
SEEN_CAP = 5000

# ── Globals for graceful shutdown ──────────────────────────────────
_running = True


def _signal_handler(signum: int, _frame: Any) -> None:
    global _running
    print(f"[kernel_subscriber] Signal {signum} received — shutting down...",
          file=sys.stderr)
    _running = False


signal.signal(signal.SIGTERM, _signal_handler)
signal.signal(signal.SIGINT, _signal_handler)


# ── Offset persistence (W1.5 replay/dedup) ─────────────────────────

def read_offset() -> tuple[int, list[str]]:
    try:
        with open(OFFSET_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            return int(data.get("last_sequence", 0)), list(
                data.get("processed_ids", [])
            )
    except (FileNotFoundError, json.JSONDecodeError, ValueError):
        return 0, []


def write_offset(last_sequence: int, processed_ids: list[str]) -> None:
    tmp = f"{OFFSET_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "last_sequence": int(last_sequence),
                "processed_ids": processed_ids[-SEEN_CAP:],
            },
            fh,
        )
    os.replace(tmp, OFFSET_FILE)


# ── Core subscriber ─────────────────────────────────────────────────

def _build_kernel_transition_subject(event_type: str) -> str:
    """Map a kernel event_type to a NATS subject.

    Pattern: nexus.kernel.v1.transition.<event_type_snake>

    Examples:
        intent.created    → nexus.kernel.v1.transition.intent.created
        transition.committed → nexus.kernel.v1.transition.transition.committed
    """
    return f"nexus.kernel.v1.transition.{event_type}"


def _row_payload(row: dict[str, Any]) -> dict[str, Any]:
    """Flatten a cascade.events row into the legacy kernel payload shape."""
    payload = dict(row.get("payload") or {})
    payload.setdefault("event_id", str(row["event_id"]))
    payload.setdefault("event_type", "kernel.transition")
    payload.setdefault("aggregate_type", row.get("aggregate_type"))
    payload.setdefault("aggregate_id", row.get("aggregate_id"))
    payload.setdefault("actor", row.get("actor_id"))
    ts = row.get("event_timestamp")
    payload.setdefault("timestamp", ts.isoformat() if hasattr(ts, "isoformat") else str(ts or ""))
    payload.setdefault(
        "causation_id",
        str(row["causation_id"]) if row.get("causation_id") else None,
    )
    return payload


def _build_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    """Build the event dict that nats_publisher expects for enqueue."""
    return {
        "id": payload["event_id"],
        "type": payload["event_type"],
        "timestamp": payload["timestamp"],
        "source": "kernel",
        "payload": {
            "aggregate_type": payload.get("aggregate_type"),
            "aggregate_id": payload.get("aggregate_id"),
            "actor": payload.get("actor"),
            "raw": payload,
        },
    }


def _publish_row(row: dict[str, Any]) -> None:
    payload = _row_payload(row)
    event_type = payload.get("event_type", "unknown")
    subject = _build_kernel_transition_subject(event_type)

    print(f"[kernel_subscriber] Transition committed: "
          f"{event_type} ({payload.get('event_id', '?')})")

    try:
        from nats_publisher import enqueue_publish, publish_failure_event
        from nats_envelope.envelope import CanonicalEnvelope, Classification

        event_dict = _build_envelope(payload)

        # ── D-T19-1: enforce identity, no self-correlation ──
        # WorkRequest transitions MUST carry correlation_id (the WR identity)
        # and causation_id (the conduit event that caused this transition).
        correlation_id = payload.get("correlation_id")
        causation_id = payload.get("causation_id")
        if event_type.startswith("work_request.") and not correlation_id:
            print(
                f"[kernel_subscriber] SCHEMA VIOLATION: "
                f"WorkRequest event {event_type} "
                f"({payload.get('event_id', '?')}) missing "
                f"correlation_id — rejecting (no self-correlation)",
                file=sys.stderr,
            )
            publish_failure_event(
                "watchdog",
                f"WorkRequest event {event_type} missing correlation_id",
                aggregate_id=payload.get("aggregate_id"),
                causation_id=causation_id,
            )
            return
        if event_type.startswith("work_request.") and not causation_id:
            print(
                f"[kernel_subscriber] SCHEMA VIOLATION: "
                f"WorkRequest event {event_type} "
                f"({payload.get('event_id', '?')}) missing "
                f"causation_id — rejecting (no self-correlation)",
                file=sys.stderr,
            )
            publish_failure_event(
                "watchdog",
                f"WorkRequest event {event_type} missing causation_id",
                aggregate_id=payload.get("aggregate_id"),
                correlation_id=correlation_id,
            )
            return

        envelope = CanonicalEnvelope(
            event_id=payload.get("event_id", ""),
            event_type=event_type,
            occurred_at=payload.get("timestamp", ""),
            origin_component="kernel",
            domain="kernel",
            correlation_id=correlation_id,
            causation_id=causation_id,
            classification=Classification.INTERNAL,
            subject=subject,
            payload=event_dict,
        )
        enqueue_publish(subject, envelope)
    except ImportError as e:
        print(f"[kernel_subscriber] Enqueue import error: {e}", file=sys.stderr)
        print(f"[kernel_subscriber] [EVENT] {subject}")
        print(json.dumps(payload, indent=2))
    except Exception as e:
        print(f"[kernel_subscriber] Enqueue error: {e}", file=sys.stderr)


def run_kernel_subscriber() -> None:
    """Main loop: poll cascade.events and publish over NATS."""
    try:
        import psycopg2
        import psycopg2.extras
    except ImportError:
        print(
            "[kernel_subscriber] FATAL: psycopg2 is not installed.\n"
            "  Install it with:  pip install psycopg2-binary\n"
            "  Or add it to requirements.txt.",
            file=sys.stderr,
        )
        sys.exit(1)

    if NATS_URL:
        try:
            from nats_publisher import start_nats_sidecar
            start_nats_sidecar(NATS_URL)
            print(f"[kernel_subscriber] NATS sidecar started ({NATS_URL})")
        except ImportError:
            print("[kernel_subscriber] nats_publisher not available — "
                  "events will not be published over NATS",
                  file=sys.stderr)
    else:
        print("[kernel_subscriber] NATS_URL not set — events will be "
              "printed to stdout only",
              file=sys.stderr)

    conn = psycopg2.connect(DATABASE_URL)
    conn.set_isolation_level(
        psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT
    )

    last_sequence, processed_ids = read_offset()
    processed_set = set(processed_ids)

    print(f"[kernel_subscriber] Polling cascade.events every {POLL_INTERVAL}s "
          f"for {EVENT_TYPE} from sequence {last_sequence}; offset={OFFSET_FILE}")

    try:
        while _running:
            with conn.cursor(
                cursor_factory=psycopg2.extras.RealDictCursor
            ) as cur:
                cur.execute(
                    """
                    SELECT event_id, event_type, source, event_timestamp,
                           payload, aggregate_type, aggregate_id,
                           actor_type, actor_id, causation_id,
                           caused_by_event_type, sequence_number
                      FROM cascade.events
                     WHERE sequence_number > %s
                       AND event_type = %s
                     ORDER BY sequence_number
                     LIMIT %s
                    """,
                    (last_sequence, EVENT_TYPE, BATCH_SIZE),
                )
                rows = cur.fetchall()

            if not rows:
                time.sleep(POLL_INTERVAL)
                continue

            for row in rows:
                event_id = str(row["event_id"])
                if event_id in processed_set:
                    last_sequence = int(row["sequence_number"])
                    continue
                try:
                    _publish_row(dict(row))
                except Exception as e:
                    print(f"[kernel_subscriber] row error: {e}", file=sys.stderr)
                processed_set.add(event_id)
                last_sequence = int(row["sequence_number"])

            write_offset(last_sequence, list(processed_set))
    finally:
        conn.close()
        print("[kernel_subscriber] Connection closed")

        if NATS_URL:
            try:
                from nats_publisher import stop_nats_sidecar
                stop_nats_sidecar()
            except ImportError:
                pass


def main() -> None:
    """Entry point."""
    print("[kernel_subscriber] Starting cascade.events Kernel Subscriber...")
    run_kernel_subscriber()


if __name__ == "__main__":
    main()
