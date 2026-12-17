#!/usr/bin/env python3
"""Measure twin vs incumbent HTTP latency (and optional process RSS).

Use to compare a running canary twin with its live incumbent before making a
cutover case. GET requests only by default; each path is sampled sequentially
on both sides with a warmup. Emits markdown and/or JSON.

Usage:
    python3 moleculer/tools/benchmark_twin.py \
        --incumbent http://localhost:8098 --twin http://localhost:4113 \
        --path /actuator/health --path /api/v1/peb/capabilities \
        --requests 30 --warmup 5 --label peb-kernel
    python3 moleculer/tools/benchmark_twin.py ... --json --report /tmp/bench.json
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def one_request(base: str, method: str, path: str, body: bytes | None, timeout: float) -> tuple[int | None, float, str | None]:
    url = base.rstrip("/") + path
    req = urllib.request.Request(url, data=body, method=method.upper())
    if body is not None:
        req.add_header("Content-Type", "application/json")
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
            status = resp.status
        error = None
    except urllib.error.HTTPError as exc:
        exc.read()
        status = exc.code
        error = None
    except Exception as exc:  # noqa: BLE001
        status = None
        error = f"{type(exc).__name__}: {exc}"
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return status, elapsed_ms, error


def summarize(samples: list[float], statuses: list[int | None], errors: list[str | None]) -> dict[str, Any]:
    ok = len(samples) > 0 and not any(errors) and all(s is not None for s in statuses)
    return {
        "requests": len(samples),
        "ok": ok,
        "statuses": sorted({str(s) for s in statuses}),
        "errors": [e for e in errors if e],
        "mean_ms": round(statistics.mean(samples), 3) if samples else 0.0,
        "p50_ms": round(percentile(samples, 50), 3) if samples else 0.0,
        "p95_ms": round(percentile(samples, 95), 3) if samples else 0.0,
        "min_ms": round(min(samples), 3) if samples else 0.0,
        "max_ms": round(max(samples), 3) if samples else 0.0,
    }


def measure(base: str, method: str, path: str, requests: int, warmup: int, timeout: float, body: Any = None) -> dict[str, Any]:
    encoded = json.dumps(body).encode("utf-8") if body is not None else None
    for _ in range(max(0, warmup)):
        one_request(base, method, path, encoded, timeout)
    samples, statuses, errors = [], [], []
    for _ in range(max(1, requests)):
        status, ms, error = one_request(base, method, path, encoded, timeout)
        samples.append(ms)
        statuses.append(status)
        errors.append(error)
    summary = summarize(samples, statuses, errors)
    summary["method"] = method.upper()
    summary["path"] = path
    return summary


def read_rss_kb(pid: int | None) -> int | None:
    if not pid:
        return None
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        return None
    return None


def compare(
    incumbent_base: str,
    twin_base: str,
    cases: list[dict[str, str]],
    requests: int = 30,
    warmup: int = 5,
    timeout: float = 10.0,
) -> dict[str, Any]:
    rows = []
    for case in cases:
        method = case.get("method", "GET")
        path = case["path"]
        inc = measure(incumbent_base, method, path, requests, warmup, timeout)
        twin = measure(twin_base, method, path, requests, warmup, timeout)
        delta_p50 = None
        if inc["p50_ms"] > 0:
            delta_p50 = round((twin["p50_ms"] - inc["p50_ms"]) / inc["p50_ms"] * 100.0, 1)
        status_parity = inc["statuses"] == twin["statuses"]
        rows.append(
            {
                "method": method.upper(),
                "path": path,
                "incumbent": inc,
                "twin": twin,
                "deltaP50Pct": delta_p50,
                "statusParity": status_parity,
                "ok": bool(inc["ok"] and twin["ok"] and status_parity),
            }
        )
    return {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "result": rows,
        "ok": bool(rows) and all(r["ok"] for r in rows),
    }


def render_markdown(report: dict[str, Any], label: str | None = None) -> str:
    lines = [
        f"### Twin vs incumbent benchmark — {label or 'run'} ({report['generatedAt']})",
        "",
        "| case | incumbent p50 ms | twin p50 ms | delta p50 | incumbent p95 ms | twin p95 ms | status parity |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for row in report["result"]:
        inc, twin = row["incumbent"], row["twin"]
        delta = "n/a" if row["deltaP50Pct"] is None else f"{row['deltaP50Pct']:+.1f}%"
        lines.append(
            f"| `{row['method']} {row['path']}` | {inc['p50_ms']:.2f} | {twin['p50_ms']:.2f} | {delta} "
            f"| {inc['p95_ms']:.2f} | {twin['p95_ms']:.2f} | {'yes' if row['statusParity'] else 'NO'} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--incumbent", required=True, help="incumbent base URL")
    parser.add_argument("--twin", required=True, help="twin base URL")
    parser.add_argument("--path", action="append", required=True, help="request path (repeatable)")
    parser.add_argument("--method", default="GET", help="HTTP method (default GET)")
    parser.add_argument("--requests", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--label", default=None)
    parser.add_argument("--incumbent-pid", type=int, default=None)
    parser.add_argument("--twin-pid", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--report", default=None)
    args = parser.parse_args(argv)

    inc_rss_before = read_rss_kb(args.incumbent_pid)
    twin_rss_before = read_rss_kb(args.twin_pid)
    cases = [{"method": args.method, "path": p} for p in args.path]
    report = compare(
        args.incumbent,
        args.twin,
        cases,
        requests=args.requests,
        warmup=args.warmup,
        timeout=args.timeout,
    )
    report["label"] = args.label
    report["rssKb"] = {
        "incumbentBefore": inc_rss_before,
        "incumbentAfter": read_rss_kb(args.incumbent_pid),
        "twinBefore": twin_rss_before,
        "twinAfter": read_rss_kb(args.twin_pid),
    }
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, indent=2) + "\n")
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_markdown(report, args.label), end="")
        if any(v is not None for v in report["rssKb"].values()):
            print(json.dumps(report["rssKb"], indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
