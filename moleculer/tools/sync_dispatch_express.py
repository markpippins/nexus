#!/usr/bin/env python3
"""Sync the shared dispatch-through-Express helper into every moleculer twin.

The canonical source is moleculer/shared/dispatch.ts. Per-package builds keep
their own tsconfig rootDir, so each twin carries a copy at
services/dispatch.ts. This tool detects drift (--check) and rewrites the copies
(--write). The guard in bin/tests/test_moleculer_followup_guards.py runs
--check, so a twin cannot silently diverge from the shared helper.

Usage:
    python3 moleculer/tools/sync_dispatch_express.py --check
    python3 moleculer/tools/sync_dispatch_express.py --write
    python3 moleculer/tools/sync_dispatch_express.py --list
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CANONICAL = ROOT / "shared" / "dispatch.ts"


def twin_dispatches(moleculer_dir: Path | None = None) -> list[Path]:
    base = moleculer_dir or ROOT
    return sorted(base.glob("*/services/dispatch.ts"))


def drifted(moleculer_dir: Path | None = None) -> list[Path]:
    canonical = (Path(moleculer_dir or ROOT) / "shared" / "dispatch.ts").read_bytes()
    out = []
    for path in twin_dispatches(moleculer_dir):
        if not path.is_file() or path.read_bytes() != canonical:
            out.append(path)
    return out


def write_all(moleculer_dir: Path | None = None) -> list[Path]:
    base = Path(moleculer_dir or ROOT)
    canonical = (base / "shared" / "dispatch.ts").read_bytes()
    changed = []
    for path in twin_dispatches(base):
        if path.read_bytes() != canonical:
            path.write_bytes(canonical)
            changed.append(path)
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="report drifted twins (default)")
    mode.add_argument("--write", action="store_true", help="copy canonical to all twins")
    mode.add_argument("--list", action="store_true", help="list twins carrying dispatch.ts")
    parser.add_argument("--root", default=None, help="moleculer dir (default: repo moleculer/)")
    args = parser.parse_args(argv)
    base = Path(args.root) if args.root else ROOT
    if not (base / "shared" / "dispatch.ts").is_file():
        print(f"canonical helper missing: {base / 'shared' / 'dispatch.ts'}", file=sys.stderr)
        return 2
    if args.list:
        for path in twin_dispatches(base):
            print(path.relative_to(base.parent))
        return 0
    if args.write:
        changed = write_all(base)
        for path in changed:
            print(f"updated {path.relative_to(base.parent)}")
        print(f"{len(changed)} file(s) updated")
        return 0
    bad = drifted(base)
    for path in bad:
        print(f"drift {path.relative_to(base.parent)}", file=sys.stderr)
    if bad:
        print(
            f"{len(bad)} twin(s) differ from shared/dispatch.ts — run "
            "python3 moleculer/tools/sync_dispatch_express.py --write",
            file=sys.stderr,
        )
        return 1
    print(f"OK: {len(twin_dispatches(base))} dispatch helper copies match shared/dispatch.ts")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
