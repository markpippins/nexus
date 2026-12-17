#!/usr/bin/env python3
"""Canary diff for python/peb-kernel :8098 vs moleculer twin :4113.

Reads + boundary validation negatives ONLY. Every write route is exercised
exclusively with malformed/absent-field negatives that reject before any DB
or state work (no peb.transactions / peb.capabilities rows are created or
mutated). GET /api/v1/peb/state/hash and /api/v1/peb/capabilities read the
same live database as the incumbent, so bodies are byte-identical unless a
row changes between the two fetches (negligible for the canary window).

Probe bodies avoid accepted transactions and capability registrations: the
incumbent is the single-writer postgres kernel and the canary must not mutate
shared state.
"""
import json
import os
import sys
import urllib.error
import urllib.request

A = os.environ.get("CANARY_BASE", "http://localhost:8098").rstrip("/")
B = os.environ.get("TWIN_BASE", "http://localhost:4113").rstrip("/")

CASES = [
    ("GET", "/actuator/health", None, None),
    ("GET", "/api/v1/peb/state/hash", None, None),
    ("GET", "/api/v1/peb/capabilities", None, None),
    # Malformed admission bodies — reject at the FastAPI/controller boundary
    # before any DB work:
    ("POST", "/api/v1/peb/transaction", None, "{}"),
    ("POST", "/api/v1/peb/transaction", None, "null"),
    ("POST", "/api/v1/peb/transaction", None, "[]"),
    ("POST", "/api/v1/peb/transaction", None, '"str"'),
    (
        "POST",
        "/api/v1/peb/transaction",
        None,
        json.dumps({"idempotencyKey": "x", "entityId": "", "toolName": "peb_validate_transition", "input": {}}),
    ),
    (
        "POST",
        "/api/v1/peb/transaction",
        None,
        json.dumps({"idempotencyKey": "   ", "entityId": "e", "toolName": "peb_validate_transition", "input": {}}),
    ),
    (
        "POST",
        "/api/v1/peb/transaction",
        None,
        json.dumps({"idempotencyKey": "x", "entityId": "e", "toolName": "peb_validate_transition", "input": None}),
    ),
    # Capability validation negatives — no insert is attempted:
    ("POST", "/api/v1/peb/capabilities", None, None),
    ("POST", "/api/v1/peb/capabilities", None, "{}"),
    ("POST", "/api/v1/peb/capabilities", None, "null"),
    ("POST", "/api/v1/peb/capabilities", None, "[]"),
    ("POST", "/api/v1/peb/capabilities", None, json.dumps({"capability": "x"})),
    ("POST", "/api/v1/peb/capabilities", None, json.dumps({"entityId": "e"})),
    ("POST", "/api/v1/peb/capabilities", None, json.dumps({"capability": "x", "entityId": "e", "expiresAt": "nope"})),
    # Routing fallbacks:
    ("GET", "/nope", None, None),
    ("POST", "/actuator/health", None, None),
]


def fetch(base, method, path, body):
    data = None
    headers = {}
    if body is not None:
        data = body.encode("utf-8")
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
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return f"{path}: list lengths {len(left)} vs {len(right)}"
        for index, (litem, ritem) in enumerate(zip(left, right)):
            found = first_diff(litem, ritem, f"{path}[{index}]")
            if found:
                return found
        return None
    return None if left == right else f"{path}: A={left!r} B={right!r}"


def main():
    differences = 0
    total = 0
    for method, path, body, raw in CASES:
        total += 1
        astatus, aheaders, abody = fetch(A, method, path, raw)
        bstatus, bheaders, bbody = fetch(B, method, path, raw)
        anorm = normalize(astatus, abody)
        bnorm = normalize(bstatus, bbody)
        atype = content_type(aheaders)
        btype = content_type(bheaders)
        adiff = None
        try:
            adiff = first_diff(json.loads(abody), json.loads(bbody))
        except Exception:
            adiff = None if abody == bbody else f"raw bodies differ: {abody[:200]!r} vs {bbody[:200]!r}"
        if astatus != bstatus or anorm[1] != bnorm[1] or atype != btype or adiff:
            differences += 1
            print(f"DIFF {method} {path} body={raw}")
            if astatus != bstatus:
                print(f"  status: A={astatus} B={bstatus}")
            if atype != btype:
                print(f"  content-type: A={atype} B={btype}")
            if anorm[1] != bnorm[1] or adiff:
                print(f"  A: {abody[:400]!r}")
                print(f"  B: {bbody[:400]!r}")
            if adiff:
                print(f"  field diff: {adiff}")
        else:
            print(f"OK   {method} {path} [{astatus}]")
    print(f"\n{total - differences}/{total} cases byte-identical (after normalization)")
    return 1 if differences else 0


if __name__ == "__main__":
    sys.exit(main())
