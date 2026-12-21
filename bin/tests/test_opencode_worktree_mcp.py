"""End-to-end tests of the isolated, job-scoped worktree MCP adapter."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "opencode_worktree_mcp.py"
spec = importlib.util.spec_from_file_location("opencode_worktree", SCRIPT)
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)


def git(root, *argv):
    return subprocess.check_output(["git", *argv], cwd=root, text=True).strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "user.name", "Test")
    (root / "src").mkdir()
    (root / "src/a").write_bytes(b"one\ntwo\n")
    (root / "src/a").chmod(0o755)
    (root / "b").write_bytes(b"foo foo\n")
    (root / "test").write_bytes(b"unchanged\n")
    git(root, "add", ".")
    git(root, "-c", "commit.gpgSign=false", "commit", "-qm", "base")
    return root, git(root, "rev-parse", "HEAD")


def open_job(repo, role="engineer", **kwargs):
    return adapter.Worktree(*repo, ["src/a", "b"], role, "job-12", **kwargs)


def edit(worktree, path="src/a", old="one", new="first", **extra):
    return worktree.call("edit", dict(path=path, old=old, new=new, **extra))


def test_stdio_and_independent_tester(repo):
    root, head = repo

    def run(role, revision):
        requests = [
            ("initialize", {"protocolVersion": "2025-03-26"}),
            ("tools/list", {}),
            ("tools/call", {"name": "inspect", "arguments": {}}),
            ("tools/call", {"name": "edit", "arguments": dict(path="src/a", old="two", new="2")}),
            ("tools/call", {"name": "inspect", "arguments": {}}),
        ]
        messages = [json.dumps(dict(jsonrpc="2.0", method=method, params=args, id=i))
                    for i, (method, args) in enumerate(requests)]
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), "--root", str(root), "--head", revision,
             "--allow", "src/a"], text=True, check=True, capture_output=True, timeout=10,
            input="\n".join(messages), env=dict(HARNESS_ROLE=role, HARNESS_JOB_ID=role + "-123"),
        )
        return [json.loads(line)["result"] for line in result.stdout.splitlines()]

    init, tools, initial, edited, verified = run("engineer", head)
    assert init["protocolVersion"] == "2025-03-26"
    assert [t["name"] for t in tools["tools"]] == ["inspect", "edit"]
    assert not edited["isError"] and edited == verified and initial != edited
    assert (root / "src/a").read_bytes() == b"one\n2\n"
    assert os.access(root / "src/a", os.X_OK)
    with pytest.raises(ValueError):
        open_job(repo, "tester")  # A dirty Engineer checkout cannot be attested.
    git(root, "-c", "commit.gpgSign=false", "commit", "-qam", "candidate")
    candidate = git(root, "rev-parse", "HEAD")
    _, tools, before, denied, after = run("tester", candidate)
    assert [t["name"] for t in tools["tools"]] == ["inspect"]
    assert before == after and denied["isError"]
    observed = json.loads(after["content"][0]["text"])
    receipt = observed.pop("receipt")
    assert observed == dict(role="tester", job_id="tester-123", revision=candidate,
                            files={"src/a": hashlib.sha256(b"one\n2\n").hexdigest()})
    assert receipt == hashlib.sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest()[:16]
    assert observed["files"] == json.loads(edited["content"][0]["text"])["files"]


def test_multiple_edits_and_cumulative_utf8_budget(repo):
    job = open_job(repo, max_bytes=14)
    edit(job, old="two", new="é")  # 3 + 2
    edit(job, path="b", old="foo foo", new="ok")  # 7 + 2
    with pytest.raises(ValueError, match="budget"):
        edit(job)
    assert (repo[0] / "src/a").read_bytes() == "one\né\n".encode()
    assert (repo[0] / "b").read_text() == "ok\n"


@pytest.mark.parametrize("path", ["test", "/src/a", "./src/a", "../src/a", "src//a",
                                  "src/../src/a", ".git/config", "src\\a", ""])
def test_reject_unauthorized_paths(repo, path):
    with pytest.raises(ValueError):
        edit(open_job(repo), path=path)
    assert git(repo[0], "status", "--porcelain") == ""


def test_reject_bad_edits_and_role_spoofing(repo):
    job = open_job(repo)
    for args in [dict(path="b", old="foo"), dict(old="absent"), dict(old=""),
                 dict(new="one"), dict(new="x\0"), dict(role="tester"), dict(job_id="other")]:
        with pytest.raises(ValueError):
            edit(job, **args)
    with pytest.raises(ValueError):
        job.call("shell", {"command": "true"})
    assert git(repo[0], "status", "--porcelain") == ""


@pytest.mark.parametrize("change", ["allowed", "other", "untracked", "deleted", "executable",
                                    "head", "index", "symlink", "directory", "hardlink"])
def test_drift_rejected_before_next_write(repo, tmp_path, change):
    root, _ = repo
    job = open_job(repo)
    edit(job)
    if change == "allowed":
        (root / "src/a").write_text("first\nconflict")
    elif change == "other":
        (root / "test").write_text("modified")
    elif change == "untracked":
        (root / "new").touch()
    elif change == "deleted":
        (root / "test").unlink()
    elif change == "executable":
        (root / "src/a").chmod(0o644)
    elif change == "head":
        git(root, "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-qm", "moved")
    elif change == "index":
        git(root, "add", "src/a")
    elif change == "hardlink":
        os.link(root / "src/a", tmp_path / "outside")
    else:
        original = root / ("src" if change == "directory" else "src/a")
        original.rename(tmp_path / "outside")
        original.symlink_to(tmp_path / "outside")
    with pytest.raises((ValueError, OSError)):
        edit(job, old="first", new="second")
    assert (root / "src/a").read_text().startswith("first")


def test_snapshot_requires_exact_pinned_index(repo):
    root, _ = repo
    git(root, "rm", "-q", "test")
    with pytest.raises(ValueError):
        open_job(repo)
    paths = ["src/a", "b"]
    job = open_job(repo, snapshot=paths)
    edit(job)
    git(root, "add", "src/a")
    (root / "src/a").write_text("one\ntwo\n")
    with pytest.raises(ValueError, match="index"):
        open_job(repo, snapshot=paths)


def test_reject_invalid_launch_scope(repo, tmp_path):
    root, head = repo
    alias = tmp_path / "alias"
    alias.symlink_to(root)
    for args in [(alias, head, ["b"], "engineer", "job"),
                 (root, head[:8], ["b"], "engineer", "job"),
                 (root, head, ["unknown"], "engineer", "job"),
                 (root, head, ["../b"], "engineer", "job"),
                 (root, head, ["b"], "planner", "job"),
                 (root, head, ["b"], "tester", "")]:
        with pytest.raises(ValueError):
            adapter.Worktree(*args)


def test_hidden_changes_detected_even_when_git_status_is_clean(repo):
    root, _ = repo
    git(root, "update-index", "--assume-unchanged", "test")
    (root / "test").write_text("modified")
    assert git(root, "status", "--porcelain") == ""
    with pytest.raises(ValueError, match="drift"):
        open_job(repo)


def test_receipt_scope_and_noop_rejection(repo):
    job = open_job(repo)
    first = job.call("inspect", {})
    other = adapter.Worktree(*repo, ["src/a", "b"], "engineer", "job-13")
    assert first["receipt"] != other.call("inspect", {})["receipt"]
    assert first["receipt"] != open_job(repo, "tester").call("inspect", {})["receipt"]
    with pytest.raises(ValueError):
        edit(job, old="one", new="one")
    assert job.call("inspect", {}) == first
