#!/usr/bin/env python3
"""prune_merged_worktrees.py -- remove worktrees and branches that are finished.

The workspace accumulates one linked worktree per unit of work (R8.0). Nothing
removed them after merge, so 63 worktrees and 24 GB of checkouts sat on a disk
that reached 89% full while the CI queue was blocked. This tool turns the
one-off cleanup into a check that can run on a timer.

Safety rules, in order. A worktree is removed only when ALL hold:

  1. it is a linked worktree under --worktree-root (never the primary checkout,
     never a worktree outside the canonical root);
  2. its tree is clean -- `git status --porcelain` is empty, so ignored build
     output may go but any modified or untracked file stops the removal;
  3. its branch is finished: the tip is an ancestor of origin/main, OR a MERGED
     PR exists whose head SHA equals the local tip. A local commit that is not
     in the merged PR keeps the worktree;
  4. no PR for that branch is OPEN;
  5. `git worktree remove` (without --force) succeeds. Submodules and anything
     else git refuses to remove are kept and reported.

A branch is deleted only when it is finished by the same test as rule 3, is not
`main`, is not checked out in any remaining worktree, and has no OPEN PR.

Plan and apply are separate: a worktree can be clean at merged commit A when
the plan is built, then take an unmerged commit B before removal. Apply
re-reads the worktree HEAD, the tree state and the branch tip immediately
before each removal, and refuses both the worktree and the branch when either
moved since the plan. A plan is never trusted for a destructive step.

Fail-closed behaviour: if the remote cannot be fetched, if `gh` cannot list
PRs, or if origin/main is missing, the tool exits 3 and removes nothing. It
never guesses that a branch is merged.

Usage:
    python3 bin/prune_merged_worktrees.py                 # report only
    python3 bin/prune_merged_worktrees.py --apply         # remove + prune
    python3 bin/prune_merged_worktrees.py --repo /home/codex/dev/nexus --apply

Exit codes:
    0  ran, and every requested removal succeeded (or nothing was removable)
    1  ran, but at least one removal was refused by git (the tree is kept)
    2  usage error, or the given path is not a git repository
    3  could not verify merge state (fetch, gh, or origin/main failed);
       nothing was removed
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_ROOT = "/home/codex/dev/nexus-worktrees"
PROTECTED_BRANCHES = {"main"}


def git(repo: Path, *args: str) -> str:
    """Run git and return stdout; raise RuntimeError with stderr on failure."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def git_ok(repo: Path, *args: str) -> bool:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    ).returncode == 0


def parse_worktrees(porcelain: str) -> list[dict]:
    """Split `git worktree list --porcelain` into one dict per worktree."""
    entries: list[dict] = []
    cur: dict = {}
    for line in porcelain.splitlines():
        if not line.strip():
            if cur:
                entries.append(cur)
                cur = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            cur = {"path": value}
        elif key == "HEAD":
            cur["head"] = value
        elif key == "branch":
            cur["branch"] = value.removeprefix("refs/heads/")
        elif key == "detached":
            cur["detached"] = True
        elif key == "bare":
            cur["bare"] = True
    if cur:
        entries.append(cur)
    return entries


def local_branches(repo: Path) -> dict[str, str]:
    """Branch name -> tip SHA for every local branch."""
    out = git(repo, "for-each-ref", "refs/heads", "--format=%(refname:short) %(objectname)")
    branches = {}
    for line in out.splitlines():
        if line.strip():
            name, _, sha = line.partition(" ")
            branches[name] = sha
    return branches


def repo_slug(repo: Path) -> str | None:
    """owner/name from the origin URL, or None when it is not a GitHub URL."""
    try:
        url = git(repo, "remote", "get-url", "origin").strip()
    except RuntimeError:
        return None
    match = re.search(r"github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?$", url)
    return f"{match.group(1)}/{match.group(2)}" if match else None


