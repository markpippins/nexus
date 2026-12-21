#!/usr/bin/env python3
"""Stdio MCP adapter for one isolated OpenCode job on a small Git snapshot.

The trusted launcher sets HARNESS_ROLE (engineer or tester) and HARNESS_JOB_ID,
pins --root and --head and repeats --allow PATH for each permitted text file.
For a partial Git tree repeat --snapshot PATH for *every* materialized file.
Omit --snapshot to require a complete checkout. Start from pristine HEAD.
Use at most 256 files up to 1 MiB each. The sum of old and new UTF-8 byte
lengths across edits cannot exceed --max-bytes (default 4096, max 65536).

Keep Git metadata, the directory tree and all other files mounted read-only.
Only bind existing Engineer target files writable, with a single writer. This
allows in-place writes even on file mounts. Discard the disposable checkout on
interruption or verification failure. Disable other editor and shell tools.
Run tests separately on an independently checked out candidate. The receipt
identifies the observed bytes for comparison by the launcher, not test results.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


MAX_FILE = 1024 * 1024


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def checked_path(name):
    require(
        isinstance(name, str) and "\\" not in name and "\0" not in name
        and all(part.casefold() not in ("", ".", "..", ".git") for part in name.split("/")),
        "invalid relative path",
    )
    return name


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_file(stream):
    info = os.fstat(stream.fileno())
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "single-link regular file required")
    data = stream.read(MAX_FILE + 1)
    require(len(data) <= MAX_FILE, "file too large")
    return data, stat.S_IMODE(info.st_mode)


def fail_walk(error):
    raise error


class Worktree:
    def __init__(self, root, head, allow, role, job, snapshot=(), max_bytes=4096):
        self.root = Path(root)
        require(self.root.is_absolute() and self.root.resolve(strict=True) == self.root,
                "expected absolute worktree root without symlinks")
        require(role in ("engineer", "tester") and re.fullmatch(r"[\w.-]{1,128}", job),
                "invalid role or job")
        require(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head), "full Git SHA required")
        require(0 < max_bytes <= 65536, "invalid byte budget")
        self.role, self.job, self.head = role, job, head
        self.remaining = max_bytes
        self.allowed = {checked_path(name) for name in allow}
        paths = [checked_path(name) for name in snapshot]
        require(self.git("rev-parse", "--show-toplevel").rstrip(b"\n") == os.fsencode(self.root),
                "expected worktree root")

        # Compare the actual index with the pinned tree, including modes and
        # every path outside the edit allowlist. Never trust a clean status
        # reported by skip-worktree or assume-unchanged bits.
        tree = self.git("ls-tree", "-rzl", head, "--", *paths)
        require(tree.count(b"\0") <= 256, "use a smaller snapshot")
        self.index = bytearray()
        self.expected = {}
        for entry in tree.split(b"\0")[:-1]:
            meta, name = entry.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            path = checked_path(name.decode())
            require(kind == b"blob" and mode in (b"100644", b"100755"), "unsupported Git entry")
            require(int(size) <= MAX_FILE, "file too large")
            self.index.extend(mode + b" " + oid + b" 0\t" + name + b"\0")
            self.expected[path] = (digest(self.git("cat-file", "blob", oid.decode())), mode == b"100755")
        require(not paths or set(paths) == self.expected.keys(), "invalid snapshot manifest")
        require(self.allowed and self.allowed <= self.expected.keys(), "untracked target")
        self.verify()

    def git(self, *args):
        env = dict(PATH="/usr/bin:/bin", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
                   GIT_OPTIONAL_LOCKS="0", GIT_LITERAL_PATHSPECS="1", GIT_NO_LAZY_FETCH="1")
        return subprocess.check_output(
            ["git", "-c", "core.fsmonitor=false", *args], cwd=self.root, env=env,
            stderr=subprocess.DEVNULL, timeout=10,
        )

    def verify(self):
        require(self.git("rev-parse", "HEAD").strip() == self.head.encode(), "HEAD changed")
        require(self.git("ls-files", "--stage", "-z") == self.index, "index changed")
        seen = set()
        for parent, dirs, names, fd in os.fwalk(self.root, onerror=fail_walk):
            if Path(parent) == self.root:
                if ".git" in dirs:
                    dirs.remove(".git")
                if ".git" in names:
                    names.remove(".git")
            for name in dirs:
                require(stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode),
                        "unexpected directory link")
            for name in names:
                path = str(Path(parent, name).relative_to(self.root))
                require(path in self.expected, "unexpected file")
                with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                        dir_fd=fd), "rb") as stream:
                    data, mode = read_file(stream)
                require((digest(data), bool(mode & stat.S_IXUSR)) == self.expected[path],
                        "worktree drift")
                seen.add(path)
        require(seen == self.expected.keys(), "missing file")

    def edit(self, path, old, new):
        require(self.role == "engineer" and checked_path(path) in self.allowed, "edit denied")
        require(isinstance(old, str) and isinstance(new, str) and old and old != new
                and "\0" not in old + new, "invalid replacement")
        cost = len(old.encode()) + len(new.encode())
        require(cost <= self.remaining, "edit exceeds job budget")
        self.verify()
        # Open each component relative to its pinned directory descriptor.
        fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in Path(path).parts[:-1]:
                child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            target = os.open(Path(path).name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        finally:
            os.close(fd)
        with os.fdopen(target, "r+b") as stream:
            data, mode = read_file(stream)
            require(digest(data) == self.expected[path][0], "stale target")
            text = data.decode()
            require("\0" not in text and text.find(old) == text.rfind(old) >= 0,
                    "expected exactly one literal match in a text file")
            updated = text.replace(old, new, 1).encode()
            require(len(updated) <= MAX_FILE, "result too large")
            stream.seek(0)
            stream.write(updated)
            stream.truncate()
            stream.flush()
            os.fsync(stream.fileno())
        self.remaining -= cost
        self.expected[path] = (digest(updated), bool(mode & stat.S_IXUSR))

    def call(self, name, args):
        require(isinstance(args, dict), "invalid arguments")
        if name == "edit" and set(args) == {"path", "old", "new"}:
            self.edit(**args)
        else:
            require(name == "inspect" and not args, "unknown tool or arguments")
        self.verify()
        result = dict(role=self.role, job_id=self.job, revision=self.head,
                      files={p: self.expected[p][0] for p in sorted(self.allowed)})
        result["receipt"] = digest(json.dumps(result, sort_keys=True).encode())[:16]
        return result


def tool(name, description, fields=()):
    schema = dict(type="object", properties={key: {"type": "string"} for key in fields},
                  required=list(fields), additionalProperties=False)
    return dict(name=name, description=description, inputSchema=schema)


def respond(worktree, method, params):
    if method == "initialize":
        return dict(protocolVersion=params["protocolVersion"], capabilities={"tools": {}},
                    serverInfo=dict(name="opencode-worktree", version="1.0"))
    if method == "ping":
        return {}
    if method == "tools/list":
        tools = [tool("inspect", "Verify pinned files and return target SHA-256 hashes and receipt.")]
        if worktree.role == "engineer":
            tools.append(tool("edit", "Replace one unique literal old span with new in an allowed path.",
                              ("path", "old", "new")))
        return {"tools": tools}
    if method == "tools/call":
        try:
            result = worktree.call(params["name"], params.get("arguments", {}))
            return dict(content=[dict(type="text", text=json.dumps(result))], isError=False)
        except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
            return dict(content=[dict(type="text", text="Edit or verification refused")], isError=True)
    raise KeyError(method)


def serve(worktree):
    for line in sys.stdin:
        msg = {"jsonrpc": "2.0", "id": None}
        try:
            req = json.loads(line)
            if "id" not in req:
                continue
            msg["id"] = req["id"]
            msg["result"] = respond(worktree, req["method"], req.get("params", {}))
        except json.JSONDecodeError:
            msg["error"] = dict(code=-32700, message="Parse error")
        except (KeyError, TypeError):
            msg["error"] = dict(code=-32601, message="Unsupported request")
        print(json.dumps(msg), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--allow", required=True, action="append")
    parser.add_argument("--snapshot", action="append", default=[])
    parser.add_argument("--max-bytes", type=int, default=4096)
    serve(Worktree(**vars(parser.parse_args()), role=os.environ["HARNESS_ROLE"],
                   job=os.environ["HARNESS_JOB_ID"]))
