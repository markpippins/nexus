#!/usr/bin/env python3
"""Synthetic canary monitor for moleculer twins.

Runs the shared canary harness over selected twins (or all runnable twins),
appends one JSON line per sweep to a history file, and exits non-zero on any
drift or failure. Designed for a systemd timer (see
moleculer/tools/systemd/moleculer-canary-monitor.{service,timer}) or ad-hoc
checks. No writes to the repository; history goes to the configured path.

Usage:
    python3 moleculer/tools/canary_monitor.py --all --dry-run
    python3 moleculer/tools/canary_monitor.py --app peb-kernel \
        --history ~/.local/state/nexus/moleculer-canary-monitor.jsonl
    python3 moleculer/tools/canary_monitor.py --all --json

Exit codes: 0 all selected canaries passed; 1 any drift/failure; 2 usage error.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import canary_harness  # noqa: E402

ROOT_DEFAULT = Path(__file__).resolve().parent.parent.parent
DEFAULT_HISTORY = Path(
    os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))
) / "nexus" / "moleculer-canary-monitor.jsonl"


def append_history(path: Path, report: dict[str, Any], label: str | None = None) -> dict[str, Any]:
    entry = {
        "timestamp": report.get("generatedAt") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "label": label,
        "total": report.get("total", 0),
        "passed": report.get("passed", 0),
        "failed": report.get("failed", 0),
        "ok": bool(report.get("total")) and report.get("passed") == report.get("total"),
        "apps": [
            {
                "name": r["name"],
                "ok": r["ok"],
                "exitCode": r.get("exit_code"),
                "durationMs": r.get("duration_ms"),
            }
            for r in report.get("results", [])
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(ROOT_DEFAULT), help="repo root")
    parser.add_argument("--app", action="append", default=None, help="app name (repeatable or comma list)")
    parser.add_argument("--all", action="store_true", help="run every runnable twin")
    parser.add_argument("--timeout", type=int, default=300, help="per-app timeout seconds")
    parser.add_argument("--history", default=str(DEFAULT_HISTORY), help="JSONL history file")
    parser.add_argument("--label", default=None, help="label recorded with this sweep")
    parser.add_argument("--dry-run", action="store_true", help="print selection only; no run, no history write")
    parser.add_argument("--json", action="store_true", help="print machine-readable summary")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    apps = canary_harness.find_apps(root)
    selected, unknown = canary_harness.select_apps(apps, args.app, args.all)
    if unknown:
        print(f"unknown app(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    if not selected:
        print("no app selected — use --all or --app <name>", file=sys.stderr)
        return 2
    if args.dry_run:
        print(
            json.dumps(
                {
                    "dryRun": True,
                    "history": str(args.history),
                    "apps": [a["name"] for a in selected],
                },
                indent=2,
            )
        )
        return 0

    report, code = canary_harness.run_selected(root, args.app, args.all, timeout=args.timeout)
    entry = append_history(Path(args.history), report, label=args.label)
    if args.json:
        print(json.dumps(entry, indent=2))
    else:
        for r in report.get("results", []):
            print(f"{'PASS' if r['ok'] else 'FAIL'} {r['name']} exit={r['exit_code']} {r['duration_ms']}ms")
        print(
            f"canary monitor: {entry['passed']}/{entry['total']} passed; "
            f"history={args.history}"
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
