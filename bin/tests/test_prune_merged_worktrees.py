"""Guards for bin/prune_merged_worktrees.py.

Each test builds a throwaway repository with a real `origin`, real linked
worktrees and a fake `gh` on PATH, then runs the tool end to end. The tool is
destructive, so the tests pin the refusals as hard as the removals:

  * a dirty worktree is kept, even when its PR is merged;
  * a worktree whose HEAD differs from its branch tip is kept;
  * an unmerged branch, an open PR, or a local commit that the merged PR does
    not contain all keep the worktree and the branch;
  * the primary checkout and `main` are never touched;
  * worktrees outside the canonical root are never touched;
  * a `gh` failure removes nothing and exits 3.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "prune_merged_worktrees.py"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "tester",
    "GIT_AUTHOR_EMAIL": "tester@example.invalid",
    "GIT_COMMITTER_NAME": "tester",
    "GIT_COMMITTER_EMAIL": "tester@example.invalid",
}


def git(cwd, *args):
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, env={**os.environ, **GIT_ENV},
    )
    assert proc.returncode == 0, f"git {' '.join(args)}: {proc.stderr}"
    return proc.stdout.strip()


class Fixture:
    """A repository with a bare origin, a canonical worktree root and fake gh."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.origin = tmp_path / "origin.git"
        git(tmp_path, "init", "--bare", "-b", "main", str(self.origin))

        seed = tmp_path / "seed"
        git(tmp_path, "clone", "-q", str(self.origin), str(seed))
        (seed / "README.md").write_text("seed\n")
        git(seed, "add", "README.md")
        git(seed, "commit", "-qm", "seed")
        git(seed, "push", "-q", "-u", "origin", "main")

        self.repo = tmp_path / "repo"
        git(tmp_path, "clone", "-q", str(self.origin), str(self.repo))
        self.root = tmp_path / "worktrees"
        self.root.mkdir()
        self.prs = []

        self.fakebin = tmp_path / "fakebin"
        self.fakebin.mkdir()
        gh = self.fakebin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "if os.environ.get('FAKE_GH_FAIL'):\n"
            "    sys.stderr.write('gh: not authenticated\\n')\n"
            "    sys.exit(1)\n"
            "print(open(os.environ['FAKE_PRS']).read())\n"
        )
        gh.chmod(0o755)
        self.prs_file = tmp_path / "prs.json"
        self.write_prs()

    def write_prs(self):
        self.prs_file.write_text(json.dumps(self.prs))

    def worktree(self, branch, *, commit=True, path=None):
        """Create a linked worktree on a new branch and return (path, head)."""
        path = Path(path) if path else self.root / branch
        git(self.repo, "worktree", "add", "-q", "-b", branch,
            str(path), "origin/main")
        if commit:
            (path / f"{branch.replace('/', '-')}.txt").write_text("work\n")
            git(path, "add", ".")
            git(path, "commit", "-qm", f"work on {branch}")
        git(path, "push", "-q", "-u", "origin", branch)
        head = git(path, "rev-parse", "HEAD")
        return path, head

    def merged_pr(self, branch, head, number=101):
        self.prs.append({"number": number, "state": "MERGED",
                         "headRefName": branch, "headRefOid": head})
        self.write_prs()

    def open_pr(self, branch, head, number=102):
        self.prs.append({"number": number, "state": "OPEN",
                         "headRefName": branch, "headRefOid": head})
        self.write_prs()

    def run(self, *args, gh_fail=False):
        env = {
            **os.environ,
            **GIT_ENV,
            "PATH": f"{self.fakebin}{os.pathsep}{os.environ['PATH']}",
            "FAKE_PRS": str(self.prs_file),
        }
        if gh_fail:
            env["FAKE_GH_FAIL"] = "1"
        return subprocess.run(
            [sys.executable, str(SCRIPT),
             "--repo", str(self.repo),
             "--worktree-root", str(self.root),
             "--no-fetch", "--slug", "markpippins/nexus",
             *args],
            capture_output=True, text=True, env=env,
        )


