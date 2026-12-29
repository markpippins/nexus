#!/usr/bin/env python3
"""nexus-reconcile-host.py — Pull-based host reconciler for the Nexus fleet release control plane.

Plan #8261681 (Slice 1, Part B). Zero third-party dependencies (Python 3 stdlib only).

Discovers this host's desired release and service specifications dynamically from
nebula-srv (`/api/fleet/release-status` and `/api/fleet/service-specs`) with zero
hardcoded host lists, zero hardcoded host counts, and zero direct database
credentials on host runners.

Execution model:
  1. Load optional defaults from `~/.config/nexus/fleet.env` (disabled by
     `NEXUS_NO_FLEET_ENV=1`; explicit env vars and CLI flags always win).
  2. Acquire an exclusive host lock (`fcntl.flock` on
     `~/.local/state/nexus-fleet-release/reconcile.lock`).
  3. Query `/api/fleet/release-status` and `/api/fleet/service-specs` for this host.
  4. Enforce halt circuit breakers (remote `halt.active`, local halt marker,
     or prior terminal failure receipt for this release).
  5. Build the wave (0 -> 1 -> 2 -> 3) topological dependency DAG from `dependencies[]`.
  6. Perform bounded single-hop self-update (`NEXUS_RECONCILE_DEPTH=1` guard) when
     `bin/nexus-reconcile-host.py` changed at `desiredSha`.
  7. Check `/api/fleet/drain-status` (fail-closed) before restarting stateful/inference
     or Wave 3 services.
  8. Execute waves 0 -> 3: build, restart systemd unit, run health probes & contract
     probes, emit idempotent batch receipts to `POST /api/fleet/receipts` with
     `Idempotency-Key`, and trip `POST /api/fleet/releases/:id/halt` on failure
     (`restart_policy == 'halt_on_failure'`, or after 1 retry for `'retry_once'`).

Exit codes:
  0  — Current / reconciled / dry-run succeeded / nothing active to reconcile
  1  — Usage, configuration, dependency-cycle, or API error
  2  — Reconciliation failed / circuit breaker tripped / self-update failed
  3  — Host lock held by another reconciler instance
  4  — Release is halted (remote halt or local halt marker)
  10 — Drift detected in `--check` mode
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import heapq
import json
import os
from pathlib import Path
import py_compile
import random
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Mapping, MutableMapping, Sequence
import urllib.error
import urllib.parse
import urllib.request

# ── V246 / fleet-release.ts canonical constants ─────────────────────────────

RECEIPT_OUTCOMES = (
    "pass",
    "skipped",
    "drain_timeout",
    "build_failed",
    "restart_failed",
    "health_failed",
    "contract_failed",
    "self_update_failed",
    "halted",
    "rolled_back",
)
RECEIPT_OUTCOME_SET = frozenset(RECEIPT_OUTCOMES)

FAILURE_OUTCOMES = frozenset(
    {
        "drain_timeout",
        "build_failed",
        "restart_failed",
        "health_failed",
        "contract_failed",
        "self_update_failed",
        "halted",
    }
)

RESTART_POLICIES = ("halt_on_failure", "retry_once", "manual")
WAVE_PURPOSES = {
    0: "migration",
    1: "apis",
    2: "uis",
    3: "workers",
}

SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_FAILED = 2
EXIT_LOCK_BUSY = 3
EXIT_HALTED = 4
EXIT_DRIFT = 10

DEFAULT_API_BASE = "http://localhost:3101/api"
DEFAULT_REPO_DIR = "/home/codex/dev/nexus"
DEFAULT_STATE_DIR_REL = ".local/state/nexus-fleet-release"
RECONCILER_REPO_RELPATH = "bin/nexus-reconcile-host.py"

# ── fleet.env loader (mirrors bin/freebuff-boot.py) ─────────────────────────

_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_DOUBLE_QUOTED_RE = re.compile(r'^"((?:\\.|[^"\\])*)"(?:\s*(?:#.*)?)?$')
_SINGLE_QUOTED_RE = re.compile(r"^'([^']*)'(?:\s*(?:#.*)?)?$")
_BRACE_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?-)([^{}]*))?\}")
_SIMPLE_VAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


def _expand_fleet_value(raw: str, env: Mapping[str, str]) -> str:
    """Expand ${VAR}, ${VAR:-default}, ${VAR-default}, and $VAR using env."""
    val = raw
    for _ in range(8):

        def _repl_brace(m: re.Match[str]) -> str:
            name, op, default = m.group(1), m.group(2), m.group(3)
            if op == ":-":
                cur = env.get(name, "")
                return cur if cur != "" else (default or "")
            if op == "-":
                return env[name] if name in env else (default or "")
            return env.get(name, "")

        nxt = _BRACE_VAR_RE.sub(_repl_brace, val)
        if nxt == val:
            break
        val = nxt
    return _SIMPLE_VAR_RE.sub(lambda m: env.get(m.group(1), ""), val)


def load_fleet_env_defaults(
    path: str | None = None,
    env: MutableMapping[str, str] | None = None,
) -> None:
    """Populate env defaults from ~/.config/nexus/fleet.env (optional).

    Explicit env vars always win (never overwritten). Set NEXUS_NO_FLEET_ENV=1
    to disable loading, or NEXUS_FLEET_ENV to point at an alternate file.
    Missing or unreadable files are silently ignored.
    """
    target = os.environ if env is None else env
    if target.get("NEXUS_NO_FLEET_ENV") == "1":
        return
    env_path = (
        path
        or target.get("NEXUS_FLEET_ENV")
        or os.path.expanduser("~/.config/nexus/fleet.env")
    )
    try:
        with open(env_path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return

    preexisting = set(target.keys())
    view = dict(target)
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _ENV_LINE_RE.match(line)
        if not m:
            continue
        key, rhs = m.group(1), m.group(2).strip()
        sq = _SINGLE_QUOTED_RE.match(rhs)
        if sq:
            val = sq.group(1)
        else:
            dq = _DOUBLE_QUOTED_RE.match(rhs)
            if dq:
                inner = dq.group(1).replace(r"\"", '"').replace(r"\\", "\\")
                val = _expand_fleet_value(inner, view)
            else:
                rhs = re.sub(r"\s+#.*$", "", rhs).strip()
                val = _expand_fleet_value(rhs, view)
        if key not in preexisting:
            target[key] = val
            view[key] = val


def resolve_api_base(env: Mapping[str, str], cli_override: str | None = None) -> str:
    """Resolve NEBULA_API_BASE (CLI > NEBULA_API_BASE > NEBULA_URL/api > localhost)."""
    if cli_override:
        return cli_override.rstrip("/")
    explicit = (env.get("NEBULA_API_BASE") or "").strip()
    if explicit:
        return explicit.rstrip("/")
    nebula_url = (env.get("NEBULA_URL") or "").strip()
    if nebula_url:
        base = nebula_url.rstrip("/")
        return base if base.endswith("/api") else f"{base}/api"
    return DEFAULT_API_BASE


# ── Exceptions & data models ────────────────────────────────────────────────


class ReconcilerError(Exception):
    """Base error for reconciler operational failures."""


class DependencyCycleError(ReconcilerError):
    """Raised when service_specs contain a dependency cycle or backward wave edge."""


class BuildCommandError(ReconcilerError):
    """Raised when a service build_command is malformed or unsafe."""


class HttpTransportError(ReconcilerError):
    """Raised when an HTTP request fails after bounded retries."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    data: Any
    text: str


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0


@dataclass(frozen=True)
class ProbeResult:
    ok: bool
    status_code: int | None = None
    body_json: Any = None
    body_text: str = ""
    error: str | None = None


@dataclass(frozen=True)
class WavePlan:
    wave: int
    purpose: str
    specs: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class DrainOutcome:
    cleared: bool
    blockers: tuple[str, ...]
    snapshot: dict[str, Any]
    error: str | None = None


@dataclass
class ReconcileConfig:
    api_base: str
    repo_dir: Path
    host_id: str
    state_dir: Path
    lock_path: Path
    halt_marker_path: Path
    mode: str = "reconcile"  # "reconcile" | "check" | "dry-run"
    scheduled: bool = False
    as_json: bool = False
    drain_timeout_sec: float = 1800.0
    drain_poll_interval_sec: float = 10.0
    health_interval_sec: float = 10.0
    http_timeout_sec: float = 15.0
    http_retries: int = 3
    reconcile_depth: int = 0
    allow_self_update: bool = True
    attempt: int = 1


