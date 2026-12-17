#!/usr/bin/env python3
"""Canary diff for python/timeclock :3600 vs moleculer twin :4112.

Reads + validation negatives ONLY. No writes that mutate
tackle.agent_timeclock: POST probes use malformed bodies or unknown roles so
they reject before any INSERT/UPDATE. /stats values are live and may change
between the two fetches (concurrent agents), so numeric values are normalized
to their type; structure and key sets are compared exactly.
"""
import json
import os
import sys
import urllib.error
import urllib.request

A = os.environ.get("CANARY_BASE", "http://localhost:3600").rstrip("/")
B = os.environ.get("TWIN_BASE", "http://localhost:4112").rstrip("/")

CASES = [
    ("GET", "/healthz", None),
    ("GET", "/", None),
    ("GET", "/active?role=__canary_no_such_role__", None),
    ("GET", "/log?role=__canary_no_such_role__&limit=2", None),
    ("GET", "/stats", None),
    # validation / boundary negatives (no DB mutation):
    ("GET", "/log?limit=abc", None),
    ("GET", "/log?limit=1.5", None),
    ("GET", "/nope", None),
    ("POST", "/active", None),
    ("GET", "/timeout-cleanup", None),
    ("POST", "/clock-in", {}),
    ("POST", "/clock-in", {"role": "x"}),
    ("POST", "/clock-in", {"role": 123, "model": None}),
    ("POST", "/clock-in", {"role": "x", "model": "m", "metadata": []}),
    ("POST", "/clock-out", {}),
    ("POST", "/clock-out", {"role": "__canary_no_such_role__"}),
    ("POST", "/clock-out", {
        "role": "__canary_no_such_role__", "model": "m", "session_id": "s",
    }),
    ("POST", "/heartbeat", {}),
    ("POST", "/heartbeat", {"role": "__canary_no_such_role__"}),
    ("POST", "/timeout-cleanup?timeout_minutes=abc", None),
]


def fetch(base, method, path, body):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.status, dict(response.headers), response.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def scrub_numbers(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return "<num>"
    if isinstance(value, dict):
        return {k: scrub_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_numbers(v) for v in value]
    return value


def normalize(path, status, body):
    try:
        parsed = json.loads(body)
    except Exception:
        return status, body
    if path.split("?")[0] == "/stats":
        parsed = scrub_numbers(parsed)
    return status, json.dumps(parsed, sort_keys=True).encode()


def media_type(headers):
    raw = headers.get("Content-Type") or headers.get("content-type") or ""
    return raw.split(";")[0].strip().lower()


def first_diff(left, right, path="$"):
    if isinstance(left, dict) and isinstance(right, dict):
        for key in left:
            if key not in right:
                return f"{path}.{key}: A={left[key]!r} B=<missing>"
            found = first_diff(left[key], right[key], f"{path}.{key}")
            if found:
                return found
        for key in right:
            if key not in left:
                return f"{path}.{key}: A=<missing> B={right[key]!r}"
        return None
    if isinstance(left, dict) or isinstance(right, dict):
        return f"{path}: A={left!r} B={right!r}"
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return f"{path}: list lengths {len(left)} vs {len(right)}"
        for index, (litem, ritem) in enumerate(zip(left, right)):
            found = first_diff(litem, ritem, f"{path}[{index}]")
            if found:
                return found
        return None
    if isinstance(left, list) or isinstance(right, list):
        return f"{path}: A={left!r} B={right!r}"
    return None if left == right else f"{path}: A={left!r} B={right!r}"


def main():
    differences = 0
    total = 0
    for method, path, body in CASES:
        total += 1
        astatus, aheaders, abody = fetch(A, method, path, body)
        bstatus, bheaders, bbody = fetch(B, method, path, body)
        anorm = normalize(path, astatus, abody)
        bnorm = normalize(path, bstatus, bbody)
        atype = media_type(aheaders)
        btype = media_type(bheaders)
        diff = first_diff(anorm[1], bnorm[1])
        if anorm[0] != bnorm[0] or anorm[1] != bnorm[1] or atype != btype:
            differences += 1
            print(f"DIFF {method} {path}")
            print(f"  A[{astatus}/{atype}]: {abody[:400]!r}")
            print(f"  B[{bstatus}/{btype}]: {bbody[:400]!r}")
            if diff:
                print(f"  first: {diff}")
        else:
            print(f"OK   {method} {path} [{astatus}]")
    print(f"\n{total - differences}/{total} cases identical (after normalization)")
    return 1 if differences else 0


if __name__ == "__main__":
    sys.exit(main())
