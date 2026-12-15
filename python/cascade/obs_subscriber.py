"""obs_subscriber.py — cascade.events consumer for PEB/Vision/Questions observability.

W1 (plan 8261677): this subscriber no longer LISTENs on PostgreSQL
channels. It polls the canonical ``cascade.events`` bus from a persisted
sequence offset, dedups on ``event_id``, and publishes each event as a
CanonicalEnvelope over NATS.

Architecture::

    PostgreSQL                              Python                     NATS
    peb.governance_events                   obs_subscriber.py          ──→ CanonicalEnvelope
        │  AFTER INSERT trigger                  │                          on subjects:
        │  ──→ INSERT cascade.events             │                          nexus.peb.v1.governance.created
        │                                       │
    vision.lifecycle_events (view)             │                          nexus.vision.v1.lifecycle.created
        │  INSTEAD OF INSERT trigger            │
        │  ──→ INSERT cascade.events             │
        │                                       │
    nebula.open_questions                     │                          nexus.open_questions.v1.answered
        │  AFTER UPDATE trigger                 │                          nexus.open_questions.v1.resolved
        │  ──→ INSERT cascade.events             │
        │                                       │
        └────────────── poll cascade.events ─────┘

Migration bar (W1.5): equivalent delivery, dedup on replay, catch-up from a
stale offset, and bounded latency (poll interval + processing).

    DATABASE_URL=postgres://pguser:pgpass@localhost:5432/nexus python3 obs_subscriber.py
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
POLL_INTERVAL = float(os.getenv("CASCADE_POLL_INTERVAL_SECONDS", "1.0"))
OFFSET_FILE = os.getenv(
    "CASCADE_OFFSET_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "obs_subscriber.offset.json"),
)
BATCH_SIZE = int(os.getenv("CASCADE_POLL_BATCH_SIZE", "200"))
SEEN_CAP = 5000

# event_type → NATS subject (unchanged downstream fan-out; D1)
EVENT_SUBJECTS = {
    "peb.governance.created": "nexus.peb.v1.governance.created",
    "vision.lifecycle.created": "nexus.vision.v1.lifecycle.created",
    "question.answered": "nexus.open_questions.v1.answered",
    "question.resolved": "nexus.open_questions.v1.resolved",
}

# ── Globals for graceful shutdown ──────────────────────────────────
_running = True


def _signal_handler(signum: int, _frame: Any) -> None:
    global _running
    print(f"[obs_subscriber] Signal {signum} received — shutting down...",
          file=sys.stderr)
    _running = False


signal.signal(signal.SIGTERM, _signal_handler)
signal.signal(signal.SIGINT, _signal_handler)


# ── Offset persistence (W1.5 replay/dedup) ─────────────────────────

def read_offset() -> tuple[int, list[str]]:
    """Return (last_sequence, processed_event_ids) from the offset file."""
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

def _source_for(event_type: str) -> str:
    if event_type.startswith("peb."):
        return "peb"
    if event_type.startswith("vision."):
        return "vision"
    if event_type.startswith("question."):
        return "open_questions"
    return "unknown"


def _row_payload(row: dict[str, Any]) -> dict[str, Any]:
    """Flatten a cascade.events row into the legacy envelope payload shape."""
    payload = dict(row.get("payload") or {})
    payload.setdefault("event_type", row["event_type"])
    payload.setdefault("aggregate_type", row.get("aggregate_type"))
    payload.setdefault("aggregate_id", row.get("aggregate_id"))
    payload.setdefault("event_id", str(row["event_id"]))
    ts = row.get("event_timestamp")
    payload.setdefault("timestamp", ts.isoformat() if hasattr(ts, "isoformat") else str(ts or ""))
    return payload


def _build_envelope(
    payload: dict[str, Any],
    source: str,
    aggregate_type: str,
) -> dict[str, Any]:
    """Build the event dict that nats_publisher expects for enqueue."""
    return {
        "id": str(payload.get("event_id", payload.get("aggregate_id", ""))),
        "type": payload.get("event_type", f"{source}.created"),
        "timestamp": payload.get("timestamp", ""),
        "source": source,
        "payload": {
            "aggregate_type": aggregate_type,
            "aggregate_id": payload.get("aggregate_id"),
            "actor": payload.get("actor"),
            "raw": payload,
        },
    }


def _publish_row(row: dict[str, Any]) -> None:
    """Publish one cascade.events row to its unchanged NATS subject."""
    event_type = row["event_type"]
    subject = EVENT_SUBJECTS.get(event_type)
    if not subject:
        return

    payload = _row_payload(row)
    source = _source_for(event_type)
    aggregate_type = row.get("aggregate_type") or "unknown"

    print(f"[obs_subscriber] {event_type}: "
          f"{payload.get('event_type')} ({row['event_id']})")

    try:
        from nats_publisher import enqueue_publish
        from nats_envelope.envelope import (
            CanonicalEnvelope, Classification,
        )

        event_dict = _build_envelope(payload, source, aggregate_type)
        envelope = CanonicalEnvelope(
            event_id=str(row["event_id"]),
            event_type=payload.get("event_type", event_type),
            occurred_at=payload.get("timestamp", ""),
            origin_component=source,
            domain=source,
            correlation_id=str(row.get("causation_id") or row["event_id"]),
            causation_id=(
                str(row["causation_id"]) if row.get("causation_id") else None
            ),
            classification=Classification.INTERNAL,
            subject=subject,
            payload=event_dict,
        )
        enqueue_publish(subject, envelope)
    except ImportError as e:
        print(f"[obs_subscriber] Enqueue import error: {e}", file=sys.stderr)
        print(f"[obs_subscriber] [EVENT] {subject}")
        print(json.dumps(payload, indent=2))
    except Exception as e:
        print(f"[obs_subscriber] Enqueue error: {e}", file=sys.stderr)


def run_obs_subscriber() -> None:
    """Main loop: poll cascade.events and publish over NATS."""
    try:
        import psycopg2
        import psycopg2.extras
    except ImportError:
        print(
            "[obs_subscriber] FATAL: psycopg2 is not installed.\n"
            "  Install it with:  pip install psycopg2-binary\n"
            "  Or add it to requirements.txt.",
            file=sys.stderr,
        )
        sys.exit(1)

    # ── Start NATS sidecar (if NATS_URL is configured) ──
    if NATS_URL:
        try:
            from nats_publisher import start_nats_sidecar
            start_nats_sidecar(NATS_URL)
            print(f"[obs_subscriber] NATS sidecar started ({NATS_URL})")
        except ImportError:
            print("[obs_subscriber] nats_publisher not available — "
                  "events will be printed to stdout only",
                  file=sys.stderr)
    else:
        print("[obs_subscriber] NATS_URL not set — events will be "
              "printed to stdout only",
              file=sys.stderr)

    conn = psycopg2.connect(DATABASE_URL)
    conn.set_isolation_level(
        psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT
    )

    last_sequence, processed_ids = read_offset()
    processed_set = set(processed_ids)
    event_types = list(EVENT_SUBJECTS.keys())

    print(f"[obs_subscriber] Polling cascade.events every {POLL_INTERVAL}s "
          f"from sequence {last_sequence}; offset={OFFSET_FILE}")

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
                       AND event_type = ANY(%s)
                     ORDER BY sequence_number
                     LIMIT %s
                    """,
                    (last_sequence, event_types, BATCH_SIZE),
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
                except Exception as e:  # keep the loop alive
                    print(f"[obs_subscriber] row error: {e}", file=sys.stderr)
                processed_set.add(event_id)
                last_sequence = int(row["sequence_number"])

            write_offset(last_sequence, list(processed_set))
    finally:
        conn.close()
        print("[obs_subscriber] Connection closed")

        # ── Stop NATS sidecar ──
        if NATS_URL:
            try:
                from nats_publisher import stop_nats_sidecar
                stop_nats_sidecar()
            except ImportError:
                pass


def main() -> None:
    """Entry point."""
    print("[obs_subscriber] Starting Observability Subscriber...")
    run_obs_subscriber()


if __name__ == "__main__":
    main()
