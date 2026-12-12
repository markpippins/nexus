#!/usr/bin/env python3
"""mongo-backup-drift.py — does the INSTALLED backup match main?

Why this exists: config/systemd/mongo-backup.service does not run the script
from a git checkout. It runs an installed copy:

    ExecStart=%h/.local/lib/nexus/mongo-backup/mongo-backup.sh

bin/install-mongo-backup.sh is what puts that copy and the two units there.
Merging to bin/ or config/systemd/ does NOT touch them, so production can keep
running old logic while the checkout looks current. Measured 2026-12-12: the
installed script was from 2026-11-11 and still carried the fail-open coverage
gate ("WARNING: ... coverage gate skipped") after the fail-closed fix had
merged. Nothing reported the difference, because nothing compared the two.

This check compares all EIGHT files the installer writes, including its own
installed copy — a merged change to the checker that was never reinstalled is
reported by the checker:

    bin/mongo-backup.sh                  -> <libdir>/mongo-backup.sh
    bin/lib/drive-guard.sh               -> <libdir>/lib/drive-guard.sh
    bin/mongo-backup-drift.py            -> <libdir>/mongo-backup-drift.py
    config/systemd/mongo-backup.service  -> <unitdir>/mongo-backup.service
    config/systemd/mongo-backup.timer    -> <unitdir>/mongo-backup.timer
    config/systemd/mongo-backup-drift.service -> <unitdir>/mongo-backup-drift.service
    config/systemd/mongo-backup-drift.timer   -> <unitdir>/mongo-backup-drift.timer
    config/systemd/mongo-backup-drift-missing.service -> <unitdir>/mongo-backup-drift-missing.service

Usage:
  bin/mongo-backup-drift.py                 # check against origin/main
  bin/mongo-backup-drift.py --ref main      # check against another ref
  bin/mongo-backup-drift.py --json          # machine-readable
  bin/mongo-backup-drift.py --notify --scheduled   # timer only: post an incident
  bin/mongo-backup-drift.py --fetch         # refresh origin/main first (network)
  bin/mongo-backup-drift.py --dry-run       # report only: no post, no state write
  bin/mongo-backup-drift.py --repo /x --libdir /y --unitdir /z --ref HEAD   # tests

Posting is a deliberate two-flag act. `--notify` asks for it and `--scheduled`
asserts "this is the timer's run"; both are required. A hand run or a drill
therefore cannot file an incident by accident — it reports to stdout and the
exit code, and `--dry-run` writes nothing at all, state included. The unit
carries `--scheduled`; nothing else should.

When it does post, it posts once per episode: the report digest is kept in a
state file, so a timer every hour does not file the same incident 24 times a
day. The state clears when the copies match again, so the next drift is new.

Exit codes:
  0  every installed file matches the ref
  1  drift, or a file that should be installed is missing
  2  git or tooling failure (the check could not answer the question)
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LIBDIR = Path.home() / ".local" / "lib" / "nexus" / "mongo-backup"
DEFAULT_UNITDIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
DEFAULT_STATE_DIR = Path.home() / ".cache" / "mongo-backup-drift"
DEFAULT_REF = "origin/main"
NEBULA_URL = os.environ.get("NEBULA_URL", "http://localhost:3101/api/agent-records")

# (path in the repo, path below the install dir, "lib" | "unit")
FILES = (
    ("bin/mongo-backup.sh", "mongo-backup.sh", "lib"),
    ("bin/lib/drive-guard.sh", "lib/drive-guard.sh", "lib"),
    ("bin/mongo-backup-drift.py", "mongo-backup-drift.py", "lib"),
    ("config/systemd/mongo-backup.service", "mongo-backup.service", "unit"),
    ("config/systemd/mongo-backup.timer", "mongo-backup.timer", "unit"),
    ("config/systemd/mongo-backup-drift.service", "mongo-backup-drift.service", "unit"),
    ("config/systemd/mongo-backup-drift.timer", "mongo-backup-drift.timer", "unit"),
    ("config/systemd/mongo-backup-drift-missing.service", "mongo-backup-drift-missing.service", "unit"),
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
    """The commit a ref names, plus its committer date, or GitError when absent."""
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


def check_file(repo: Path, ref: str, src: str, dest: str, base_dir: Path) -> dict:
    try:
        expected = git("show", f"{ref}:{src}", repo=repo).encode()
    except GitError:
        # Installed here, absent from the ref: the copy is ahead of main (a
        # pre-merge install). That is a difference to report, not a reason to
        # stop answering for the other six files.
        target = base_dir / dest
        installed = read_bytes(target)
        return {
            "file": dest,
            "repo_path": src,
            "installed_path": str(target),
            "expected_bytes": None,
            "installed_bytes": None if installed is None else len(installed),
            "installed_date": mtime_stamp(target),
            "first_diff_line": None,
            "status": "unlanded" if installed is not None else "missing",
        }
    target = base_dir / dest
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


def report_digest(files: list[dict]) -> str:
    """A stable key for this exact drift, so a repeat run does not re-report it."""
    material = json.dumps([
        [f["file"], f["status"], f["first_diff_line"], f["diff_preview"] if "diff_preview" in f else None]
        for f in files if f["status"] != "current"
    ], sort_keys=True)
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def render_text(ref: str, sha: str, date: str, files: list[dict],
                libdir: Path, unitdir: Path) -> str:
    lines = [f"mongo-backup installed-copy check against {ref} ({sha[:8]}, {date})",
             f"scripts: {libdir}",
             f"units:   {unitdir}"]
    for f in files:
        if f["status"] == "current":
            lines.append(f"  current  {f['file']}  ({f['installed_bytes']} B)")
        elif f["status"] == "missing":
            lines.append(f"  MISSING  {f['file']}  — not installed at {f['installed_path']}")
        elif f["status"] == "unlanded":
            lines.append(f"  AHEAD    {f['file']}  — installed ({f['installed_bytes']} B) but not in {ref}")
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
    unlanded = sum(1 for f in bad if f["status"] == "unlanded")
    drifted = len(bad) - missing - unlanded
    parts = []
    if drifted:
        parts.append(f"{drifted} of {len(files)} differ from {ref}")
    if missing:
        parts.append(f"{missing} not installed")
    if unlanded:
        parts.append(f"{unlanded} installed but not in {ref}")
    lines.append(f"=> DRIFT: {', '.join(parts)}")
    lines.append(f"   fix: bin/install-mongo-backup.sh   "
                 f"(copies all {len(files)} files, reloads systemd)")
    return "\n".join(lines)


def post_incident(text: str, files: list[dict]) -> bool:
    """One incident record for this drift episode. Best effort, never fatal."""
    bad = [f["file"] for f in files if f["status"] != "current"]
    body = {
        "recordType": "report",
        "role": "devops",
        "title": "mongo-backup: installed copy drifted from main",
        "content": f"The installed files do not match origin/main: {', '.join(bad)}.\n\n"
                   "Production runs the installed copies, not the checkout, so this "
                   "is old logic live. Fix:\n\n    bin/install-mongo-backup.sh\n\n"
                   f"```\n{text}\n```",
        "tags": ["to:sysadmin", "type:incident", "status:open", "source:mongo-backup-drift"],
    }
    req = urllib.request.Request(
        NEBULA_URL, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            ok = 200 <= r.status < 300
    except (urllib.error.URLError, OSError) as exc:
        print(f"mongo-backup-drift: WARNING: incident post failed: {exc}", file=sys.stderr)
        return False
    if not ok:
        print("mongo-backup-drift: WARNING: incident post rejected", file=sys.stderr)
    return ok


def load_state(state_dir: Path) -> dict:
    try:
        return json.loads((state_dir / "last-report.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(state_dir: Path, digest: str, text: str) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "last-report.json").write_text(json.dumps({
            "digest": digest,
            "reported_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        }))
    except OSError as exc:
        print(f"mongo-backup-drift: WARNING: could not write state: {exc}", file=sys.stderr)


def clear_state(state_dir: Path) -> None:
    try:
        (state_dir / "last-report.json").unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"mongo-backup-drift: WARNING: could not clear state: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare the installed mongo-backup files with a git ref."
    )
    parser.add_argument("--repo", default=str(REPO_ROOT),
                        help=f"checkout to read the ref from (default: {REPO_ROOT})")
    parser.add_argument("--ref", default=DEFAULT_REF,
                        help=f"git ref to compare against (default: {DEFAULT_REF})")
    parser.add_argument("--libdir", default=str(DEFAULT_LIBDIR),
                        help=f"script install dir (default: {DEFAULT_LIBDIR})")
    parser.add_argument("--unitdir", default=str(DEFAULT_UNITDIR),
                        help=f"systemd user unit dir (default: {DEFAULT_UNITDIR})")
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR),
                        help=f"where the last reported drift is kept (default: {DEFAULT_STATE_DIR})")
    parser.add_argument("--fetch", action="store_true",
                        help="run `git fetch origin main` first (best effort, needs network)")
    parser.add_argument("--notify", action="store_true",
                        help="ask to post one incident record when this drift is new")
    parser.add_argument("--scheduled", action="store_true",
                        help="timer-run marker; required with --notify so a hand or drill run cannot post")
    parser.add_argument("--dry-run", action="store_true",
                        help="report only: no post, no state write")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    repo = Path(args.repo)
    base_dirs = {"lib": Path(args.libdir), "unit": Path(args.unitdir)}
    state_dir = Path(args.state_dir)

    if args.fetch:
        try:
            git("fetch", "--quiet", "origin", "main", repo=repo)
        except GitError as exc:
            # A stale ref under-reports drift; it cannot invent it. Say so and
            # compare against what is on disk rather than claiming a clean run.
            print(f"mongo-backup-drift: WARNING: fetch failed, using the local ref: {exc}",
                  file=sys.stderr)

    try:
        sha, date = resolve_ref(repo, args.ref)
        files = [check_file(repo, args.ref, src, dest, base_dirs[base])
                 for src, dest, base in FILES]
    except GitError as exc:
        print(f"mongo-backup-drift: FAIL: {exc}", file=sys.stderr)
        return 2

    drifted = [f for f in files if f["status"] != "current"]
    status = "drift" if drifted else "current"
    text = render_text(args.ref, sha, date, files, base_dirs["lib"], base_dirs["unit"])

    if args.dry_run:
        # Report only. No post and no state write, so a drill leaves no trace
        # that could suppress the next real report (or fake one now).
        print("mongo-backup-drift: dry run — no incident, no state written", file=sys.stderr)
    elif status == "current":
        if state_dir.exists():
            clear_state(state_dir)
    elif args.notify and not args.scheduled:
        print("mongo-backup-drift: not posting: --scheduled is required "
              "(a manual or drill run must not file an incident)", file=sys.stderr)
    elif args.notify:
        digest = report_digest(files)
        if load_state(state_dir).get("digest") == digest:
            print("mongo-backup-drift: drift already reported for this state; not posting again")
        elif post_incident(text, files):
            save_state(state_dir, digest, text)

    if args.json:
        print(json.dumps({
            "ref": args.ref,
            "commit": sha,
            "commit_date": date,
            "libdir": str(base_dirs["lib"]),
            "unitdir": str(base_dirs["unit"]),
            "status": status,
            "files": files,
        }, indent=2))
    else:
        print(text)
    return 0 if status == "current" else 1


if __name__ == "__main__":
    sys.exit(main())
