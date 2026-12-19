#!/usr/bin/env python3
"""Shared canary harness for every moleculer twin app.

Replaces one-off shell calls with one runner that discovers twin apps from
moleculer/ports.yaml, runs each app's own canary script (tools/canary-run.sh
if present, else tools/canary-diff.py with CANARY_BASE/TWIN_BASE), captures
exit code and output, and writes a JSON report. The per-app scripts remain the
source of the probe cases; this harness owns orchestration and evidence.

Usage:
    python3 moleculer/tools/canary_harness.py --list
    python3 moleculer/tools/canary_harness.py --app peb-kernel --dry-run
    python3 moleculer/tools/canary_harness.py --app peb-kernel --app shrapnel
    python3 moleculer/tools/canary_harness.py --all --report /tmp/canary-report.json

Exit codes: 0 all selected canaries passed; 1 one or more failed; 2 usage or
unknown app.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT_DEFAULT = Path(__file__).resolve().parent.parent.parent


def parse_ports_yaml(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_canary = False
    for raw in text.splitlines():
        if re.match(r"^canary:\s*$", raw):
            in_canary = True
            continue
        if re.match(r"^[A-Za-z_][\w-]*:\s*$", raw):
            in_canary = False
            continue
        if not in_canary:
            continue
        m = re.match(r"^\s*-\s+port:\s*(\d+)\s*$", raw)
        if m:
            if current:
                rows.append(current)
            current = {"port": int(m.group(1))}
            continue
        if current is None:
            continue
        m = re.match(r"^\s+([a-z_]+):\s*(.*?)\s*$", raw)
        if m and m.group(1) in {"name", "incumbent", "incumbent_port"}:
            val = m.group(2).strip()
            if val.startswith('"') and val.endswith('"'):
                val = val[1:-1]
            if m.group(1) == "incumbent_port":
                try:
                    current[m.group(1)] = int(val)
                except ValueError:
                    current[m.group(1)] = None
            else:
                current[m.group(1)] = val
    if current:
        rows.append(current)
    return rows


def find_apps(root: Path) -> list[dict[str, Any]]:
    """Return canary apps with runner info, ordered by port."""
    moleculer_dir = root / "moleculer"
    ports_file = moleculer_dir / "ports.yaml"
    rows = parse_ports_yaml(ports_file.read_text()) if ports_file.is_file() else []
    by_name = {r.get("name"): r for r in rows if r.get("name")}
    apps: list[dict[str, Any]] = []
    for app_dir in sorted(p for p in moleculer_dir.iterdir() if p.is_dir()):
        if not (app_dir / "package.json").is_file():
            continue
        name = app_dir.name
        row = by_name.get(name, {})
        runner = app_dir / "tools" / "canary-run.sh"
        differ = app_dir / "tools" / "canary-diff.py"
        if runner.is_file():
            command = ["bash", str(runner)]
        elif differ.is_file() and row.get("incumbent_port"):
            command = [sys.executable, str(differ)]
        else:
            command = None
        apps.append(
            {
                "name": name,
                "dir": str(app_dir),
                "port": row.get("port"),
                "incumbent": row.get("incumbent"),
                "incumbent_port": row.get("incumbent_port"),
                "has_runner": runner.is_file(),
                "has_diff": differ.is_file(),
                "diff_path": str(differ) if differ.is_file() else None,
                "command": command,
            }
        )
    return apps


def default_hosts() -> tuple[str, str]:
    """Incumbent/twin hosts for machine-surface parity (env-overridable)."""
    return (
        os.environ.get("CANARY_HOST", "localhost").strip() or "localhost",
        os.environ.get("TWIN_HOST", "localhost").strip() or "localhost",
    )


def app_env(
    app: dict[str, Any],
    extra_env: dict[str, str] | None = None,
    incumbent_host: str | None = None,
    twin_host: str | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    default_incumbent_host, default_twin_host = default_hosts()
    incumbent_host = incumbent_host or env.get("CANARY_HOST", default_incumbent_host)
    twin_host = twin_host or env.get("TWIN_HOST", default_twin_host)
    if app.get("port"):
        env.setdefault("SERVICE_PORT", str(app["port"]))
    if app.get("incumbent_port"):
        incumbent = f"http://{incumbent_host}:{app['incumbent_port']}"
        env.setdefault("CANARY_BASE", incumbent)
        env.setdefault("DRAFT_URL", incumbent)
    if app.get("port"):
        env.setdefault("TWIN_BASE", f"http://{twin_host}:{app['port']}")
    env.setdefault("CANARY_HOST", incumbent_host)
    env.setdefault("TWIN_HOST", twin_host)
    if twin_host not in {"localhost", "127.0.0.1", "::1"}:
        env.setdefault("CANARY_REMOTE", "1")
    if extra_env:
        env.update(extra_env)
    return env


def run_app(
    app: dict[str, Any],
    timeout: int = 300,
    extra_env: dict[str, str] | None = None,
    incumbent_host: str | None = None,
    twin_host: str | None = None,
) -> dict[str, Any]:
    env = app_env(app, extra_env, incumbent_host=incumbent_host, twin_host=twin_host)
    command = app["command"]
    # Remote machine-surface parity: do not boot a local twin; call the diff tool
    # straight against TWIN_BASE on the twin host.
    if command and env.get("CANARY_REMOTE") == "1" and app.get("diff_path"):
        command = [sys.executable, app["diff_path"]]
    if not command:
        return {
            "name": app["name"],
            "ok": False,
            "exit_code": None,
            "duration_ms": 0,
            "error": "no canary-run.sh and no canary-diff.py with incumbent_port",
            "output_tail": "",
        }
    started = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            cwd=app["dir"],
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        code = proc.returncode
        output = (proc.stdout or "") + (proc.stderr or "")
        error = None
    except subprocess.TimeoutExpired as exc:
        code = 124
        out = exc.stdout or ""
        err = exc.stderr or ""
        output = (out if isinstance(out, str) else out.decode("utf-8", "replace")) + (
            err if isinstance(err, str) else err.decode("utf-8", "replace")
        )
        error = f"timeout after {timeout}s"
    duration_ms = int((time.monotonic() - started) * 1000)
    tail = output[-2000:]
    return {
        "name": app["name"],
        "ok": code == 0 and error is None,
        "exit_code": code,
        "duration_ms": duration_ms,
        "error": error,
        "output_tail": tail,
    }


def select_apps(apps: list[dict[str, Any]], names: list[str] | None, run_all: bool) -> tuple[list[dict[str, Any]], list[str]]:
    if run_all:
        return [a for a in apps if a.get("command")], []
    if not names:
        return [], []
    wanted = [n.strip() for item in names for n in item.split(",") if n.strip()]
    by_name = {a["name"]: a for a in apps}
    unknown = [n for n in wanted if n not in by_name]
    selected = [by_name[n] for n in wanted if n in by_name]
    return selected, unknown


def run_selected(
    root: Path,
    names: list[str] | None,
    run_all: bool,
    timeout: int = 300,
    extra_env: dict[str, str] | None = None,
    incumbent_host: str | None = None,
    twin_host: str | None = None,
) -> tuple[dict[str, Any], int]:
    apps = find_apps(root)
    selected, unknown = select_apps(apps, names, run_all)
    if unknown:
        report = {"generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "error": f"unknown app(s): {', '.join(unknown)}"}
        return report, 2
    results = [
        run_app(app, timeout=timeout, extra_env=extra_env,
                incumbent_host=incumbent_host, twin_host=twin_host)
        for app in selected
    ]
    passed = sum(1 for r in results if r["ok"])
    report = {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "root": str(root),
        "selected": [a["name"] for a in selected],
        "total": len(results),
        "passed": passed,
        "failed": len(results) - passed,
        "results": results,
    }
    return report, (0 if results and passed == len(results) else 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", default=str(ROOT_DEFAULT), help="repo root (default: worktree root)")
    parser.add_argument("--list", action="store_true", help="list discovered apps and canary commands")
    parser.add_argument("--app", action="append", default=None, help="app name to run (repeatable or comma list)")
    parser.add_argument("--all", action="store_true", help="run every runnable app")
    parser.add_argument("--dry-run", action="store_true", help="print planned commands without running")
    parser.add_argument("--timeout", type=int, default=300, help="per-app timeout seconds (default 300)")
    parser.add_argument("--report", default=None, help="write JSON report to this path")
    parser.add_argument("--incumbent-host", default=None,
                        help="incumbent host (default: $CANARY_HOST or localhost)")
    parser.add_argument("--twin-host", default=None,
                        help="twin host (default: $TWIN_HOST or localhost)")
    parser.add_argument("--json", action="store_true", help="print the JSON report")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    apps = find_apps(root)
    if args.list:
        for a in apps:
            cmd = " ".join(a["command"]) if a["command"] else "-"
            print(f"{a['name']:14} port={a['port']} incumbent={a['incumbent_port']} cmd={cmd}")
        return 0

    selected, unknown = select_apps(apps, args.app, args.all)
    if unknown:
        print(f"unknown app(s): {', '.join(unknown)}", file=sys.stderr)
        return 2
    if not selected:
        print("no app selected — use --all or --app <name>", file=sys.stderr)
        return 2
    if args.dry_run:
        plan = [
            {"name": a["name"], "command": a["command"], "cwd": a["dir"]}
            for a in selected
        ]
        print(json.dumps({"dryRun": True, "apps": plan}, indent=2))
        return 0

    report, code = run_selected(
        root, args.app, args.all, timeout=args.timeout,
        incumbent_host=args.incumbent_host, twin_host=args.twin_host,
    )
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, indent=2) + "\n")
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for r in report.get("results", []):
            status = "PASS" if r["ok"] else "FAIL"
            print(f"{status} {r['name']} exit={r['exit_code']} {r['duration_ms']}ms")
            if not r["ok"] and r.get("output_tail"):
                print(r["output_tail"][-600:])
        print(f"canary harness: {report.get('passed', 0)}/{report.get('total', 0)} passed")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