def fetch_prs(slug: str, limit: int) -> list[dict]:
    """Every PR state for the repo, or raise. Caller fails closed."""
    proc = subprocess.run(
        [
            "gh", "pr", "list", "--repo", slug, "--state", "all",
            "--limit", str(limit), "--json", "number,state,headRefName,headRefOid",
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh pr list failed: {proc.stderr.strip()}")
    try:
        return json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh pr list returned unreadable JSON: {exc}") from exc


def index_prs(prs: list[dict]) -> dict[str, list[dict]]:
    index: dict[str, list[dict]] = {}
    for pr in prs:
        index.setdefault(pr.get("headRefName") or "", []).append(pr)
    return index


def branch_tip(repo: Path, branch: str) -> str | None:
    """Current tip of a local branch, or None when it does not exist."""
    try:
        return git(repo, "rev-parse", "--verify", f"refs/heads/{branch}")
    except RuntimeError:
        return None


def finished_reason(
    repo: Path,
    branch: str,
    head: str,
    main_sha: str,
    prs_by_branch: dict[str, list[dict]],
) -> tuple[bool, str]:
    """(finished, why). Finished means the branch content is on main."""
    if branch in PROTECTED_BRANCHES:
        return False, "protected branch"
    prs = prs_by_branch.get(branch, [])
    open_prs = [p for p in prs if p.get("state") == "OPEN"]
    if open_prs:
        return False, f"open PR #{open_prs[0]['number']}"
    if git_ok(repo, "merge-base", "--is-ancestor", head, main_sha):
        return True, f"contained in origin/main ({head[:8]})"
    merged = [p for p in prs
              if p.get("state") == "MERGED" and p.get("headRefOid") == head]
    if merged:
        return True, f"PR #{merged[0]['number']} merged at this commit"
    if any(p.get("state") == "MERGED" for p in prs):
        return False, "local commits are not in the merged PR"
    return False, "not merged"


def is_clean(path: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0 and not proc.stdout.strip()


def under_root(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def plan(
    repo: Path,
    root: Path,
    main_sha: str,
    prs: list[dict],
) -> tuple[list[dict], list[dict], list[str]]:
    """Classify worktrees and branches. Returns (removals, keeps, branch_deletes)."""
    prs_by_branch = index_prs(prs)
    worktrees = parse_worktrees(git(repo, "worktree", "list", "--porcelain"))
    branches = local_branches(repo)

    removals: list[dict] = []
    keeps: list[dict] = []
    checked_out: set[str] = set()

    for wt in worktrees:
        path = Path(wt["path"])
        branch = wt.get("branch")
        if branch:
            checked_out.add(branch)
        if path.resolve() == repo.resolve():
            keeps.append({"path": path, "branch": branch, "why": "primary checkout"})
            continue
        if not under_root(path, root):
            keeps.append({"path": path, "branch": branch,
                          "why": f"outside {root}"})
            continue
        if wt.get("detached") or not branch or not wt.get("head"):
            keeps.append({"path": path, "branch": branch, "why": "detached HEAD"})
            continue
        tip = branches.get(branch)
        if tip is None:
            keeps.append({"path": path, "branch": branch,
                          "why": "branch no longer exists"})
            continue
        if tip != wt["head"]:
            # A worktree that reports an older HEAD than its branch is mid
            # operation (or the records disagree). The tip is what a branch
            # delete would destroy, so the plan cannot call this finished.
            keeps.append({"path": path, "branch": branch,
                          "why": f"worktree HEAD {wt['head'][:8]} differs "
                                 f"from branch tip {tip[:8]}"})
            continue
        finished, why = finished_reason(repo, branch, wt["head"], main_sha, prs_by_branch)
        if not finished:
            keeps.append({"path": path, "branch": branch, "why": why})
            continue
        if not is_clean(path):
            keeps.append({"path": path, "branch": branch,
                          "why": "has local changes or untracked files"})
            continue
        removals.append({"path": path, "branch": branch, "why": why,
                         "head": wt["head"]})

    deleting = {r["branch"] for r in removals}
    for branch, sha in sorted(branches.items()):
        if branch in PROTECTED_BRANCHES or branch in deleting:
            continue
        if branch in checked_out:
            continue
        finished, why = finished_reason(repo, branch, sha, main_sha, prs_by_branch)
        if finished:
            deleting.add(branch)
            removes_entry = {"branch": branch, "why": why}
            removals.append({"path": None, "branch": branch,
                             "why": why, "head": sha})

    branch_deletes = sorted(b for b in deleting)
    return removals, keeps, branch_deletes


def apply_plan(repo: Path, removals: list[dict], branch_deletes: list[str]) -> int:
    """Remove what the plan allows. Returns the count of refused removals.

    Every destructive step re-reads live state first. A commit that lands
    after planning must survive: if the worktree HEAD or the branch tip no
    longer equals the planned SHA, the worktree is kept, the branch is kept,
    and both are reported as refusals.
    """
    refused = 0
    planned_heads = {
        item["branch"]: item.get("head")
        for item in removals if item.get("branch")
    }
    blocked: set[str] = set()

    for item in removals:
        if item["path"] is None:
            continue
        branch = item["branch"]
        expected = item.get("head")
        tip = branch_tip(repo, branch)
        if tip is None:
            print(f"REFUSED worktree {item['path']} ({branch}): "
                  "branch disappeared since planning")
            refused += 1
            blocked.add(branch)
            continue
        if not expected or tip != expected:
            print(f"REFUSED worktree {item['path']} ({branch}): "
                  f"branch tip moved since planning "
                  f"({(expected or '?')[:8]} -> {tip[:8]})")
            refused += 1
            blocked.add(branch)
            continue
        try:
            worktree_head = git(Path(item["path"]), "rev-parse", "HEAD")
        except RuntimeError:
            worktree_head = None
        if worktree_head != expected:
            print(f"REFUSED worktree {item['path']} ({branch}): "
                  f"worktree HEAD moved since planning "
                  f"({expected[:8]} -> {(worktree_head or '?')[:8]})")
            refused += 1
            blocked.add(branch)
            continue
        if not is_clean(Path(item["path"])):
            print(f"REFUSED worktree {item['path']} ({branch}): "
                  "has local changes or untracked files")
            refused += 1
            blocked.add(branch)
            continue
        proc = subprocess.run(
            ["git", "-C", str(repo), "worktree", "remove", str(item["path"])],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            print(f"REFUSED worktree {item['path']} ({item['branch']}): "
                  f"{proc.stderr.strip() or proc.stdout.strip()}")
            refused += 1
            blocked.add(branch)
            continue
        print(f"removed worktree {item['path']} ({item['branch']}: {item['why']})")

    for branch in branch_deletes:
        if branch in blocked:
            print(f"REFUSED branch {branch}: its worktree was kept")
            refused += 1
            continue
        expected = planned_heads.get(branch)
        tip = branch_tip(repo, branch)
        if tip is None:
            print(f"REFUSED branch {branch}: branch disappeared since planning")
            refused += 1
            continue
        if expected and tip != expected:
            print(f"REFUSED branch {branch}: tip moved since planning "
                  f"({expected[:8]} -> {tip[:8]})")
            refused += 1
            continue
        proc = subprocess.run(
            ["git", "-C", str(repo), "branch", "-D", branch],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            print(f"REFUSED branch {branch}: {proc.stderr.strip()}")
            refused += 1
            continue
        print(f"deleted branch {branch}")

    # Stale administrative entries for worktrees whose directories are gone.
    subprocess.run(["git", "-C", str(repo), "worktree", "prune"],
                   capture_output=True, text=True)
    return refused


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Remove clean worktrees and local branches whose PRs merged.")
    parser.add_argument("--repo", default=os.getcwd(),
                        help="repository whose worktrees to prune (default: cwd)")
    parser.add_argument("--worktree-root", default=DEFAULT_ROOT,
                        help=f"only remove worktrees under this root (default: {DEFAULT_ROOT})")
    parser.add_argument("--apply", action="store_true",
                        help="remove; without it the run only reports")
    parser.add_argument("--no-fetch", action="store_true",
                        help="skip `git fetch --prune origin` (offline testing)")
    parser.add_argument("--slug", default=None,
                        help="owner/name override, e.g. markpippins/nexus")
    parser.add_argument("--limit", type=int, default=1000,
                        help="PRs to read from GitHub (default: 1000)")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    root = Path(args.worktree_root)

    if not git_ok(repo, "rev-parse", "--git-dir"):
        print(f"error: {repo} is not a git repository", file=sys.stderr)
        return 2

    print(f"prune: repo={repo} root={root} "
          f"mode={'apply' if args.apply else 'report'}")

    try:
        if not args.no_fetch:
            proc = subprocess.run(
                ["git", "-C", str(repo), "fetch", "--prune", "--quiet", "origin"],
                capture_output=True, text=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"git fetch failed: {proc.stderr.strip()}")
        main_sha = git(repo, "rev-parse", "--verify", "origin/main")
        slug = args.slug or repo_slug(repo)
        if not slug:
            raise RuntimeError(
                "origin is not a GitHub URL; pass --slug owner/name")
        prs = fetch_prs(slug, args.limit)
    except RuntimeError as exc:
        print(f"error: cannot verify merge state, nothing removed: {exc}",
              file=sys.stderr)
        return 3

    removals, keeps, branch_deletes = plan(repo, root, main_sha, prs)

    for item in keeps:
        branch = item["branch"] or "(detached)"
        print(f"kept worktree {item['path']} ({branch}: {item['why']})")
    for item in removals:
        if item["path"] is not None:
            print(f"would remove worktree {item['path']} "
                  f"({item['branch']}: {item['why']})")
    for branch in branch_deletes:
        print(f"would delete branch {branch}")

    if not args.apply:
        print(f"summary: {len(removals)} removal(s) planned, "
              f"{len(keeps)} kept; nothing changed (use --apply)")
        return 0

    refused = apply_plan(repo, removals, branch_deletes)
    worktrees_now = len(parse_worktrees(git(repo, "worktree", "list", "--porcelain")))
    branches_now = len(local_branches(repo))
    print(f"summary: {len(removals)} removal(s) attempted, {refused} refused; "
          f"{worktrees_now} worktrees and {branches_now} branches remain")
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
