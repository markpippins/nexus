#!/usr/bin/env python3
"""Canary diff for shrapnel-srv :3118 vs moleculer twin :4119.

Reads + validation negatives ONLY. Write routes (POST/DELETE/PUT) are
exercised exclusively with malformed/absent-id bodies that reject before any
DB mutation. No shrapnel.* rows are created or mutated.

Normalization: row timestamps are scrubbed (shared live DB; rows are stable
unless an external caller mutates between fetches). The /health `port` field
is scrubbed because the twin is bound to a different port than the incumbent
by design.
"""
import json
import os
import sys
import urllib.error
import urllib.request

A = os.environ.get("CANARY_BASE", "http://localhost:3118").rstrip("/")
B = os.environ.get("TWIN_BASE", "http://localhost:4119").rstrip("/")

CASES = [
    ("GET", "/health", None),
    ("GET", "/api/health", None),
    ("GET", "/api/field-types", None),
    ("GET", "/api/field-types/1", None),
    ("GET", "/api/field-types/99", None),
    ("GET", "/api/field-types/abc", None),
    ("GET", "/api/fields?limit=5", None),
    ("GET", "/api/fields/abc", None),
    ("GET", "/api/fields/999999999", None),
    ("GET", "/api/objects?limit=1", None),
    ("GET", "/api/objects/abc", None),
    ("GET", "/api/objects/999999999", None),
    ("GET", "/api/objects/abc/values", None),
    ("GET", "/api/objects/999999999/values", None),
    ("GET", "/api/objects/999999999/conformance", None),
    ("GET", "/api/stereotypes", None),
    ("GET", "/api/stereotypes/__no_such_stereotype__/chain", None),
    ("GET", "/api/stereotypes/__no_such_stereotype__/contract", None),
    ("GET", "/api/sheets?limit=2", None),
    ("GET", "/api/sheets/999999", None),
    ("GET", "/api/sheets/abc", None),
    ("POST", "/api/stereotypes/revisions", {}),
    ("POST", "/api/fields", {}),
    ("DELETE", "/api/objects/abc", None),
    ("GET", "/api/definitely/not/a/route", None),
    ("GET", "/definitely/not/a/route", None),
]

TS_FIELDS = {
    "created_at", "updated_at", "bound_at", "clock_in", "clock_out",
}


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


def scrub(value):
    if isinstance(value, dict):
        return {
            k: ("<ts>" if k in TS_FIELDS and isinstance(v, str) else scrub(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub(item) for item in value]
    return value


def normalize(path, status, body):
    try:
        parsed = json.loads(body)
    except Exception:
        return status, body
    if path == "/health" and isinstance(parsed, dict):
        parsed = {k: ("<port>" if k == "port" else v) for k, v in parsed.items()}
    return status, json.dumps(scrub(parsed), sort_keys=True).encode()


def content_type(headers):
    return headers.get("Content-Type") or headers.get("content-type")


def main():
    differences = 0
    total = 0
    for method, path, body in CASES:
        total += 1
        astatus, aheaders, abody = fetch(A, method, path, body)
        bstatus, bheaders, bbody = fetch(B, method, path, body)
        anorm = normalize(path, astatus, abody)
        bnorm = normalize(path, bstatus, bbody)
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
