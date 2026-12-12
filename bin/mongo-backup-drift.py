#!/usr/bin/env python3
"""mongo-backup-drift.py — does the INSTALLED backup script match main?

Why this exists: config/systemd/mongo-backup.service does not run the script
from a git checkout. It runs an installed copy:

    ExecStart=%h/.local/lib/nexus/mongo-backup/mongo-backup.sh

bin/install-mongo-backup.sh is what puts that copy there. Merging a change to
bin/mongo-backup.sh does NOT touch it, so production can keep running old logic
while the checkout looks current. Measured 2026-12-12: the installed copy was
from 2026-11-11 and still carried the fail-open coverage gate ("WARNING: ...
coverage gate skipped") after the fail-closed fix had merged. Nothing reported
the difference, because nothing compared the two files.

This check makes that difference visible. It compares both files the installer
writes:

    bin/mongo-backup.sh        -> <libdir>/mongo-backup.sh
    bin/lib/drive-guard.sh     -> <libdir>/lib/drive-guard.sh

Usage:
  bin/mongo-backup-drift.py                 # check against origin/main
  bin/mongo-backup-drift.py --ref main      # check against another ref
  bin/mongo-backup-drift.py --json          # machine-readable
  bin/mongo-backup-drift.py --repo /x --libdir /y --ref HEAD   # tests

Exit codes:
  0  every installed file matches the ref
  1  drift, or a file that should be installed is missing
  2  git or tooling failure (the check could not answer the question)
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LIBDIR = Path.home() / ".local" / "lib" / "nexus" / "mongo-backup"
DEFAULT_REF = "origin/main"

# (path in the repo, path below the install dir)
FILES = (
    ("bin/mongo-backup.sh", "mongo-backup.sh"),
    ("bin/lib/drive-guard.sh", "lib/drive-guard.sh"),
)


class GitError(Exception):
    pass


def git(*args: str, repo: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True
    )
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout


def resolve_ref(repo: Path, ref: str) -> tuple[str, str]:
    """The commit a ref names, plus a short stamp, or GitError when it is absent."""
    sha = git("rev-parse", "--verify", f"{ref}^{{commit}}", repo=repo).strip()
    date = git("show", "-s", "--format=%cI", sha, repo=repo).strip()
    return sha, date


def read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return None


def first_diff_line(expected: bytes, installed: bytes) -> int | None:
    """1-based line number of the first differing line, or None when equal."""
    a = expected.decode("utf-8", "replace").splitlines()
    b = installed.decode("utf-8", "replace").splitlines()
    for i, (want, have) in enumerate(zip(a, b), start=1):
        if want != have:
            return i
    if len(a) != len(b):
        return min(len(a), len(b)) + 1
    return None


def mtime_stamp(path: Path) -> str | None:
    try:
        return dt.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
    except OSError:
        return None


def check_file(repo: Path, ref: str, src: str, dest: str, libdir: Path) -> dict:
    expected = git("show", f"{ref}:{src}", repo=repo).encode()
    target = libdir / dest
    installed = read_bytes(target)
    entry = {
        "file": dest,
        "repo_path": src,
        "installed_path": str(target),
        "expected_bytes": len(expected),
        "installed_bytes": None if installed is None else len(installed),
        "installed_date": mtime_stamp(target),
        "first_diff_line": None,
        "status": "current",
    }
    if installed is None:
        entry["status"] = "missing"
        return entry
    if installed == expected:
        return entry
    entry["status"] = "drift"
    entry["first_diff_line"] = first_diff_line(expected, installed)
    diff = difflib.unified_diff(
        expected.decode("utf-8", "replace").splitlines(),
        installed.decode("utf-8", "replace").splitlines(),
        fromfile=f"{ref}:{src}",
        tofile=str(target),
        lineterm="",
        n=0,
    )
    entry["diff_preview"] = list(diff)[:8]
    return entry


def render_text(ref: str, sha: str, date: str, files: list[dict], libdir: Path) -> str:
    lines = [f"mongo-backup installed-copy check against {ref} ({sha[:8]}, {date})",
             f"install dir: {libdir}"]
    for f in files:
        if f["status"] == "current":
            lines.append(f"  current  {f['file']}  ({f['installed_bytes']} B)")
        elif f["status"] == "missing":
            lines.append(f"  MISSING  {f['file']}  — not installed at {f['installed_path']}")
        else:
            detail = (f"installed {f['installed_date'] or 'unknown date'}, "
                      f"{f['installed_bytes']} B · {ref} {f['expected_bytes']} B")
            if f["first_diff_line"]:
                detail += f" · first difference at line {f['first_diff_line']}"
            lines.append(f"  DRIFT    {f['file']}  ({detail})")
            for d in f.get("diff_preview") or []:
                lines.append(f"             {d}")

    bad = [f for f in files if f["status"] != "current"]
    if not bad:
        lines.append("=> installed copy matches; no drift")
        return "\n".join(lines)

    missing = sum(1 for f in bad if f["status"] == "missing")
    drifted = len(bad) - missing
    parts = []
    if drifted:
        parts.append(f"{drifted} of {len(files)} differ from {ref}")
    if missing:
        parts.append(f"{missing} not installed")
    lines.append(f"=> DRIFT: {', '.join(parts)}")
    lines.append("   fix: bin/install-mongo-backup.sh   (copies both files, reloads systemd)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare the installed mongo-backup files with a git ref."
    )
    parser.add_argument("--repo", default=str(REPO_ROOT),
                        help=f"checkout to read the ref from (default: {REPO_ROOT})")
    parser.add_argument("--ref", default=DEFAULT_REF,
                        help=f"git ref to compare against (default: {DEFAULT_REF})")
    parser.add_argument("--libdir", default=str(DEFAULT_LIBDIR),
                        help=f"install directory to inspect (default: {DEFAULT_LIBDIR})")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    repo = Path(args.repo)
    libdir = Path(args.libdir)

    try:
        sha, date = resolve_ref(repo, args.ref)
        files = [check_file(repo, args.ref, src, dest, libdir) for src, dest in FILES]
    except GitError as exc:
        print(f"mongo-backup-drift: FAIL: {exc}", file=sys.stderr)
        return 2

    status = "current" if all(f["status"] == "current" for f in files) else "drift"
    if args.json:
        print(json.dumps({
            "ref": args.ref,
            "commit": sha,
            "commit_date": date,
            "libdir": str(libdir),
            "status": status,
            "files": files,
        }, indent=2))
    else:
        print(render_text(args.ref, sha, date, files, libdir))
    return 0 if status == "current" else 1


if __name__ == "__main__":
    sys.exit(main())