# ── HTTP / command / probe default implementations ──────────────────────────


def _validate_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported or invalid HTTP URL: {url!r}")
    return url


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class UrllibHttpClient:
    """Stdlib-only HTTP JSON client with bounded timeouts and retry backoff."""

    def __init__(
        self,
        retries: int = 3,
        base_backoff_sec: float = 0.5,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.retries = max(1, retries)
        self.base_backoff_sec = base_backoff_sec
        self.sleep_fn = sleep_fn

    def request(
        self,
        method: str,
        url: str,
        body: dict[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15.0,
    ) -> HttpResponse:
        _validate_http_url(url)
        upper_method = method.upper()
        req_headers = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")

        # Retries are safe for GET and requests carrying an Idempotency-Key.
        can_retry = upper_method == "GET" or any(
            k.lower() == "idempotency-key" for k in req_headers
        )
        max_attempts = self.retries if can_retry else 1

        last_err: Exception | None = None
        for attempt_idx in range(1, max_attempts + 1):
            req = urllib.request.Request(
                url, data=raw_body, headers=req_headers, method=upper_method
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status = int(resp.status)
                    text = resp.read().decode("utf-8", errors="replace")
                    data = _safe_json_loads(text)
                    return HttpResponse(status=status, data=data, text=text)
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
                data = _safe_json_loads(text)
                if status >= 500 and attempt_idx < max_attempts:
                    self._backoff(attempt_idx)
                    continue
                return HttpResponse(status=status, data=data, text=text)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt_idx < max_attempts:
                    self._backoff(attempt_idx)
                    continue
                raise HttpTransportError(f"{upper_method} {url} failed: {exc}") from exc

        raise HttpTransportError(f"{upper_method} {url} failed: {last_err}")

    def _backoff(self, attempt_idx: int) -> None:
        jitter = random.uniform(0.0, 0.25)
        self.sleep_fn(min(10.0, self.base_backoff_sec * (2 ** (attempt_idx - 1)) + jitter))


def _safe_json_loads(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def default_cmd_runner(
    argv: Sequence[str],
    cwd: Path | None = None,
    timeout: float = 600.0,
    env: Mapping[str, str] | None = None,
) -> CommandResult:
    start = time.monotonic()
    try:
        proc = subprocess.run(
            list(argv),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
        elapsed_ms = int((time.monotonic() - start) * 1000)
        return CommandResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_ms=elapsed_ms,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        return CommandResult(
            returncode=124,
            stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
            stderr=f"Command timed out after {timeout}s: {' '.join(argv)}",
            duration_ms=elapsed_ms,
        )
    except OSError as exc:
        elapsed_ms = int((time.monotonic() - start) * 1000)
        return CommandResult(
            returncode=127,
            stdout="",
            stderr=str(exc),
            duration_ms=elapsed_ms,
        )


def default_git_runner(
    args: Sequence[str],
    repo_dir: Path,
    timeout: float = 120.0,
) -> CommandResult:
    return default_cmd_runner(["git", "-C", str(repo_dir), *args], cwd=None, timeout=timeout)


def default_health_prober(method: str, url: str, timeout_ms: int = 15000) -> ProbeResult:
    try:
        _validate_http_url(url)
    except ValueError as exc:
        return ProbeResult(ok=False, error=str(exc))

    timeout_sec = max(0.1, float(timeout_ms) / 1000.0)
    req = urllib.request.Request(url, method=method.upper(), headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            status = int(resp.status)
            text = resp.read().decode("utf-8", errors="replace")
            return ProbeResult(
                ok=200 <= status < 300,
                status_code=status,
                body_json=_safe_json_loads(text),
                body_text=text,
            )
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return ProbeResult(
            ok=False,
            status_code=status,
            body_json=_safe_json_loads(text),
            body_text=text,
            error=f"HTTP {status}",
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return ProbeResult(ok=False, error=str(exc))


def default_exec_fn(argv: Sequence[str], env: Mapping[str, str]) -> Any:
    os.execve(argv[0], list(argv), dict(env))


@dataclass
class ReconcileDeps:
    http_client: Any = field(default_factory=UrllibHttpClient)
    cmd_runner: Callable[..., CommandResult] = default_cmd_runner
    git_runner: Callable[..., CommandResult] = default_git_runner
    health_prober: Callable[[str, str, int], ProbeResult] = default_health_prober
    sleep_fn: Callable[[float], None] = time.sleep
    now_fn: Callable[[], float] = time.monotonic
    utc_now_fn: Callable[[], str] = _utc_now_iso
    exec_fn: Callable[[Sequence[str], Mapping[str, str]], Any] = default_exec_fn
    script_path: Path = field(default_factory=lambda: Path(__file__).resolve())


# ── Exclusive host lock (fcntl.flock) ───────────────────────────────────────


class HostLock:
    """Non-blocking exclusive flock on a user-writable state path."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
                return False
            raise
        self._fd = fd
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
        except OSError:
            pass
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


# ── Wave & topological dependency planning ──────────────────────────────────


def _spec_name(spec: Mapping[str, Any]) -> str:
    return str(spec.get("serviceName") or spec.get("service") or "").strip()


def _spec_wave(spec: Mapping[str, Any]) -> int:
    raw = spec.get("wave")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw not in WAVE_PURPOSES:
        raise ReconcilerError(f"Invalid wave {raw!r} for service {_spec_name(spec)!r}")
    return raw


def _spec_dependencies(spec: Mapping[str, Any]) -> list[str]:
    deps = spec.get("dependencies")
    if not isinstance(deps, list):
        return []
    return [str(d).strip() for d in deps if isinstance(d, str) and d.strip()]


def plan_waves(specs: Sequence[dict[str, Any]]) -> list[WavePlan]:
    """Group enabled service specs by wave (0 -> 3) and topologically sort each wave.

    - Dependencies pointing to services not present on this host are treated as
      external prerequisites and do not block local ordering.
    - A dependency on a local service in a *later* wave raises DependencyCycleError.
    - Any cyclic dependency within a wave raises DependencyCycleError.
    - Ordering within a wave is deterministic (lexicographical tie-breaking).
    """
    enabled_specs = [s for s in specs if s.get("enabled", True)]
    by_name: dict[str, dict[str, Any]] = {}
    wave_of: dict[str, int] = {}

    for spec in enabled_specs:
        name = _spec_name(spec)
        if not name:
            raise ReconcilerError("Service spec missing serviceName")
        if name in by_name:
            raise ReconcilerError(f"Duplicate service spec for '{name}'")
        wave = _spec_wave(spec)
        by_name[name] = spec
        wave_of[name] = wave

    # Validate no cross-wave backward dependencies (service in wave W depending on wave > W).
    for name, spec in by_name.items():
        src_wave = wave_of[name]
        for dep in _spec_dependencies(spec):
            if dep == name:
                raise DependencyCycleError(f"Service '{name}' cannot depend on itself")
            if dep in wave_of and wave_of[dep] > src_wave:
                raise DependencyCycleError(
                    f"Service '{name}' (wave {src_wave}) depends on '{dep}' "
                    f"in later wave {wave_of[dep]}"
                )

    waves_out: list[WavePlan] = []
    for wave_num in (0, 1, 2, 3):
        members = sorted(name for name, w in wave_of.items() if w == wave_num)
        if not members:
            continue
        member_set = set(members)
        in_degree: dict[str, int] = {m: 0 for m in members}
        dependents: dict[str, list[str]] = {m: [] for m in members}

        for m in members:
            seen_deps: set[str] = set()
            for dep in _spec_dependencies(by_name[m]):
                if dep in member_set and dep not in seen_deps:
                    seen_deps.add(dep)
                    dependents[dep].append(m)
                    in_degree[m] += 1

        ready: list[str] = [m for m in members if in_degree[m] == 0]
        heapq.heapify(ready)
        ordered: list[dict[str, Any]] = []

        while ready:
            current = heapq.heappop(ready)
            ordered.append(by_name[current])
            for nxt in dependents[current]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    heapq.heappush(ready, nxt)

        if len(ordered) != len(members):
            stuck = sorted(m for m in members if in_degree[m] > 0)
            raise DependencyCycleError(
                f"Dependency cycle detected in wave {wave_num}: {', '.join(stuck)}"
            )

        waves_out.append(
            WavePlan(
                wave=wave_num,
                purpose=WAVE_PURPOSES[wave_num],
                specs=tuple(ordered),
            )
        )

    return waves_out


# ── Safe build command parser (shell=False) ─────────────────────────────────


def _split_and_chains(command: str) -> list[str]:
    """Split a build_command on unquoted '&&' while rejecting unsafe shell operators."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(command)

    while i < n:
        ch = command[i]
        if quote is not None:
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(ch)
                buf.append(command[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            buf.append(ch)
            i += 1
            continue

        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue

        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            seg = "".join(buf).strip()
            if not seg:
                raise BuildCommandError(f"Empty segment around '&&' in build_command: {command!r}")
            segments.append(seg)
            buf = []
            i += 2
            continue

        if ch in (";", "|", "`", "\n", "\r") or (ch == "$" and i + 1 < n and command[i + 1] == "("):
            raise BuildCommandError(
                f"Disallowed shell operator {ch!r} in build_command: {command!r}"
            )

        buf.append(ch)
        i += 1

    if quote is not None:
        raise BuildCommandError(f"Unterminated quote in build_command: {command!r}")

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    if not segments:
        raise BuildCommandError("build_command must not be empty")
    return segments


def parse_build_steps(build_command: str, repo_dir: Path) -> list[tuple[list[str], Path]]:
    """Parse a service's build_command into (argv, cwd) steps executed with shell=False."""
    root = repo_dir.resolve()
    cwd = root
    steps: list[tuple[list[str], Path]] = []

    for seg in _split_and_chains(build_command):
        try:
            argv = shlex.split(seg)
        except ValueError as exc:
            raise BuildCommandError(f"Failed to parse build step {seg!r}: {exc}") from exc
        if not argv:
            continue
        if argv[0] == "cd":
            if len(argv) != 2:
                raise BuildCommandError(f"'cd' step requires exactly one path: {seg!r}")
            target = (cwd / argv[1]).resolve()
            try:
                target.relative_to(root)
            except ValueError as exc:
                raise BuildCommandError(
                    f"build_command 'cd {argv[1]}' escapes repo_dir {root}"
                ) from exc
            cwd = target
            continue
        steps.append((argv, cwd))

    return steps


# ── Drain predicate & probes ────────────────────────────────────────────────


def service_requires_drain(spec: Mapping[str, Any]) -> bool:
    """Return True if the service requires a drain-status gate before restart."""
    drain_meta = spec.get("drainMetadata")
    if isinstance(drain_meta, Mapping):
        if "requiresDrain" in drain_meta:
            return bool(drain_meta["requiresDrain"])
        if "required" in drain_meta:
            return bool(drain_meta["required"])
        if drain_meta:
            return True
    return int(spec.get("wave", 0)) == 3


def wait_for_drain(
    api_base: str,
    deps: ReconcileDeps,
    timeout_sec: float,
    poll_interval_sec: float,
    http_timeout_sec: float,
) -> DrainOutcome:
    """Poll GET /api/fleet/drain-status until safeToDrain is True (fail-closed)."""
    url = f"{api_base}/fleet/drain-status"
    deadline = deps.now_fn() + max(0.0, timeout_sec)
    last_blockers: tuple[str, ...] = ()
    last_snapshot: dict[str, Any] = {"cleared": False}
    last_error: str | None = None

    while True:
        try:
            resp = deps.http_client.request("GET", url, timeout=http_timeout_sec)
            data = resp.data if isinstance(resp.data, dict) else {}
            if resp.status == 200 and data.get("safeToDrain") is True:
                snapshot = {
                    "checkedAt": data.get("checkedAt"),
                    "activeHarnessJobs": int(data.get("activeHarnessJobs", 0)),
                    "activeAttempts": int(data.get("activeAttempts", 0)),
                    "activeLeases": int(data.get("activeLeases", 0)),
                    "staleLeases": int(data.get("staleLeases", 0)),
                    "totalBlockers": int(data.get("totalBlockers", 0)),
                    "cleared": True,
                }
                return DrainOutcome(cleared=True, blockers=(), snapshot=snapshot, error=None)

            if resp.status == 200:
                raw_blockers = data.get("blockers")
                last_blockers = (
                    tuple(str(b) for b in raw_blockers)
                    if isinstance(raw_blockers, list) and raw_blockers
                    else ("drain-status reported safeToDrain=false",)
                )
                last_snapshot = {
                    "checkedAt": data.get("checkedAt"),
                    "activeHarnessJobs": int(data.get("activeHarnessJobs", 0)),
                    "activeAttempts": int(data.get("activeAttempts", 0)),
                    "activeLeases": int(data.get("activeLeases", 0)),
                    "staleLeases": int(data.get("staleLeases", 0)),
                    "totalBlockers": int(data.get("totalBlockers", len(last_blockers))),
                    "blockers": list(last_blockers),
                    "cleared": False,
                }
                last_error = "; ".join(last_blockers)
            else:
                msg = data.get("message") if isinstance(data, dict) else None
                last_error = f"drain-status HTTP {resp.status}: {msg or resp.text[:200]}"
                last_blockers = (last_error,)
                last_snapshot = {"cleared": False, "httpStatus": resp.status, "error": last_error}
        except Exception as exc:
            last_error = f"drain-status unreachable (fail-closed): {exc}"
            last_blockers = (last_error,)
            last_snapshot = {"cleared": False, "error": last_error}

        remaining = deadline - deps.now_fn()
        if remaining <= 0:
            return DrainOutcome(
                cleared=False,
                blockers=last_blockers,
                snapshot=last_snapshot,
                error=last_error or "drain timeout exceeded",
            )
        deps.sleep_fn(min(poll_interval_sec, remaining))


def _dict_subset_matches(expected: Mapping[str, Any], actual: Any) -> bool:
    if not isinstance(actual, Mapping):
        return False
    for k, v in expected.items():
        if k not in actual:
            return False
        if isinstance(v, Mapping):
            if not _dict_subset_matches(v, actual[k]):
                return False
        elif actual[k] != v:
            return False
    return True


def run_health_probe(
    spec: Mapping[str, Any],
    deps: ReconcileDeps,
    health_interval_sec: float,
) -> tuple[bool, dict[str, Any]]:
    health_url = (spec.get("healthUrl") or "").strip()
    if not health_url:
        return True, {"skipped": True}

    retries = max(1, int(spec.get("healthRetries") or 3))
    timeout_ms = max(100, int(spec.get("healthTimeoutMs") or 15000))
    meta = spec.get("metadataJson") if isinstance(spec.get("metadataJson"), Mapping) else {}
    expect_json = meta.get("healthExpect") if isinstance(meta.get("healthExpect"), Mapping) else None

    last_detail: dict[str, Any] = {}
    for attempt_idx in range(1, retries + 1):
        res = deps.health_prober("GET", health_url, timeout_ms)
        expect_ok = True
        if res.ok and expect_json is not None:
            expect_ok = _dict_subset_matches(expect_json, res.body_json)
        last_detail = {
            "url": health_url,
            "attempt": attempt_idx,
            "statusCode": res.status_code,
            "error": res.error if not res.ok else (None if expect_ok else "healthExpect mismatch"),
        }
        if res.ok and expect_ok:
            return True, last_detail
        if attempt_idx < retries:
            deps.sleep_fn(health_interval_sec)

    return False, last_detail


def run_contract_probes(
    spec: Mapping[str, Any],
    deps: ReconcileDeps,
) -> tuple[bool, dict[str, Any]]:
    raw_probe = spec.get("contractProbe")
    if not isinstance(raw_probe, Mapping) or not raw_probe:
        return True, {"skipped": True}

    probes: list[Mapping[str, Any]]
    if isinstance(raw_probe.get("probes"), list):
        probes = [p for p in raw_probe["probes"] if isinstance(p, Mapping)]
    elif any(k in raw_probe for k in ("url", "path", "method", "expectStatus", "expectJson")):
        probes = [raw_probe]
    else:
        return True, {"skipped": True}

    if not probes:
        return True, {"skipped": True}

    health_url = (spec.get("healthUrl") or "").strip()
    timeout_ms = max(100, int(spec.get("healthTimeoutMs") or 15000))
    results: list[dict[str, Any]] = []

    for idx, probe in enumerate(probes):
        method = str(probe.get("method") or "GET").upper()
        url = str(probe.get("url") or "").strip()
        if not url:
            path = str(probe.get("path") or "").strip()
            if not path or not health_url:
                return False, {
                    "probeIndex": idx,
                    "error": "contractProbe requires 'url' or 'path' with spec healthUrl",
                }
            url = urllib.parse.urljoin(health_url, path)

        expect_status = int(probe.get("expectStatus", 200))
        expect_json = probe.get("expectJson") if isinstance(probe.get("expectJson"), Mapping) else None
        res = deps.health_prober(method, url, timeout_ms)
        status_ok = res.status_code == expect_status
        json_ok = True if expect_json is None else _dict_subset_matches(expect_json, res.body_json)
        entry = {
            "probeIndex": idx,
            "method": method,
            "url": url,
            "expectStatus": expect_status,
            "statusCode": res.status_code,
            "ok": status_ok and json_ok,
            "error": res.error
            if res.error and not status_ok
            else (
                f"expected status {expect_status}, got {res.status_code}"
                if not status_ok
                else ("expectJson mismatch" if not json_ok else None)
            ),
        }
        results.append(entry)
        if not entry["ok"]:
            return False, {"probes": results, "failedProbe": entry}

    return True, {"probes": results}


# ── Control plane HTTP helpers ──────────────────────────────────────────────


def _short_hash(parts: Sequence[str]) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


def compute_runner_version(script_path: Path) -> str:
    try:
        digest = hashlib.sha256(script_path.read_bytes()).hexdigest()
        return f"sha256:{digest[:16]}"
    except OSError:
        return "sha256:unknown"


def emit_receipt_batch(
    api_base: str,
    deps: ReconcileDeps,
    *,
    release_id: str,
    host_id: str,
    attempt: int,
    wave: int | None,
    runner_version: str,
    services: Sequence[dict[str, Any]],
    drain: dict[str, Any] | None = None,
    error: str | None = None,
    http_timeout_sec: float = 15.0,
) -> HttpResponse:
    service_names = [str(s.get("service", "")) for s in services]
    idem_key = f"receipt:{release_id}:{host_id}:w{wave if wave is not None else 'x'}:a{attempt}:{_short_hash(service_names)}"
    payload: dict[str, Any] = {
        "releaseId": release_id,
        "host": host_id,
        "attempt": attempt,
        "runnerVersion": runner_version,
        "observedAt": deps.utc_now_fn(),
        "services": list(services),
    }
    if wave is not None:
        payload["wave"] = wave
    if drain is not None:
        payload["drain"] = drain
    if error is not None:
        payload["error"] = error
    return deps.http_client.request(
        "POST",
        f"{api_base}/fleet/receipts",
        body=payload,
        headers={"Idempotency-Key": idem_key},
        timeout=http_timeout_sec,
    )


def halt_release(
    api_base: str,
    deps: ReconcileDeps,
    *,
    release_id: str,
    reason: str,
    http_timeout_sec: float = 15.0,
) -> HttpResponse:
    idem_key = f"halt:{release_id}:{_short_hash([reason])}"
    return deps.http_client.request(
        "POST",
        f"{api_base}/fleet/releases/{urllib.parse.quote(release_id, safe='')}/halt",
        body={"reason": reason},
        headers={"Idempotency-Key": idem_key},
        timeout=http_timeout_sec,
    )


def fetch_control_plane_state(
    config: ReconcileConfig,
    deps: ReconcileDeps,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    q_status = urllib.parse.urlencode({"releaseId": "current", "hostId": config.host_id})
    status_resp = deps.http_client.request(
        "GET",
        f"{config.api_base}/fleet/release-status?{q_status}",
        timeout=config.http_timeout_sec,
    )
    if status_resp.status != 200 or not isinstance(status_resp.data, dict):
        raise HttpTransportError(
            f"GET /fleet/release-status returned HTTP {status_resp.status}: {status_resp.text[:300]}"
        )

    q_specs = urllib.parse.urlencode({"host": config.host_id, "enabled": "true"})
    specs_resp = deps.http_client.request(
        "GET",
        f"{config.api_base}/fleet/service-specs?{q_specs}",
        timeout=config.http_timeout_sec,
    )
    if specs_resp.status != 200 or not isinstance(specs_resp.data, dict):
        raise HttpTransportError(
            f"GET /fleet/service-specs returned HTTP {specs_resp.status}: {specs_resp.text[:300]}"
        )

    items = specs_resp.data.get("items")
    specs = [s for s in items if isinstance(s, dict)] if isinstance(items, list) else []
    return status_resp.data, specs


def fetch_host_release_receipts(
    config: ReconcileConfig,
    deps: ReconcileDeps,
    release_id: str,
) -> list[dict[str, Any]]:
    q = urllib.parse.urlencode({"releaseId": release_id, "limit": "500"})
    host_quoted = urllib.parse.quote(config.host_id, safe="")
    resp = deps.http_client.request(
        "GET",
        f"{config.api_base}/fleet/hosts/{host_quoted}/receipts?{q}",
        timeout=config.http_timeout_sec,
    )
    if resp.status != 200 or not isinstance(resp.data, dict):
        return []
    items = resp.data.get("items")
    return [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []


# ── Single-hop self-update guard ────────────────────────────────────────────


def maybe_self_update(
    config: ReconcileConfig,
    deps: ReconcileDeps,
    *,
    release_id: str,
    desired_sha: str,
    from_sha: str | None,
    expected_runner_sha256: str | None,
    raw_argv: Sequence[str],
    runner_version: str,
) -> tuple[bool, dict[str, Any] | None]:
    """Perform safe single-hop self-update if bin/nexus-reconcile-host.py changed.

    Returns (reexec_triggered_or_aborted, failure_summary_or_None).
    - (False, None): no self-update needed; proceed with wave execution.
    - (True, None): self-update succeeded and deps.exec_fn was invoked.
    - (True, summary): self-update failed (or depth guard tripped); receipt emitted & halted.
    """
    if not config.allow_self_update:
        return False, None

    if config.reconcile_depth > 1:
        reason = f"Self-update recursion guard tripped: NEXUS_RECONCILE_DEPTH={config.reconcile_depth} > 1"
        return True, _record_self_update_failure(
            config,
            deps,
            release_id=release_id,
            from_sha=from_sha,
            desired_sha=desired_sha,
            runner_version=runner_version,
            reason=reason,
        )

    # Ensure desired_sha is present locally before inspecting the candidate script.
    verify_pre = deps.git_runner(
        ["rev-parse", "--verify", f"{desired_sha}^{{commit}}"],
        config.repo_dir,
        timeout=30.0,
    )
    if verify_pre.returncode != 0:
        deps.git_runner(["fetch", "--quiet", "origin"], config.repo_dir, timeout=120.0)

    show_res = deps.git_runner(
        ["show", f"{desired_sha}:{RECONCILER_REPO_RELPATH}"],
        config.repo_dir,
        timeout=60.0,
    )
    if show_res.returncode != 0 or not show_res.stdout:
        # Target commit does not contain a different reconciler script.
        return False, None

    candidate_bytes = show_res.stdout.encode("utf-8")
    try:
        current_bytes = deps.script_path.read_bytes()
    except OSError:
        current_bytes = b""

    if hashlib.sha256(candidate_bytes).hexdigest() == hashlib.sha256(current_bytes).hexdigest():
        return False, None

    # Already hopped once (depth == 1) and script STILL differs -> refuse second hop!
    if config.reconcile_depth >= 1:
        reason = (
            f"Self-update single-hop guard tripped at NEXUS_RECONCILE_DEPTH={config.reconcile_depth}: "
            f"reconciler still differs from {desired_sha}"
        )
        return True, _record_self_update_failure(
            config,
            deps,
            release_id=release_id,
            from_sha=from_sha,
            desired_sha=desired_sha,
            runner_version=runner_version,
            reason=reason,
        )

    # Verify target commit exists in repository.
    verify_res = deps.git_runner(
        ["rev-parse", "--verify", f"{desired_sha}^{{commit}}"],
        config.repo_dir,
        timeout=30.0,
    )
    if verify_res.returncode != 0:
        return True, _record_self_update_failure(
            config,
            deps,
            release_id=release_id,
            from_sha=from_sha,
            desired_sha=desired_sha,
            runner_version=runner_version,
            reason=f"Target commit '{desired_sha}' could not be verified: {verify_res.stderr.strip()}",
        )

    candidate_digest = hashlib.sha256(candidate_bytes).hexdigest()
    if expected_runner_sha256 and candidate_digest != expected_runner_sha256.lower().removeprefix("sha256:"):
        return True, _record_self_update_failure(
            config,
            deps,
            release_id=release_id,
            from_sha=from_sha,
            desired_sha=desired_sha,
            runner_version=runner_version,
            reason=f"Self-update digest mismatch: got {candidate_digest}, expected {expected_runner_sha256}",
        )

    try:
        with tempfile.TemporaryDirectory(prefix="nexus-reconcile-selfupdate-") as tmpdir:
            candidate_path = Path(tmpdir) / "nexus-reconcile-host.py"
            candidate_path.write_bytes(candidate_bytes)
            candidate_path.chmod(0o755)

            # 1. Bytecode syntax validation.
            py_compile.compile(str(candidate_path), doraise=True)

            # 2. Read-only --check smoke test (zero mutations).
            smoke = deps.cmd_runner(
                [
                    sys.executable,
                    str(candidate_path),
                    "--check",
                    "--json",
                    "--api-base",
                    config.api_base,
                    "--host-id",
                    config.host_id,
                    "--repo-dir",
                    str(config.repo_dir),
                    "--state-dir",
                    str(config.state_dir),
                ],
                cwd=config.repo_dir,
                timeout=60.0,
                env={**os.environ, "NEXUS_RECONCILE_DEPTH": "1"},
            )
            if smoke.returncode not in (EXIT_OK, EXIT_DRIFT, EXIT_HALTED):
                raise ReconcilerError(
                    f"Candidate self-update --check failed (rc={smoke.returncode}): {smoke.stderr.strip()}"
                )

            # 3. Atomic replacement in target directory using os.replace.
            deps.script_path.parent.mkdir(parents=True, exist_ok=True)
            fd, staged_name = tempfile.mkstemp(
                prefix=".nexus-reconcile-staged-",
                dir=str(deps.script_path.parent),
            )
            staged_path = Path(staged_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(candidate_bytes)
                staged_path.chmod(0o755)
                os.replace(str(staged_path), str(deps.script_path))
            except Exception:
                try:
                    staged_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
    except Exception as exc:
        return True, _record_self_update_failure(
            config,
            deps,
            release_id=release_id,
            from_sha=from_sha,
            desired_sha=desired_sha,
            runner_version=runner_version,
            reason=f"Self-update verification/replace failed: {exc}",
        )

    next_env = dict(os.environ)
    next_env["NEXUS_RECONCILE_DEPTH"] = str(config.reconcile_depth + 1)
    deps.exec_fn([sys.executable, str(deps.script_path), *raw_argv], next_env)
    return True, None


def _record_self_update_failure(
    config: ReconcileConfig,
    deps: ReconcileDeps,
    *,
    release_id: str,
    from_sha: str | None,
    desired_sha: str,
    runner_version: str,
    reason: str,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "service": "nexus-reconcile-host",
        "fromSha": from_sha,
        "toSha": desired_sha,
        "drainedOk": None,
        "healthOk": False,
        "probeOk": False,
        "outcome": "self_update_failed",
        "detailJson": {"reason": reason, "depth": config.reconcile_depth},
    }
    try:
        emit_receipt_batch(
            config.api_base,
            deps,
            release_id=release_id,
            host_id=config.host_id,
            attempt=config.attempt,
            wave=0,
            runner_version=runner_version,
            services=[item],
            error=reason,
            http_timeout_sec=config.http_timeout_sec,
        )
    except Exception:
        pass
    try:
        halt_release(
            config.api_base,
            deps,
            release_id=release_id,
            reason=f"host={config.host_id} self_update_failed: {reason}",
            http_timeout_sec=config.http_timeout_sec,
        )
    except Exception:
        pass
    return {
        "status": "self_update_failed",
        "exitCode": EXIT_FAILED,
        "releaseId": release_id,
        "host": config.host_id,
        "desiredSha": desired_sha,
        "error": reason,
        "halted": True,
    }


# ── Single-service execution ────────────────────────────────────────────────


def _systemd_base_cmd(spec: Mapping[str, Any]) -> list[str]:
    meta = spec.get("metadataJson") if isinstance(spec.get("metadataJson"), Mapping) else {}
    scope = str(meta.get("systemdScope") or "user").strip().lower()
    return ["systemctl"] if scope == "system" else ["systemctl", "--user"]


def _execute_service_once(
    spec: dict[str, Any],
    *,
    config: ReconcileConfig,
    deps: ReconcileDeps,
    from_sha: str | None,
    desired_sha: str,
    drained_ok: bool | None,
) -> dict[str, Any]:
    """Execute build -> restart -> health -> contract probes for one service attempt."""
    svc = _spec_name(spec)
    wave = _spec_wave(spec)
    build_cmd = (spec.get("buildCommand") or "").strip()
    unit_name = (spec.get("unitName") or "").strip()

    detail: dict[str, Any] = {"wave": wave}
    build_ms: int | None = None

    # 1. Build (or Wave-0 preflight command)
    if build_cmd:
        try:
            steps = parse_build_steps(build_cmd, config.repo_dir)
        except BuildCommandError as exc:
            return {
                "service": svc,
                "fromSha": from_sha,
                "toSha": desired_sha,
                "buildMs": 0,
                "drainedOk": drained_ok,
                "healthOk": False,
                "probeOk": False,
                "outcome": "build_failed",
                "detailJson": {**detail, "error": str(exc)},
            }

        total_build_ms = 0
        for argv, step_cwd in steps:
            res = deps.cmd_runner(argv, cwd=step_cwd, timeout=600.0)
            total_build_ms += int(res.duration_ms)
            if res.returncode != 0:
                return {
                    "service": svc,
                    "fromSha": from_sha,
                    "toSha": desired_sha,
                    "buildMs": total_build_ms,
                    "drainedOk": drained_ok,
                    "healthOk": False,
                    "probeOk": False,
                    "outcome": "build_failed",
                    "detailJson": {
                        **detail,
                        "buildCommand": build_cmd,
                        "failedStep": argv,
                        "returncode": res.returncode,
                        "stderr": res.stderr[-500:],
                    },
                }
        build_ms = total_build_ms
        detail["build"] = "pass"

    # 2. Restart unit (Wave > 0, or if explicitly specified with unitName)
    if unit_name and wave > 0:
        sys_cmd = _systemd_base_cmd(spec)
        restart_res = deps.cmd_runner([*sys_cmd, "restart", unit_name], cwd=config.repo_dir, timeout=120.0)
        if restart_res.returncode != 0:
            return {
                "service": svc,
                "fromSha": from_sha,
                "toSha": desired_sha,
                "buildMs": build_ms,
                "drainedOk": drained_ok,
                "healthOk": False,
                "probeOk": False,
                "outcome": "restart_failed",
                "detailJson": {
                    **detail,
                    "unitName": unit_name,
                    "returncode": restart_res.returncode,
                    "stderr": restart_res.stderr[-500:],
                },
            }
        active_res = deps.cmd_runner([*sys_cmd, "is-active", unit_name], cwd=config.repo_dir, timeout=30.0)
        if active_res.returncode != 0:
            return {
                "service": svc,
                "fromSha": from_sha,
                "toSha": desired_sha,
                "buildMs": build_ms,
                "drainedOk": drained_ok,
                "healthOk": False,
                "probeOk": False,
                "outcome": "restart_failed",
                "detailJson": {
                    **detail,
                    "unitName": unit_name,
                    "activeCheck": active_res.stdout.strip() or active_res.stderr.strip(),
                    "returncode": active_res.returncode,
                },
            }
        detail["restart"] = "pass"

    # 3. Health probe
    health_ok, health_detail = run_health_probe(spec, deps, config.health_interval_sec)
    detail["health"] = health_detail
    if not health_ok:
        return {
            "service": svc,
            "fromSha": from_sha,
            "toSha": desired_sha,
            "buildMs": build_ms,
            "drainedOk": drained_ok,
            "healthOk": False,
            "probeOk": False,
            "outcome": "health_failed",
            "detailJson": detail,
        }

    # 4. Contract probes
    probe_ok, probe_detail = run_contract_probes(spec, deps)
    detail["contract"] = probe_detail
    if not probe_ok:
        return {
            "service": svc,
            "fromSha": from_sha,
            "toSha": desired_sha,
            "buildMs": build_ms,
            "drainedOk": drained_ok,
            "healthOk": True,
            "probeOk": False,
            "outcome": "contract_failed",
            "detailJson": detail,
        }

    return {
        "service": svc,
        "fromSha": from_sha,
        "toSha": desired_sha,
        "buildMs": build_ms,
        "drainedOk": drained_ok,
        "healthOk": True,
        "probeOk": True,
        "outcome": "pass",
        "verifiedAt": deps.utc_now_fn(),
        "detailJson": detail,
    }


# ── Main reconciliation orchestration ───────────────────────────────────────


def _current_repo_sha(config: ReconcileConfig, deps: ReconcileDeps) -> str | None:
    res = deps.git_runner(["rev-parse", "HEAD"], config.repo_dir, timeout=30.0)
    if res.returncode != 0:
        return None
    sha = res.stdout.strip().lower()
    return sha if SHA_RE.match(sha) else None


def _read_local_halt_marker(halt_marker_path: Path) -> str | None:
    if not halt_marker_path.exists():
        return None
    try:
        raw = halt_marker_path.read_text(encoding="utf-8").strip()
        if not raw:
            return f"Local halt marker present at {halt_marker_path}"
        parsed = _safe_json_loads(raw)
        if isinstance(parsed, dict) and parsed.get("reason"):
            return str(parsed["reason"])
        return raw
    except OSError:
        return f"Local halt marker present at {halt_marker_path}"


def _host_service_statuses(release_status: Mapping[str, Any], host_id: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    services = release_status.get("services")
    if not isinstance(services, list):
        return out
    for svc in services:
        if not isinstance(svc, Mapping):
            continue
        svc_name = str(svc.get("name") or "").strip()
        if not svc_name:
            continue
        hosts = svc.get("hosts")
        if isinstance(hosts, list):
            for h in hosts:
                if isinstance(h, Mapping) and str(h.get("host") or "") == host_id:
                    out[svc_name] = dict(h)
                    break
    return out


def _sync_repo_to_sha(
    config: ReconcileConfig,
    deps: ReconcileDeps,
    desired_sha: str,
) -> tuple[bool, str | None]:
    current = _current_repo_sha(config, deps)
    if current == desired_sha:
        return True, None
    fetch_res = deps.git_runner(["fetch", "--quiet", "origin"], config.repo_dir, timeout=120.0)
    if fetch_res.returncode != 0:
        return False, f"git fetch origin failed: {fetch_res.stderr.strip()}"
    co_res = deps.git_runner(["checkout", "--detach", desired_sha], config.repo_dir, timeout=60.0)
    if co_res.returncode != 0:
        return False, f"git checkout --detach {desired_sha} failed: {co_res.stderr.strip()}"
    return True, None


def reconcile_host(
    config: ReconcileConfig,
    deps: ReconcileDeps | None = None,
    raw_argv: Sequence[str] = (),
) -> tuple[int, dict[str, Any]]:
    """Run one host reconciliation cycle (check / dry-run / reconcile)."""
    eff_deps = deps or ReconcileDeps()
    runner_version = compute_runner_version(eff_deps.script_path)

    # Read-only modes (--check, --dry-run) do not need the write lock,
    # while real reconciliation always acquires the exclusive host flock.
    lock: HostLock | None = None
    if config.mode == "reconcile":
        lock = HostLock(config.lock_path)
        if not lock.acquire():
            return EXIT_LOCK_BUSY, {
                "status": "lock_busy",
                "exitCode": EXIT_LOCK_BUSY,
                "host": config.host_id,
                "lockPath": str(config.lock_path),
                "message": "Another nexus-reconcile-host instance holds the exclusive host lock",
            }

    try:
        return _reconcile_host_locked(config, eff_deps, raw_argv, runner_version)
    finally:
        if lock is not None:
            lock.release()


def _reconcile_host_locked(
    config: ReconcileConfig,
    deps: ReconcileDeps,
    raw_argv: Sequence[str],
    runner_version: str,
) -> tuple[int, dict[str, Any]]:
    # 1. Local halt marker check
    local_halt = _read_local_halt_marker(config.halt_marker_path)
    if local_halt and config.mode != "dry-run":
        return EXIT_HALTED, {
            "status": "halted",
            "exitCode": EXIT_HALTED,
            "host": config.host_id,
            "reason": local_halt,
            "source": "local_halt_marker",
        }

    # 2. Discover release status + host service specs from nebula-srv
    try:
        release_status, specs = fetch_control_plane_state(config, deps)
    except HttpTransportError as exc:
        return EXIT_ERROR, {
            "status": "api_error",
            "exitCode": EXIT_ERROR,
            "host": config.host_id,
            "error": str(exc),
        }

    release = release_status.get("release")
    halt_info = release_status.get("halt") if isinstance(release_status.get("halt"), Mapping) else {}

    if not isinstance(release, Mapping) or not release.get("id"):
        return EXIT_OK, {
            "status": "no_release",
            "exitCode": EXIT_OK,
            "host": config.host_id,
            "message": "No active release in control plane",
        }

    release_id = str(release["id"])
    release_state = str(release.get("state") or "").lower()
    desired_sha = str(release.get("desiredSha") or release.get("sourceSha") or "").lower()
    halt_active = bool(halt_info.get("active")) or release_state == "halted"

    # Build wave DAG early so --dry-run and validation always verify topology.
    try:
        wave_plans = plan_waves(specs)
    except ReconcilerError as exc:
        return EXIT_ERROR, {
            "status": "plan_error",
            "exitCode": EXIT_ERROR,
            "releaseId": release_id,
            "host": config.host_id,
            "error": str(exc),
        }

    host_statuses = _host_service_statuses(release_status, config.host_id)
    local_head_sha = _current_repo_sha(config, deps)

    # Evaluate drift across host services
    drifted_services: list[dict[str, Any]] = []
    for wp in wave_plans:
        for spec in wp.specs:
            svc = _spec_name(spec)
            h_row = host_statuses.get(svc, {})
            running_sha = h_row.get("runningSha")
            svc_status = h_row.get("status")
            if svc_status != "current" or running_sha != desired_sha:
                drifted_services.append(
                    {
                        "service": svc,
                        "wave": wp.wave,
                        "runningSha": running_sha,
                        "desiredSha": desired_sha,
                        "status": svc_status or "unverified",
                    }
                )

    repo_drifted = bool(desired_sha and local_head_sha and local_head_sha != desired_sha)

    # 3. Handle --dry-run (print planned wave/service DAG without mutating)
    if config.mode == "dry-run":
        planned_waves = [
            {
                "wave": wp.wave,
                "purpose": wp.purpose,
                "services": [
                    {
                        "service": _spec_name(s),
                        "dependencies": _spec_dependencies(s),
                        "restartPolicy": s.get("restartPolicy", "halt_on_failure"),
                        "requiresDrain": service_requires_drain(s),
                        "buildCommand": s.get("buildCommand"),
                        "unitName": s.get("unitName"),
                        "healthUrl": s.get("healthUrl"),
                        "hasContractProbe": bool(s.get("contractProbe")),
                    }
                    for s in wp.specs
                ],
            }
            for wp in wave_plans
        ]
        return EXIT_OK, {
            "status": "dry_run",
            "exitCode": EXIT_OK,
            "host": config.host_id,
            "releaseId": release_id,
            "releaseKey": release.get("releaseKey"),
            "releaseState": release_state,
            "desiredSha": desired_sha,
            "localHeadSha": local_head_sha,
            "halted": halt_active or bool(local_halt),
            "haltReason": halt_info.get("reason") or local_halt,
            "driftedServices": drifted_services,
            "waves": planned_waves,
        }

    # 4. Enforce remote halt circuit breaker
    if halt_active:
        return EXIT_HALTED, {
            "status": "halted",
            "exitCode": EXIT_HALTED,
            "host": config.host_id,
            "releaseId": release_id,
            "desiredSha": desired_sha,
            "reason": halt_info.get("reason") or "Release is halted",
            "source": "control_plane",
        }

    # Only approved/running releases are actionable.
    if release_state not in ("approved", "running"):
        return EXIT_OK, {
            "status": "not_actionable",
            "exitCode": EXIT_OK,
            "host": config.host_id,
            "releaseId": release_id,
            "releaseState": release_state,
            "desiredSha": desired_sha,
            "message": f"Release is in state '{release_state}', not approved/running",
        }

    # 5. Handle --check (read-only diff vs desired SHA)
    if config.mode == "check":
        has_drift = bool(drifted_services) or (not wave_plans and repo_drifted)
        code = EXIT_DRIFT if has_drift else EXIT_OK
        return code, {
            "status": "drifted" if has_drift else "current",
            "exitCode": code,
            "host": config.host_id,
            "releaseId": release_id,
            "desiredSha": desired_sha,
            "localHeadSha": local_head_sha,
            "driftedServices": drifted_services,
        }

    # 6. Already current on this host?
    if wave_plans and not drifted_services and not repo_drifted:
        return EXIT_OK, {
            "status": "current",
            "exitCode": EXIT_OK,
            "host": config.host_id,
            "releaseId": release_id,
            "desiredSha": desired_sha,
            "message": "All host services already reconciled at desired SHA",
        }

    if not wave_plans:
        return EXIT_OK, {
            "status": "no_host_services",
            "exitCode": EXIT_OK,
            "host": config.host_id,
            "releaseId": release_id,
            "desiredSha": desired_sha,
            "message": "No enabled service specs assigned to this host",
        }

    # 7. Check prior terminal failure receipt for this release/host (circuit breaker)
    prior_receipts = fetch_host_release_receipts(config, deps, release_id)
    if prior_receipts:
        latest_by_service: dict[str, dict[str, Any]] = {}
        for rec in prior_receipts:
            svc = str(rec.get("service") or "")
            if svc and svc not in latest_by_service:
                latest_by_service[svc] = rec
        terminal_fail = next(
            (
                rec
                for rec in latest_by_service.values()
                if str(rec.get("outcome") or "") in FAILURE_OUTCOMES
                and int(rec.get("attempt") or 1) >= config.attempt
            ),
            None,
        )
        if terminal_fail is not None:
            return EXIT_HALTED, {
                "status": "halted",
                "exitCode": EXIT_HALTED,
                "host": config.host_id,
                "releaseId": release_id,
                "desiredSha": desired_sha,
                "reason": (
                    f"Prior terminal failure receipt for service '{terminal_fail.get('service')}' "
                    f"(outcome={terminal_fail.get('outcome')}, attempt={terminal_fail.get('attempt')})"
                ),
                "source": "prior_receipt",
            }

    # 8. Single-hop self-update guard (before mutating services)
    wave_policy = release.get("wavePolicy") if isinstance(release.get("wavePolicy"), Mapping) else {}
    expected_runner_sha256 = (
        str(wave_policy.get("runnerSha256"))
        if isinstance(wave_policy.get("runnerSha256"), str)
        else None
    )
    did_self_update_or_abort, self_update_failure = maybe_self_update(
        config,
        deps,
        release_id=release_id,
        desired_sha=desired_sha,
        from_sha=local_head_sha,
        expected_runner_sha256=expected_runner_sha256,
        raw_argv=raw_argv,
        runner_version=runner_version,
    )
    if did_self_update_or_abort:
        if self_update_failure is not None:
            return EXIT_FAILED, self_update_failure
        return EXIT_OK, {
            "status": "self_updated_reexec",
            "exitCode": EXIT_OK,
            "host": config.host_id,
            "releaseId": release_id,
            "desiredSha": desired_sha,
            "nextDepth": config.reconcile_depth + 1,
        }

    # 9. Sync local git checkout to desired_sha
    sync_ok, sync_err = _sync_repo_to_sha(config, deps, desired_sha)
    if not sync_ok:
        err_msg = sync_err or f"Failed to checkout {desired_sha}"
        first_svc = _spec_name(wave_plans[0].specs[0])
        emit_receipt_batch(
            config.api_base,
            deps,
            release_id=release_id,
            host_id=config.host_id,
            attempt=config.attempt,
            wave=wave_plans[0].wave,
            runner_version=runner_version,
            services=[
                {
                    "service": first_svc,
                    "fromSha": local_head_sha,
                    "toSha": desired_sha,
                    "drainedOk": None,
                    "healthOk": False,
                    "probeOk": False,
                    "outcome": "build_failed",
                    "detailJson": {"error": err_msg},
                }
            ],
            error=err_msg,
            http_timeout_sec=config.http_timeout_sec,
        )
        halt_release(
            config.api_base,
            deps,
            release_id=release_id,
            reason=f"host={config.host_id} git checkout failed: {err_msg}",
            http_timeout_sec=config.http_timeout_sec,
        )
        return EXIT_FAILED, {
            "status": "failed",
            "exitCode": EXIT_FAILED,
            "host": config.host_id,
            "releaseId": release_id,
            "desiredSha": desired_sha,
            "error": err_msg,
            "halted": True,
        }

    # 10. Execute waves 0 -> 1 -> 2 -> 3 in topological dependency order
    executed_waves: list[dict[str, Any]] = []
    all_receipts: list[dict[str, Any]] = []

    for wp in wave_plans:
        wave_batch_attempt1: list[dict[str, Any]] = []
        wave_drain_snapshot: dict[str, Any] | None = None
        wave_failed: dict[str, Any] | None = None

        for spec in wp.specs:
            svc = _spec_name(spec)
            h_row = host_statuses.get(svc, {})
            from_sha = h_row.get("runningSha") or local_head_sha
            if from_sha and not SHA_RE.match(str(from_sha).lower()):
                from_sha = None
            elif from_sha:
                from_sha = str(from_sha).lower()

            restart_policy = str(spec.get("restartPolicy") or "halt_on_failure")

            if restart_policy == "manual":
                rec_item = {
                    "service": svc,
                    "fromSha": from_sha,
                    "toSha": desired_sha,
                    "buildMs": None,
                    "drainedOk": None,
                    "healthOk": None,
                    "probeOk": None,
                    "outcome": "skipped",
                    "detailJson": {"reason": "restart_policy=manual", "wave": wp.wave},
                }
                wave_batch_attempt1.append(rec_item)
                all_receipts.append(rec_item)
                continue

            # Drain check before stateful/inference/wave-3 restarts
            drained_ok: bool | None = None
            if service_requires_drain(spec):
                drain_meta = (
                    spec.get("drainMetadata")
                    if isinstance(spec.get("drainMetadata"), Mapping)
                    else {}
                )
                svc_drain_timeout = float(
                    drain_meta.get("timeoutSeconds") or config.drain_timeout_sec
                )
                drain_out = wait_for_drain(
                    config.api_base,
                    deps,
                    timeout_sec=svc_drain_timeout,
                    poll_interval_sec=config.drain_poll_interval_sec,
                    http_timeout_sec=config.http_timeout_sec,
                )
                wave_drain_snapshot = drain_out.snapshot
                drained_ok = drain_out.cleared
                if not drain_out.cleared:
                    rec_item = {
                        "service": svc,
                        "fromSha": from_sha,
                        "toSha": desired_sha,
                        "buildMs": None,
                        "drainedOk": False,
                        "healthOk": False,
                        "probeOk": False,
                        "outcome": "drain_timeout",
                        "detailJson": {
                            "wave": wp.wave,
                            "blockers": list(drain_out.blockers),
                            "error": drain_out.error,
                        },
                    }
                    wave_batch_attempt1.append(rec_item)
                    all_receipts.append(rec_item)
                    wave_failed = {
                        "service": svc,
                        "wave": wp.wave,
                        "outcome": "drain_timeout",
                        "error": drain_out.error or "drain timeout",
                    }
                    break

            # Attempt 1 execution
            rec1 = _execute_service_once(
                spec,
                config=config,
                deps=deps,
                from_sha=from_sha,
                desired_sha=desired_sha,
                drained_ok=drained_ok,
            )
            wave_batch_attempt1.append(rec1)
            all_receipts.append(rec1)

            if rec1["outcome"] == "pass":
                continue

            # Failure handling: retry_once vs halt_on_failure
            if restart_policy == "retry_once":
                # Flush attempt-1 batch before emitting attempt-2 retry receipt.
                emit_receipt_batch(
                    config.api_base,
                    deps,
                    release_id=release_id,
                    host_id=config.host_id,
                    attempt=config.attempt,
                    wave=wp.wave,
                    runner_version=runner_version,
                    services=wave_batch_attempt1,
                    drain=wave_drain_snapshot,
                    error=f"{svc}: {rec1['outcome']}",
                    http_timeout_sec=config.http_timeout_sec,
                )
                wave_batch_attempt1 = []

                rec2 = _execute_service_once(
                    spec,
                    config=config,
                    deps=deps,
                    from_sha=from_sha,
                    desired_sha=desired_sha,
                    drained_ok=drained_ok,
                )
                all_receipts.append(rec2)
                emit_receipt_batch(
                    config.api_base,
                    deps,
                    release_id=release_id,
                    host_id=config.host_id,
                    attempt=config.attempt + 1,
                    wave=wp.wave,
                    runner_version=runner_version,
                    services=[rec2],
                    drain=wave_drain_snapshot,
                    error=None if rec2["outcome"] == "pass" else f"{svc}: {rec2['outcome']} (retry)",
                    http_timeout_sec=config.http_timeout_sec,
                )
                if rec2["outcome"] == "pass":
                    continue

                wave_failed = {
                    "service": svc,
                    "wave": wp.wave,
                    "outcome": rec2["outcome"],
                    "error": f"retry_once exhausted for '{svc}' ({rec2['outcome']})",
                }
                break

            # Default: halt_on_failure
            wave_failed = {
                "service": svc,
                "wave": wp.wave,
                "outcome": rec1["outcome"],
                "error": f"service '{svc}' failed with outcome '{rec1['outcome']}'",
            }
            break

        # Flush remaining attempt-1 receipts for this wave
        if wave_batch_attempt1:
            emit_receipt_batch(
                config.api_base,
                deps,
                release_id=release_id,
                host_id=config.host_id,
                attempt=config.attempt,
                wave=wp.wave,
                runner_version=runner_version,
                services=wave_batch_attempt1,
                drain=wave_drain_snapshot,
                error=wave_failed["error"] if wave_failed else None,
                http_timeout_sec=config.http_timeout_sec,
            )

        executed_waves.append(
            {
                "wave": wp.wave,
                "purpose": wp.purpose,
                "services": [_spec_name(s) for s in wp.specs],
                "failed": wave_failed,
            }
        )

        if wave_failed is not None:
            halt_reason = (
                f"host={config.host_id} wave={wave_failed['wave']} "
                f"service={wave_failed['service']} outcome={wave_failed['outcome']}: "
                f"{wave_failed['error']}"
            )
            halt_release(
                config.api_base,
                deps,
                release_id=release_id,
                reason=halt_reason,
                http_timeout_sec=config.http_timeout_sec,
            )
            return EXIT_FAILED, {
                "status": "halted_on_failure",
                "exitCode": EXIT_FAILED,
                "host": config.host_id,
                "releaseId": release_id,
                "desiredSha": desired_sha,
                "failed": wave_failed,
                "halted": True,
                "haltReason": halt_reason,
                "waves": executed_waves,
                "receipts": all_receipts,
            }

    return EXIT_OK, {
        "status": "reconciled",
        "exitCode": EXIT_OK,
        "host": config.host_id,
        "releaseId": release_id,
        "desiredSha": desired_sha,
        "waves": executed_waves,
        "receipts": all_receipts,
    }


# ── CLI argument parsing & entrypoint ───────────────────────────────────────


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nexus-reconcile-host.py",
        description="Nexus fleet release host reconciler (Plan #8261681).",
    )
    mode_grp = p.add_mutually_exclusive_group()
    mode_grp.add_argument(
        "--check",
        action="store_true",
        help="Read-only diff vs desired SHA (exit 0 if current, 10 if drift).",
    )
    mode_grp.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned wave/service DAG without mutating repo, services, or receipts.",
    )
    mode_grp.add_argument(
        "--scheduled",
        action="store_true",
        help="Scheduled systemd-timer reconciliation mode (default reconcile behavior).",
    )
    p.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON output.")
    p.add_argument("--api-base", help="Override NEBULA_API_BASE (default http://localhost:3101/api).")
    p.add_argument("--repo-dir", help="Override NEXUS_REPO_DIR (default /home/codex/dev/nexus).")
    p.add_argument("--host-id", help="Override NEXUS_HOST_ID (default socket.gethostname()).")
    p.add_argument(
        "--state-dir",
        help="Override state directory for lock & halt marker (default ~/.local/state/nexus-fleet-release).",
    )
    p.add_argument("--lock-file", help="Override exclusive lock file path.")
    p.add_argument(
        "--drain-timeout",
        type=float,
        default=1800.0,
        help="Max seconds to wait for /api/fleet/drain-status before drain_timeout (default 1800).",
    )
    p.add_argument(
        "--drain-poll-interval",
        type=float,
        default=10.0,
        help="Seconds between drain-status polls (default 10).",
    )
    p.add_argument(
        "--health-interval",
        type=float,
        default=10.0,
        help="Seconds between failed health probe retries (default 10).",
    )
    p.add_argument(
        "--attempt",
        type=int,
        default=1,
        help="Base receipt attempt number (default 1).",
    )
    p.add_argument(
        "--no-self-update",
        action="store_true",
        help="Disable single-hop self-update check before wave execution.",
    )
    return p


def config_from_args(
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,
) -> ReconcileConfig:
    eff_env = os.environ if env is None else env
    api_base = resolve_api_base(eff_env, args.api_base)
    repo_dir = Path(args.repo_dir or eff_env.get("NEXUS_REPO_DIR") or DEFAULT_REPO_DIR)
    host_id = (args.host_id or eff_env.get("NEXUS_HOST_ID") or socket.gethostname()).strip()
    state_dir = Path(
        args.state_dir
        or eff_env.get("NEXUS_RECONCILE_STATE_DIR")
        or str(Path.home() / DEFAULT_STATE_DIR_REL)
    )
    lock_path = Path(args.lock_file) if args.lock_file else (state_dir / "reconcile.lock")
    halt_marker_path = state_dir / "halt.marker"

    if args.check:
        mode = "check"
    elif args.dry_run:
        mode = "dry-run"
    else:
        mode = "reconcile"

    try:
        depth = int(eff_env.get("NEXUS_RECONCILE_DEPTH") or "0")
    except ValueError:
        depth = 0

    return ReconcileConfig(
        api_base=api_base,
        repo_dir=repo_dir,
        host_id=host_id,
        state_dir=state_dir,
        lock_path=lock_path,
        halt_marker_path=halt_marker_path,
        mode=mode,
        scheduled=bool(args.scheduled),
        as_json=bool(args.as_json),
        drain_timeout_sec=max(0.0, float(args.drain_timeout)),
        drain_poll_interval_sec=max(0.1, float(args.drain_poll_interval)),
        health_interval_sec=max(0.0, float(args.health_interval)),
        reconcile_depth=depth,
        allow_self_update=not bool(args.no_self_update),
        attempt=max(1, int(args.attempt)),
    )


def _render_human(summary: Mapping[str, Any]) -> str:
    status = summary.get("status", "unknown")
    host = summary.get("host", "?")
    rel_id = summary.get("releaseId")
    sha = summary.get("desiredSha")
    lines = [f"[nexus-reconcile-host] host={host} status={status}"]
    if rel_id:
        lines.append(f"  release={rel_id} desiredSha={sha or '-'}")
    if status == "dry_run":
        for w in summary.get("waves") or []:
            svcs = ", ".join(s["service"] for s in w.get("services") or [])
            lines.append(f"  wave {w['wave']} ({w['purpose']}): {svcs}")
    if summary.get("driftedServices"):
        names = ", ".join(d["service"] for d in summary["driftedServices"])
        lines.append(f"  drifted: {names}")
    if summary.get("haltReason") or summary.get("reason"):
        lines.append(f"  reason: {summary.get('haltReason') or summary.get('reason')}")
    if summary.get("error"):
        lines.append(f"  error: {summary['error']}")
    if summary.get("message"):
        lines.append(f"  {summary['message']}")
    return "\n".join(lines)


def main(
    argv: Sequence[str] | None = None,
    deps: ReconcileDeps | None = None,
) -> int:
    load_fleet_env_defaults()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_arg_parser()
    args = parser.parse_args(raw_argv)
    config = config_from_args(args)
    code, summary = reconcile_host(config, deps=deps, raw_argv=raw_argv)
    if config.as_json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(_render_human(summary))
    return code


if __name__ == "__main__":
    sys.exit(main())
