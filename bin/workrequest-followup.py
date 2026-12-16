#!/usr/bin/env python3
"""Create exactly one linked follow-up from a settled WorkRequest outcome.

    python3 bin/workrequest-followup.py \
      --outcome-id <uuid> \
      --title "Follow-up: fix the parity mismatch" \
      --description "Investigate the one mismatched payload." \
      --role devops \
      --request-kind attestation \
      --acceptance-criteria-json '["Name the mismatch", "Record evidence"]'

The nebula-srv route calls resolution.work_request_followup_create(...). The
unique partial edge index on caused_followup/outcome_id makes a second call a
409 followup_exists. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_NEBULA_URL = os.environ.get("NEBULA_URL", "http://localhost:3101")


def _post_json(url: str, payload: dict, timeout: float) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return getattr(resp, "status", 200), json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"error": raw[:500]}
        return exc.code, body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create one linked WorkRequest follow-up")
    parser.add_argument("--outcome-id", required=True, help="settled outcome uuid")
    parser.add_argument("--title", required=True, help="follow-up title")
    parser.add_argument("--description", required=True, help="follow-up description")
    parser.add_argument("--role", required=True, help="target role")
    parser.add_argument("--request-kind", required=True, help="request kind")
    parser.add_argument(
        "--acceptance-criteria-json",
        default="[]",
        help="JSON array of acceptance criteria (default: [])",
    )
    parser.add_argument(
        "--created-by",
        default=os.environ.get("HARNESS_ROLE") or "workrequest-lane",
        help="actor name (default: HARNESS_ROLE or workrequest-lane)",
    )
    parser.add_argument(
        "--nebula-url",
        default=DEFAULT_NEBULA_URL,
        help="nebula-srv base URL (default: NEBULA_URL or http://localhost:3101)",
    )
    parser.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout seconds")
    args = parser.parse_args(argv)

    try:
        acceptance = json.loads(args.acceptance_criteria_json)
    except json.JSONDecodeError as exc:
        print(
            f"error: --acceptance-criteria-json is not valid JSON: {exc}",
            file=sys.stderr,
        )
        return 2
    if not isinstance(acceptance, list):
        print("error: --acceptance-criteria-json must be a JSON array", file=sys.stderr)
        return 2

    payload = {
        "outcome_id": args.outcome_id,
        "title": args.title,
        "description": args.description,
        "role": args.role,
        "request_kind": args.request_kind,
        "acceptance_criteria": acceptance,
        "created_by": args.created_by,
    }
    url = args.nebula_url.rstrip("/") + "/api/work-requests/follow-ups"

    try:
        status, body = _post_json(url, payload, args.timeout)
    except Exception as exc:  # noqa: BLE001 — report a clean CLI failure
        print(f"error: could not reach nebula-srv: {exc}", file=sys.stderr)
        return 1

    if 200 <= status < 300:
        print(json.dumps(body, sort_keys=True))
        return 0

    print(
        f"error: follow-up rejected (HTTP {status}): "
        f"{body.get('code') or body.get('error') or body}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
