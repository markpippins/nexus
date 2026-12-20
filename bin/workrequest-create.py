#!/usr/bin/env python3
"""Create a role-targeted WorkRequest and its eligibility row in one call.

This is the small creation helper for putting a role-targeted request into the
scheduled WorkRequest lane queue:

    python3 bin/workrequest-create.py \
      --role devops \
      --title "Parity check: WorkRequest list vs detail" \
      --description "Compare the live list and detail WorkRequest payloads." \
      --request-kind attestation \
      --acceptance-criteria-json '["Record the compared fields", "Record evidence"]' \
      --created-by architect

The helper calls resolution.work_request_create(...) through psycopg2. The SQL
function validates role, request kind, JSON shape, and actor, then inserts one
APPROVED resolution.work_request and one resolution.request_role_eligibility
row atomically. Top-level creation requires an authorized creator role (planner
or architect by default), rejects duplicate open requests, and enforces the
open independent-root cap. Output is one JSON object with the new request id
and role.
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

CREATE_SQL = """
    SELECT resolution.work_request_create(
        %s::text, %s::text, %s::text, %s::text,
        %s::jsonb, %s::jsonb, %s::jsonb, %s::text
    )::text AS request_id
"""


def _load_json(raw: str | None, flag: str, expected: type) -> Any:
    if raw is None or raw.strip() == "":
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{flag} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, expected):
        kind = "object" if expected is dict else "array"
        raise ValueError(f"{flag} must be a JSON {kind}")
    return parsed


def create_work_request(
    conn,
    *,
    role: str,
    title: str,
    description: str | None = None,
    request_kind: str | None = None,
    context: dict[str, Any] | None = None,
    constraints: dict[str, Any] | None = None,
    acceptance_criteria: list[Any] | None = None,
    created_by: str = "workrequest-create",
) -> str:
    """Insert one APPROVED WorkRequest plus its role eligibility row."""
    params = (
        title,
        description,
        role,
        request_kind,
        json.dumps(context if context is not None else {}),
        json.dumps(constraints if constraints is not None else {}),
        None if acceptance_criteria is None else json.dumps(acceptance_criteria),
        created_by,
    )
    with conn.cursor() as cur:
        cur.execute(CREATE_SQL, params)
        row = cur.fetchone()
    if not row or not row[0]:
        raise RuntimeError("work_request_create returned no request id")
    return str(row[0])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create a role-targeted WorkRequest and eligibility row"
    )
    parser.add_argument("--role", required=True, help="target role (tackle.roles name)")
    parser.add_argument("--title", required=True, help="WorkRequest title")
    parser.add_argument("--description", default=None, help="WorkRequest description")
    parser.add_argument(
        "--request-kind",
        default=None,
        help="optional request kind from resolution.request_kind_registry",
    )
    parser.add_argument(
        "--context-json",
        default="{}",
        help="JSON object merged into WorkRequest context (default: {})",
    )
    parser.add_argument(
        "--constraints-json",
        default="{}",
        help="JSON object for WorkRequest constraints (default: {})",
    )
    parser.add_argument(
        "--acceptance-criteria-json",
        default=None,
        help="optional JSON array of acceptance criteria",
    )
    parser.add_argument(
        "--created-by",
        default=os.environ.get("HARNESS_ROLE") or os.environ.get("USER") or "workrequest-create",
        help="authorized creator role: planner or architect by default (default: HARNESS_ROLE or USER or workrequest-create)",
    )
    parser.add_argument(
        "--dsn",
        default=DEFAULT_DSN,
        help="PostgreSQL DSN (default: CONDUIT_PG_DSN or local nexus database)",
    )
    args = parser.parse_args(argv)

    try:
        context = _load_json(args.context_json, "--context-json", dict) or {}
        constraints = _load_json(args.constraints_json, "--constraints-json", dict) or {}
        acceptance = _load_json(
            args.acceptance_criteria_json, "--acceptance-criteria-json", list
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        import psycopg2  # lazy: --help must not require the driver
    except ImportError as exc:
        print(f"error: psycopg2 is required: {exc}", file=sys.stderr)
        return 1

    try:
        conn = psycopg2.connect(args.dsn)
    except Exception as exc:  # noqa: BLE001 — report a clean CLI failure
        print(f"error: could not connect to PostgreSQL: {exc}", file=sys.stderr)
        return 1

    try:
        with conn:
            request_id = create_work_request(
                conn,
                role=args.role,
                title=args.title,
                description=args.description,
                request_kind=args.request_kind,
                context=context,
                constraints=constraints,
                acceptance_criteria=acceptance,
                created_by=args.created_by,
            )
    except Exception as exc:  # noqa: BLE001 — report a clean CLI failure
        print(f"error: WorkRequest rejected: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()

    print(json.dumps({
        "request_id": request_id,
        "role": args.role,
        "business_status": "APPROVED",
        "request_kind": args.request_kind,
        "title": args.title,
        "created_by": args.created_by,
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
