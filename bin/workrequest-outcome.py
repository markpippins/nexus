#!/usr/bin/env python3
"""Record the typed outcome for a claimed WorkRequest.

Called by the agent that ran a WorkRequest lane job. The harness exports
HARNESS_JOB_ID and HARNESS_ROLE into the child, so the normal invocation is:

    python3 bin/workrequest-outcome.py \
      --request-id <uuid> --claim-id <uuid> \
      --outcome-type completed \
      --summary "Parity check completed: 0 mismatches." \
      --evidence-json '{"matched": 12, "mismatched": 0}' \
      --suggested-role devops

The nebula-srv route calls
resolution.work_request_outcome_record_with_followup(...), which checks the
claim, job, role, and lease and atomically records a completed outcome with
its linked follow-up. A failure rolls back the outcome so a retry can run.
Standard library only; no psycopg2 or gh dependency.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

DEFAULT_NEBULA_URL = os.environ.get("NEBULA_URL", "http://localhost:3101")

_EVIDENCE_KEY_ALIASES = {
    "list_status_code": "list_status",
    "detail_status_code": "detail_status",
    "fields_compared": "compared_fields",
    "target_request_id": "target_work_request_id",
}


def _snake_case_key(key: str) -> str:
    text = key.strip().replace("-", "_")
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", text)
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", text)
    return re.sub(r"_+", "_", text).strip("_").lower()


def normalize_evidence_keys(value):
    """Map camelCase evidence keys to the lane's snake_case contract."""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            normalized = _snake_case_key(str(key))
            normalized = _EVIDENCE_KEY_ALIASES.get(normalized, normalized)
            out[normalized] = normalize_evidence_keys(item)
        return out
    if isinstance(value, list):
        return [normalize_evidence_keys(item) for item in value]
    return value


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
    parser = argparse.ArgumentParser(description="Record a WorkRequest typed outcome")
    parser.add_argument("--request-id", required=True, help="WorkRequest uuid")
    parser.add_argument("--claim-id", required=True, help="claim uuid")
    parser.add_argument(
        "--outcome-type",
        required=True,
        help="typed outcome, e.g. completed, blocked, failed",
    )
    parser.add_argument("--summary", required=True, help="short result summary")
    parser.add_argument(
        "--evidence-json",
        default="{}",
        help="JSON object with evidence (default: {})",
    )
    parser.add_argument("--suggested-role", default=None, help="optional next role")
    parser.add_argument(
        "--job-id",
        default=os.environ.get("HARNESS_JOB_ID"),
        help="harness job id (default: HARNESS_JOB_ID)",
    )
    parser.add_argument(
        "--role",
        default=os.environ.get("HARNESS_ROLE"),
        help="role that ran the job (default: HARNESS_ROLE)",
    )
    parser.add_argument(
        "--nebula-url",
        default=DEFAULT_NEBULA_URL,
        help="nebula-srv base URL (default: NEBULA_URL or http://localhost:3101)",
    )
    parser.add_argument("--timeout", type=float, default=15.0, help="HTTP timeout seconds")
    args = parser.parse_args(argv)

    if not args.job_id:
        print("error: --job-id is required (or set HARNESS_JOB_ID)", file=sys.stderr)
        return 2
    if not args.role:
        print("error: --role is required (or set HARNESS_ROLE)", file=sys.stderr)
        return 2

    try:
        evidence = json.loads(args.evidence_json)
    except json.JSONDecodeError as exc:
        print(f"error: --evidence-json is not valid JSON: {exc}", file=sys.stderr)
        return 2
    if not isinstance(evidence, dict):
        print("error: --evidence-json must be a JSON object", file=sys.stderr)
        return 2

    payload = {
        "claim_id": args.claim_id,
        "harness_job_id": args.job_id,
        "role": args.role,
        "outcome_type": args.outcome_type,
        "summary": args.summary,
        "evidence": normalize_evidence_keys(evidence),
        "suggested_role": args.suggested_role,
    }
    url = args.nebula_url.rstrip("/") + f"/api/work-requests/{args.request_id}/outcome"

    try:
        status, body = _post_json(url, payload, args.timeout)
    except Exception as exc:  # noqa: BLE001 — report a clean CLI failure
        print(f"error: could not reach nebula-srv: {exc}", file=sys.stderr)
        return 1

    if 200 <= status < 300:
        print(json.dumps(body, sort_keys=True))
        return 0

    print(
        f"error: outcome rejected (HTTP {status}): "
        f"{body.get('code') or body.get('error') or body}",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