@pytest.fixture
def fx(tmp_path):
    return Fixture(tmp_path)


def branch_exists(fx, name):
    proc = subprocess.run(
        ["git", "-C", str(fx.repo), "rev-parse", "--verify", f"refs/heads/{name}"],
        capture_output=True, text=True)
    return proc.returncode == 0


def load_tool():
    """Import the script as a module so a test can hold a stale plan."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("prune_merged_worktrees", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── the happy path ──────────────────────────────────────────────────────────


def test_report_only_changes_nothing(fx):
    path, head = fx.worktree("feat-merged")
    fx.merged_pr("feat-merged", head)

    out = fx.run()

    assert out.returncode == 0, out.stderr
    assert "would remove worktree" in out.stdout
    assert path.exists()
    assert branch_exists(fx, "feat-merged")
    assert "nothing changed" in out.stdout


def test_apply_removes_clean_worktree_and_its_branch(fx):
    path, head = fx.worktree("feat-merged")
    fx.merged_pr("feat-merged", head)

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert not path.exists()
    assert not branch_exists(fx, "feat-merged")
    assert "removed worktree" in out.stdout
    assert "deleted branch feat-merged" in out.stdout


def test_fully_merged_branch_with_no_pr_record_is_removed(fx):
    # A branch with no commits of its own is contained in origin/main.
    path, head = fx.worktree("feat-empty", commit=False)

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert not path.exists()
    assert not branch_exists(fx, "feat-empty")


def test_ignored_build_output_does_not_block_removal(fx):
    path, head = fx.worktree("feat-merged")
    fx.merged_pr("feat-merged", head)
    (path / "build").mkdir()
    (path / "build" / "out.txt").write_text("artifact\n")
    (path / ".gitignore").write_text("build/\n")
    git(path, "add", ".gitignore")
    git(path, "commit", "-qm", "ignore build")
    head = git(path, "rev-parse", "HEAD")
    fx.merged_pr("feat-merged", head, number=103)

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert not path.exists()


def test_merged_branch_without_a_worktree_is_deleted(fx):
    path, head = fx.worktree("feat-merged")
    fx.merged_pr("feat-merged", head)
    git(fx.repo, "worktree", "remove", str(path))

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert not branch_exists(fx, "feat-merged")


# ── the refusals ────────────────────────────────────────────────────────────


def test_dirty_worktree_is_kept(fx):
    path, head = fx.worktree("feat-merged")
    fx.merged_pr("feat-merged", head)
    (path / "notes.txt").write_text("uncommitted\n")

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert path.exists()
    assert branch_exists(fx, "feat-merged")
    assert "local changes or untracked files" in out.stdout


def test_modified_tracked_file_is_kept(fx):
    path, head = fx.worktree("feat-merged")
    fx.merged_pr("feat-merged", head)
    (path / "README.md").write_text("changed\n")

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert path.exists()
    assert branch_exists(fx, "feat-merged")


def test_unmerged_branch_is_kept(fx):
    path, head = fx.worktree("feat-open-work")

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert path.exists()
    assert branch_exists(fx, "feat-open-work")
    assert "not merged" in out.stdout


def test_open_pr_is_kept(fx):
    path, head = fx.worktree("feat-pr")
    fx.open_pr("feat-pr", head)

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert path.exists()
    assert branch_exists(fx, "feat-pr")
    assert "open PR #102" in out.stdout


def test_local_commit_outside_the_merged_pr_is_kept(fx):
    path, head = fx.worktree("feat-drift")
    fx.merged_pr("feat-drift", head)
    (path / "later.txt").write_text("later\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "not in the PR")

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert path.exists()
    assert branch_exists(fx, "feat-drift")
    assert "not in the merged PR" in out.stdout


def test_primary_checkout_and_main_are_never_touched(fx):
    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert fx.repo.exists()
    assert branch_exists(fx, "main")
    assert "primary checkout" in out.stdout


def test_worktree_outside_the_root_is_kept(fx):
    outside = fx.tmp / "elsewhere"
    path, head = fx.worktree("feat-outside", path=outside)
    fx.merged_pr("feat-outside", head)

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert path.exists()
    assert branch_exists(fx, "feat-outside")
    assert "outside" in out.stdout


def test_gh_failure_removes_nothing_and_exits_3(fx):
    path, head = fx.worktree("feat-merged")
    fx.merged_pr("feat-merged", head)

    out = fx.run("--apply", gh_fail=True)

    assert out.returncode == 3, out.stdout + out.stderr
    assert path.exists()
    assert branch_exists(fx, "feat-merged")
    assert "nothing removed" in out.stderr


def test_commit_after_plan_keeps_worktree_and_branch(fx, capsys):
    # Dot's data-loss reproduction (2026-12-10, at e0f40e0): the plan says
    # "finished" at merged commit A, an unmerged commit B lands in the clean
    # worktree before apply, and the run removed the worktree and deleted the
    # branch that pointed at B without a refusal. Both must survive.
    path, head_a = fx.worktree("feat-merged")
    fx.merged_pr("feat-merged", head_a)
    tool = load_tool()
    main_sha = git(fx.repo, "rev-parse", "origin/main")
    removals, keeps, branch_deletes = tool.plan(
        fx.repo, fx.root, main_sha, fx.prs)

    assert [entry["path"] for entry in removals] == [path]
    assert branch_deletes == ["feat-merged"]

    (path / "later.txt").write_text("unmerged\n")
    git(path, "add", "later.txt")
    git(path, "commit", "-qm", "B: work after the plan")
    head_b = git(path, "rev-parse", "HEAD")
    assert head_b != head_a
    # The worktree is clean, which is what let the old code remove it.
    assert git(path, "status", "--porcelain") == ""

    refused = tool.apply_plan(fx.repo, removals, branch_deletes)

    assert refused >= 1
    assert path.exists(), "the worktree at B must survive"
    assert git(fx.repo, "rev-parse", "--verify",
               "refs/heads/feat-merged") == head_b, "the branch at B must survive"
    captured = capsys.readouterr()
    assert "REFUSED" in captured.out + captured.err


def test_worktree_head_behind_its_branch_tip_is_kept(fx, monkeypatch):
    # The worktree listing and the branch tips are two reads. A branch can
    # move between them. A stale listing says HEAD is merged commit A while
    # the branch tip is unmerged commit B. plan() must keep both: A is not the
    # tip of the branch, so a removal or branch delete would lose B.
    path, head_a = fx.worktree("feat-merged")
    fx.merged_pr("feat-merged", head_a)
    tool = load_tool()
    real_git = tool.git
    listing_at_a = real_git(fx.repo, "worktree", "list", "--porcelain")

    (path / "later.txt").write_text("unmerged\n")
    git(path, "add", "later.txt")
    git(path, "commit", "-qm", "B: branch tip after the listing")
    head_b = git(path, "rev-parse", "HEAD")
    assert head_b != head_a

    def git_with_stale_listing(repo, *args):
        if args == ("worktree", "list", "--porcelain"):
            return listing_at_a
        return real_git(repo, *args)

    monkeypatch.setattr(tool, "git", git_with_stale_listing)
    main_sha = git(fx.repo, "rev-parse", "origin/main")
    removals, keeps, branch_deletes = tool.plan(
        fx.repo, fx.root, main_sha, fx.prs)

    assert removals == []
    assert branch_deletes == []
    assert any(entry["path"] == path and "differs" in entry["why"]
               for entry in keeps)
    assert path.exists()
    assert git(fx.repo, "rev-parse", "--verify", "refs/heads/feat-merged") == head_b


def test_primary_checkout_branch_is_protected_even_if_merged(fx):
    # The primary sits on main; a branch checked out by a remaining worktree
    # must not be deleted out from under it.
    path, head = fx.worktree("feat-kept")
    fx.open_pr("feat-kept", head)

    out = fx.run("--apply")

    assert out.returncode == 0, out.stderr
    assert branch_exists(fx, "feat-kept")
