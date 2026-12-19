#!/usr/bin/env python3
"""Canary diff for lilac-srv :3172 vs moleculer twin :4172.

Reads + validation negatives ONLY. The four mutations (receipts, tickets,
ticket transitions, fanouts) are probed exclusively with bodies that miss
required fields or supply an incomplete/ambiguous provenance envelope — both
refuse before any SQL runs. No resolution.* rows are created or mutated.
"""
import json
import os
import sys
import urllib.error
import urllib.request

A = os.environ.get("CANARY_BASE", "http://localhost:3172").rstrip("/")
B = os.environ.get("TWIN_BASE", "http://localhost:4172").rstrip("/")

BAD_ENV = {
    "source_implementation": "canary",
    "runtime_route": "POST /v1/tickets",  # deliberately wrong for /v1/receipts
    "contract_version": 1,
    "source_identity": "canary-identity",
    "idempotency_key": "canary-idem-0001",
}

CASES = [
    ("GET", "/health", None),
    ("GET", "/v1/meta", None),
    ("GET", "/v1/parity", None),
    ("GET", "/v1/tickets/__no_such_ticket__/timeline", None),
    # Write-route validation negatives (no SQL):
    ("POST", "/v1/receipts", {}),
    ("POST", "/v1/tickets", {}),
    ("POST", "/v1/fanouts", {}),
    ("POST", "/v1/tickets/__no_such_ticket__/transitions", {}),
    (
        "POST",
        "/v1/receipts",
        {
            "producer_id": "canary",
            "kind": "canary",
            "source_system": "canary",
            "source_receipt_id": "canary-1",
            "payload": {"probe": True},
        },  # no provenance envelope → 422 PROVENANCE_MISSING
    ),
    (
        "POST",
        "/v1/receipts",
        {
            "provenance": BAD_ENV,
            "producer_id": "canary",
            "kind": "canary",
            "source_system": "canary",
            "source_receipt_id": "canary-2",
            "payload": {"probe": True},
        },  # wrong runtime_route → 422 PROVENANCE_AMBIGUOUS
    ),
    (
        "POST",
        "/v1/tickets",
        {
            "provenance": {**BAD_ENV, "runtime_route": "POST /v1/tickets", "contract_version": 2},
            "workflow_ref": "canary",
            "role": "canary",
            "position": 1,
        },  # unsupported contract_version → 422
    ),
]


def fetch(base, method, path, body):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def normalize(status, body):
    try:
        parsed = json.loads(body)
    except Exception:
        return status, body
    return status, json.dumps(parsed, sort_keys=True).encode()


def content_type(headers):
    return headers.get("Content-Type") or headers.get("content-type")


def main():
    differences = 0
    total = 0
    for method, path, body in CASES:
        total += 1
        astatus, aheaders, abody = fetch(A, method, path, body)
        bstatus, bheaders, bbody = fetch(B, method, path, body)
        anorm = normalize(astatus, abody)
        bnorm = normalize(bstatus, bbody)
        atype = content_type(aheaders)
        btype = content_type(bheaders)
        if anorm != bnorm or atype != btype:
            differences += 1
            print(f"DIFF {method} {path}")
            print(f"  A[{astatus}/{atype}]: {abody[:400]!r}")
            print(f"  B[{bstatus}/{btype}]: {bbody[:400]!r}")
        else:
            print(f"OK   {method} {path} [{astatus}]")
    print(f"\n{total - differences}/{total} cases byte-identical (after normalization)")
    return 1 if differences else 0


if __name__ == "__main__":
    sys.exit(main())
