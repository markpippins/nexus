#!/usr/bin/env python3
"""Reconcile `nebula.blueprints_history.blueprint_status` from the receipt stream.

Plan 8261676. `blueprint_status` is a denormalized cache; the lifecycle truth is
`resolution.receipt`. V223 installs the read surface and the only supported
writer:

  * `nebula.v_plan_status_live`      — open blueprint + latest plan receipt,
                                       matching both receipt key shapes
  * `nebula.v_plan_status_drift`     — cached status != receipt-derived status
  * `nebula.fn_blueprint_set_status` — close + insert a new bitemporal version

This job compares the two surfaces and, with `--apply`, calls the setter once per
drifted plan. It never updates `blueprint_status` in place and never touches the
receipt stream.

Probe receipts are not lifecycle facts. A receipt that declares
`payload.metadata.probe` true only checks that the emitter can emit; V225 makes
`nebula.v_plan_status_live` skip it, so this job never sees probe-driven drift.
The filter lives in the view, not here: one definition for every reader. Do not
add a second receipt query to this script.


Usage:
  bin/reconcile-blueprint-status.py            # same as --dry-run
  bin/reconcile-blueprint-status.py --dry-run  # report drift, write nothing
  bin/reconcile-blueprint-status.py --apply    # write through the setter

Connection: `--dsn` (a libpq conninfo string or URI), else `CONDUIT_PG_DSN`,
`NEXUS_PG_DSN`, or the usual PGHOST/PGPORT/PGUSER/PGDATABASE variables. The
password is never read from or written to this file.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass

PSQL_TIMEOUT = 60


@dataclass(frozen=True)
class Drift:
    plan_number: str
    cached_status: str
    receipt_status: str
    receipt_kind: str
    receipt_at: str


def psql_base(dsn: str | None) -> list[str]:
    cmd = ["psql", "-w", "-v", "ON_ERROR_STOP=1"]
    if dsn:
        cmd.append(dsn)
    return cmd


def run_psql(cmd: list[str], sql: str, variables: dict[str, str] | None = None) -> str:
    full = list(cmd)
    for key, value in (variables or {}).items():
        full += ["-v", f"{key}={value}"]
    env = dict(os.environ)
    env.setdefault("PGCONNECT_TIMEOUT", "10")
    # The statement goes in on stdin rather than via `-c`: psql performs
    # `:'var'` interpolation only for input it reads as a script. With `-c`
    # the placeholders reach the server verbatim and every setter call fails
    # on syntax, which made --apply a silent 0/11 no-op.
    result = subprocess.run(
        full + ["-A", "-t", "-F", "\t"],
        input=sql,
        capture_output=True,
        text=True,
        env=env,
        timeout=PSQL_TIMEOUT,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip()[:800] or "psql failed")
    return result.stdout.strip()


def read_drift(cmd: list[str]) -> list[Drift]:
    rows = run_psql(
        cmd,
        """
        SELECT plan_number,
               cached_status,
               receipt_status,
               receipt_kind,
               to_char(receipt_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
          FROM nebula.v_plan_status_drift
         WHERE plan_number IS NOT NULL
         ORDER BY plan_number
        """,
    )
    drift: list[Drift] = []
    for line in rows.splitlines():
        if not line.strip():
            continue
        plan_number, cached, derived, kind, at = line.split("\t")
        drift.append(Drift(plan_number, cached, derived, kind, at))
    return drift


def apply_one(cmd: list[str], item: Drift) -> str:
    reason = f"receipt {item.receipt_kind} at {item.receipt_at}"
    return run_psql(
        cmd,
        "SELECT nebula.fn_blueprint_set_status(:'plan', :'status', :'reason');",
        {"plan": item.plan_number, "status": item.receipt_status, "reason": reason},
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="report drift only (default)")
    mode.add_argument("--apply", action="store_true", help="write through fn_blueprint_set_status")
    parser.add_argument(
        "--dsn",
        default=os.environ.get("CONDUIT_PG_DSN")
        or os.environ.get("NEXUS_PG_DSN")
        or os.environ.get("PG_DSN"),
        help="libpq conninfo string or URI (default: CONDUIT_PG_DSN / NEXUS_PG_DSN)",
    )
    parser.add_argument("--limit", type=int, default=0, help="maximum plans to apply (0 = all)")
    args = parser.parse_args()

    cmd = psql_base(args.dsn)
    try:
        drift = read_drift(cmd)
    except Exception as exc:  # noqa: BLE001 - one clear failure line for the journal
        print(f"reconcile-blueprint-status: cannot read drift: {exc}", file=sys.stderr)
        return 1

    print(f"v_plan_status_drift: {len(drift)} row(s)")
    for item in drift:
        print(
            f"DRIFT {item.plan_number} cached={item.cached_status} "
            f"receipt={item.receipt_status} ({item.receipt_kind} @ {item.receipt_at})"
        )

    if not args.apply:
        print("DRY RUN — no writes")
        return 0

    targets = drift[: args.limit] if args.limit > 0 else drift
    failures = 0
    for item in targets:
        try:
            apply_one(cmd, item)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"FAILED {item.plan_number}: {exc}", file=sys.stderr)

    print(f"applied {len(targets) - failures}/{len(targets)} status version(s)")

    try:
        remaining = read_drift(cmd)
    except Exception as exc:  # noqa: BLE001
        print(f"reconcile-blueprint-status: cannot re-read drift: {exc}", file=sys.stderr)
        return 1
    print(f"post-apply drift: {len(remaining)} row(s)")
    return 0 if failures == 0 and not remaining else 1


if __name__ == "__main__":
    raise SystemExit(main())
