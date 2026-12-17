#!/usr/bin/env python3
"""Inspect dead-lettered WorkRequests and explicitly requeue one.

Commands:
    python3 bin/workrequest-dead-letter.py list
    python3 bin/workrequest-dead-letter.py list --role devops --limit 20
    python3 bin/workrequest-dead-letter.py list --all
    python3 bin/workrequest-dead-letter.py requeue --request-id <uuid> \
      --requeued-by architect

The helper uses the house PostgreSQL DSN convention. `requeue` calls
resolution.work_request_requeue(...), which clears the dead-letter block,
resets the retry baseline to the current claim count, and restores APPROVED.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

DEFAULT_DSN = os.environ.get(
    "CONDUIT_PG_DSN",
    "postgresql://pguser:pgpass@localhost:5432/nexus",
)

LIST_SQL = """
    SELECT dl.request_id::text AS request_id,
           wr.title,
           dl.role,
           dl.attempts,
           dl.max_attempts,
           dl.last_reason,
           dl.last_claim_id::text AS last_claim_id,
           dl.last_harness_job_id,
           dl.dead_lettered_at,
           dl.requeued_at,
           dl.requeued_by
      FROM resolution.work_request_dead_letter dl
      JOIN resolution.work_request wr ON wr.id = dl.request_id
     WHERE (%s OR dl.requeued_at IS NULL)
       AND (%s IS NULL OR dl.role = %s)
     ORDER BY dl.dead_lettered_at DESC, dl.request_id
     LIMIT %s
"""

REQUEUE_SQL = """
    SELECT resolution.work_request_requeue(%s::uuid, %s::text)::text AS request_id
"""


def _load_conn(dsn: str):
    import psycopg2  # lazy: --help must not require the driver
    return psycopg2.connect(dsn)


def list_dead_letters(
    conn,
    *,
    role: str | None = None,
    limit: int = 50,
    include_requeued: bool = False,
) -> list[dict[str, Any]]:
    role_value = role.strip() if role and role.strip() else None
    with conn.cursor() as cur:
        cur.execute(LIST_SQL, (include_requeued, role_value, role_value, int(limit)))
        names = [desc.name for desc in (cur.description or [])]
        rows = [dict(zip(names, row)) for row in cur.fetchall()]
    return rows


def requeue(
    conn,
    request_id: str,
    requeued_by: str,
) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(REQUEUE_SQL, (request_id, requeued_by))
        row = cur.fetchone()
        if not row or not row[0]:
            raise RuntimeError("work_request_requeue returned no request id")
        new_id = str(row[0])
    return {
        "request_id": new_id,
        "requeued": True,
        "business_status": "APPROVED",
        "requeued_by": requeued_by,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect and requeue dead-lettered WorkRequests"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    list_cmd = sub.add_parser("list", help="list dead-lettered WorkRequests")
    list_cmd.add_argument("--role", default=None, help="filter by target role")
    list_cmd.add_argument(
        "--limit", type=int, default=50, help="maximum rows (default: 50)"
    )
    list_cmd.add_argument(
        "--all",
        action="store_true",
        help="include rows that were already requeued",
    )
    list_cmd.add_argument(
        "--dsn",
        default=DEFAULT_DSN,
        help="PostgreSQL DSN (default: CONDUIT_PG_DSN or local nexus database)",
    )

    requeue_cmd = sub.add_parser("requeue", help="requeue one dead-lettered request")
    requeue_cmd.add_argument("--request-id", required=True, help="WorkRequest uuid")
    requeue_cmd.add_argument(
        "--requeued-by",
        default=os.environ.get("HARNESS_ROLE") or os.environ.get("USER") or "operator",
        help="operator actor name (default: HARNESS_ROLE or USER or operator)",
    )
    requeue_cmd.add_argument(
        "--dsn",
        default=DEFAULT_DSN,
        help="PostgreSQL DSN (default: CONDUIT_PG_DSN or local nexus database)",
    )

    args = parser.parse_args(argv)

    if args.command == "list" and args.limit < 1:
        print("error: --limit must be >= 1", file=sys.stderr)
        return 2

    try:
        conn = _load_conn(args.dsn)
    except Exception as exc:  # noqa: BLE001 — report a clean CLI failure
        print(f"error: could not connect to PostgreSQL: {exc}", file=sys.stderr)
        return 1

    try:
        if args.command == "list":
            rows = list_dead_letters(
                conn,
                role=args.role,
                limit=args.limit,
                include_requeued=args.all,
            )
            print(json.dumps(rows, default=str, sort_keys=True))
            return 0
        with conn:
            result = requeue(conn, args.request_id, args.requeued_by)
        print(json.dumps(result, default=str, sort_keys=True))
        return 0
    except Exception as exc:  # noqa: BLE001 — report a clean CLI failure
        print(f"error: dead-letter operation failed: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
