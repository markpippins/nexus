#!/usr/bin/env python3
"""Spec-driven write comparison for the cutover ladder (A/B and shadow writes).

A write-cutover case is a JSON document listing write requests. For each case
the tool runs the SAME write against the incumbent (A) and the twin (B),
normalizes volatile fields (UUIDs, timestamps, configured ignore keys), and
compares status + normalized body (+ optional readback probe). Optional
cleanup requests run before/after each side so shared-database A/B cases leave
no residue.

Safety:
  * Refuses non-loopback bases unless --allow-nonlocal is passed.
  * Refuses to send requests unless --confirm is passed (or --plan only).
  * Aborts on the first mismatch unless --continue-on-mismatch is passed.

Spec shape:
{
  "incumbentBase": "http://localhost:3111",
  "twinBase": "http://localhost:4111",
  "cases": [
    {
      "name": "malformed decision",
      "method": "POST",
      "path": "/api/peb/decisions",
      "body": {"title": ""},
      "cleanup": {"method": "DELETE", "path": "/api/.../x"},
      "readback": "/api/peb/decisions/1",
      "ignoreKeys": ["createdAt"]
    }
  ]
}

Usage:
  python3 moleculer/tools/shadow_write.py --spec cases.json --plan
  python3 moleculer/tools/shadow_write.py --spec cases.json --confirm \
      --report /tmp/shadow-write-report.json
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
ISO_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


class SafetyError(Exception):
    pass


def is_loopback(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in LOOPBACK_HOSTS


def normalize(value: Any, ignore_keys: list[str] | None = None, parent: str = "$") -> Any:
    """Recursively replace volatile values so two equivalent writes compare equal."""
    ignore = {str(k) for k in (ignore_keys or [])}
    if isinstance(value, dict):
        out = {}
        for key in sorted(value):
            if key in ignore:
                continue
            out[key] = normalize(value[key], ignore_keys, f"{parent}.{key}")
        return out
    if isinstance(value, list):
        return [normalize(v, ignore_keys, f"{parent}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, str):
        if UUID_RE.match(value):
            return "<uuid>"
        if ISO_TS_RE.match(value):
            return "<timestamp>"
    return value


def first_diff(left: Any, right: Any, path: str = "$") -> str | None:
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(set(left) | set(right)):
            if key not in left:
                return f"{path}.{key}: A=<missing> B={right[key]!r}"
            if key not in right:
                return f"{path}.{key}: A={left[key]!r} B=<missing>"
            found = first_diff(left[key], right[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return f"{path}: list lengths {len(left)} vs {len(right)}"
        for i, (a, b) in enumerate(zip(left, right)):
            found = first_diff(a, b, f"{path}[{i}]")
            if found:
                return found
        return None
    return None if left == right else f"{path}: A={left!r} B={right!r}"


def http_json(
    base: str,
    method: str,
    path: str,
    body: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    url = base.rstrip("/") + path
    data = None
    hdrs = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    except Exception as exc:  # noqa: BLE001 - transport failure is a case result
        return {"status": None, "body": None, "error": f"{type(exc).__name__}: {exc}"}
    text = raw.decode("utf-8", "replace")
    try:
        parsed: Any = json.loads(text) if text else None
    except json.JSONDecodeError:
        parsed = text
    return {"status": status, "body": parsed, "error": None}


def run_side(base: str, case: dict[str, Any], timeout: float) -> dict[str, Any]:
    cleanup = case.get("cleanup")
    if cleanup:
        http_json(base, cleanup.get("method", "POST"), cleanup["path"], cleanup.get("body"), timeout=timeout)
    response = http_json(
        base,
        case.get("method", "POST"),
        case["path"],
        case.get("body"),
        headers=case.get("headers"),
        timeout=timeout,
    )
    readback = None
    if case.get("readback"):
        rb = case["readback"]
        if isinstance(rb, str):
            rb = {"method": "GET", "path": rb}
        readback = http_json(base, rb.get("method", "GET"), rb["path"], rb.get("body"), timeout=timeout)
    if cleanup:
        http_json(base, cleanup.get("method", "POST"), cleanup["path"], cleanup.get("body"), timeout=timeout)
    return {"response": response, "readback": readback}


def compare_case(incumbent_base: str, twin_base: str, case: dict[str, Any], timeout: float) -> dict[str, Any]:
    ignore = case.get("ignoreKeys", [])
    a = run_side(incumbent_base, case, timeout)
    b = run_side(twin_base, case, timeout)
    diff = None
    if a["response"].get("error") or b["response"].get("error"):
        diff = f"transport error: A={a['response'].get('error')} B={b['response'].get('error')}"
    else:
        diff = first_diff(
            normalize({"status": a["response"]["status"], "body": a["response"]["body"]}, ignore),
            normalize({"status": b["response"]["status"], "body": b["response"]["body"]}, ignore),
        )
        if diff is None and (a["readback"] is not None or b["readback"] is not None):
            diff = first_diff(normalize(a["readback"], ignore), normalize(b["readback"], ignore))
    return {
        "name": case.get("name") or f"{case.get('method', 'POST')} {case.get('path')}",
        "ok": diff is None,
        "diff": diff,
        "incumbent": a,
        "twin": b,
    }


def validate_spec(spec: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(spec, dict):
        return ["spec must be a JSON object"]
    if not spec.get("incumbentBase"):
        errors.append("missing incumbentBase")
    if not spec.get("twinBase"):
        errors.append("missing twinBase")
    cases = spec.get("cases")
    if not isinstance(cases, list) or not cases:
        errors.append("cases must be a non-empty list")
        return errors
    for i, case in enumerate(cases):
        if not isinstance(case, dict):
            errors.append(f"cases[{i}] must be an object")
            continue
        if not case.get("path"):
            errors.append(f"cases[{i}] missing path")
        if not isinstance(case.get("path", ""), str) or not str(case.get("path", "")).startswith("/"):
            errors.append(f"cases[{i}].path must start with /")
    return errors


def run_spec(
    spec: dict[str, Any],
    confirm: bool = False,
    allow_nonlocal: bool = False,
    continue_on_mismatch: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    errors = validate_spec(spec)
    if errors:
        return {"ok": False, "errors": errors, "results": []}
    incumbent = spec["incumbentBase"].rstrip("/")
    twin = spec["twinBase"].rstrip("/")
    if not allow_nonlocal and not (is_loopback(incumbent) and is_loopback(twin)):
        raise SafetyError("refusing non-loopback base URL without --allow-nonlocal")
    if not confirm:
        raise SafetyError("refusing to send writes without --confirm")
    results = []
    for case in spec["cases"]:
        result = compare_case(incumbent, twin, case, timeout)
        results.append(result)
        if not result["ok"] and not continue_on_mismatch:
            break
    passed = sum(1 for r in results if r["ok"])
    return {
        "ok": bool(results) and passed == len(results) and len(results) == len(spec["cases"]),
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "incumbentBase": incumbent,
        "twinBase": twin,
        "total": len(spec["cases"]),
        "executed": len(results),
        "passed": passed,
        "results": [
            {
                "name": r["name"],
                "ok": r["ok"],
                "diff": r["diff"],
                "incumbentStatus": (r.get("incumbent") or {}).get("response", {}).get("status"),
                "twinStatus": (r.get("twin") or {}).get("response", {}).get("status"),
            }
            for r in results
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--spec", required=True, help="JSON spec file")
    parser.add_argument("--incumbent-base", default=None)
    parser.add_argument("--twin-base", default=None)
    parser.add_argument("--plan", action="store_true", help="print the plan only; send nothing")
    parser.add_argument("--confirm", action="store_true", help="required to send write requests")
    parser.add_argument("--allow-nonlocal", action="store_true")
    parser.add_argument("--continue-on-mismatch", action="store_true")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--report", default=None, help="write JSON report to this path")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        spec = json.loads(Path(args.spec).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        print(f"cannot read spec: {exc}", file=sys.stderr)
        return 2
    if args.incumbent_base:
        spec["incumbentBase"] = args.incumbent_base
    if args.twin_base:
        spec["twinBase"] = args.twin_base
    errors = validate_spec(spec)
    if errors:
        print("invalid spec: " + "; ".join(errors), file=sys.stderr)
        return 2

    if args.plan:
        plan = {
            "incumbentBase": spec["incumbentBase"],
            "twinBase": spec["twinBase"],
            "cases": [
                {
                    "name": c.get("name"),
                    "method": c.get("method", "POST"),
                    "path": c.get("path"),
                    "cleanup": c.get("cleanup"),
                    "readback": c.get("readback"),
                }
                for c in spec["cases"]
            ],
        }
        print(json.dumps(plan, indent=2))
        return 0
    try:
        report = run_spec(
            spec,
            confirm=args.confirm,
            allow_nonlocal=args.allow_nonlocal,
            continue_on_mismatch=args.continue_on_mismatch,
            timeout=args.timeout,
        )
    except SafetyError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, indent=2) + "\n")
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for r in report["results"]:
            print(f"{'PASS' if r['ok'] else 'FAIL'} {r['name']}" + (f" — {r['diff']}" if r["diff"] else ""))
        print(f"shadow write: {report['passed']}/{report['executed']} passed (of {report['total']} cases)")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
