#!/usr/bin/env python3
"""Read-only WorkRequest observability CLI (Campaign 7, V240).

Prints JSON with two read-only views:
  * resolution.work_request_inflight_status — in-flight WorkRequest state
    across queue, claims, blockers, decision tickets, revisions/refinements,
    budget, and latest admission outcome.
  * resolution.work_request_registry_health — stale harness jobs, stale
    ACTIVE role leases, and orphaned ACTIVE claims (flagged, not mutated).

Read-only: executes SELECT statements only. No writes, no service calls.

Usage:
    python3 bin/workrequest-observability.py
    python3 bin/workrequest-observability.py --database-url postgresql://...
    python3 bin/workrequest-observability.py --section inflight
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import sys
from typing import Any

DEFAULT_DATABASE_URL = (
    os.environ.get("CONDUIT_PG_DSN")
    or os.environ.get("NEXUS_PG_DSN")
    or "postgresql://pguser:pgpass@localhost:5432/nexus"
)

INFLIGHT_SQL = "SELECT * FROM resolution.work_request_inflight_status ORDER BY created_at ASC, request_id ASC"
HEALTH_SQL = "SELECT * FROM resolution.work_request_registry_health ORDER BY kind ASC, ref_id ASC"


def fetch(database_url: str, sql: str) -> list[dict[str, Any]]:
    import psycopg2  # local import: hermetic helpers do not need the driver
    from psycopg2.extras import RealDictCursor

    conn = psycopg2.connect(database_url)
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql)
            return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def build_report(database_url: str, section: str = "all") -> dict[str, Any]:
    report: dict[str, Any] = {
        "schema": "nexus.workrequest_observability.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    if section in ("all", "inflight"):
        report["inflight_status"] = fetch(database_url, INFLIGHT_SQL)
    if section in ("all", "health"):
        report["registry_health"] = fetch(database_url, HEALTH_SQL)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only WorkRequest observability")
    parser.add_argument(
        "--database-url",
        default=DEFAULT_DATABASE_URL,
        help="PostgreSQL DSN (default: CONDUIT_PG_DSN or local nexus)",
    )
    parser.add_argument(
        "--section",
        choices=("all", "inflight", "health"),
        default="all",
        help="which view(s) to print (default: all)",
    )
    args = parser.parse_args(argv)
    try:
        report = build_report(args.database_url, args.section)
    except Exception as exc:  # noqa: BLE001 — clean JSON error for operators
        print(json.dumps({"schema": "nexus.workrequest_observability.v1",
                          "error": str(exc)}, default=str, sort_keys=True))
        return 1
    print(json.dumps(report, default=str, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
