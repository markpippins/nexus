#!/usr/bin/env python3
"""nexus-promote-release.py — Operator CLI for "Promote main to the lab".

Plan #8261681 (Slice 1, Part B). Zero third-party dependencies (Python 3 stdlib only),
zero SSH, and zero hardcoded host lists or host counts.

Workflow:
  1. Load optional defaults from `~/.config/nexus/fleet.env` (disabled by
     `NEXUS_NO_FLEET_ENV=1`; explicit env vars and CLI flags always win).
  2. Support direct `--halt <release_id>` and `--rollback <release_id>` actions.
  3. Resolve target SHA (`--sha <sha>` or `git rev-parse origin/<branch>`).
  4. Verify CI status on that exact SHA (optional `gh` check; skipped gracefully
     when `--ci-run-id` or `--skip-ci-check` is provided, or when `gh` is absent).
  5. Check `GET /api/fleet/release-status?releaseId=current`:
     - If desired SHA is already reconciled/succeeded -> idempotent no-op exit 0!
     - If halted -> exit 2.
  6. Create & promote via `POST /api/fleet/releases` +
     `POST /api/fleet/releases/:id/promote` with deterministic `Idempotency-Key`.
  7. Poll `GET /api/fleet/release-status?releaseId=<id>` until:
     - All discovered hosts healthy / release succeeded -> exit 0
     - Release halted or failed -> exit 2
     - Timeout exceeded -> exit 3
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import getpass
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, MutableMapping, Sequence
import urllib.error
import urllib.parse
import urllib.request

# ── Constants & exit codes ──────────────────────────────────────────────────

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_HALTED_OR_FAILED = 2
EXIT_TIMEOUT = 3

DEFAULT_API_BASE = "http://localhost:3101/api"
DEFAULT_REPO_DIR = "/home/codex/dev/nexus"
DEFAULT_REPOSITORY = "markpippins/nexus"
DEFAULT_BRANCH = "main"
DEFAULT_REASON = "Promote main to the lab"

SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
MIGRATION_LABEL_RE = re.compile(r"^V[0-9]+__[A-Za-z0-9_.-]+$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

# ── fleet.env loader (mirrors bin/freebuff-boot.py) ─────────────────────────

_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_DOUBLE_QUOTED_RE = re.compile(r'^"((?:\\.|[^"\\])*)"(?:\s*(?:#.*)?)?$')
_SINGLE_QUOTED_RE = re.compile(r"^'([^']*)'(?:\s*(?:#.*)?)?$")
_BRACE_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?-)([^{}]*))?\}")
_SIMPLE_VAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


def _expand_fleet_value(raw: str, env: Mapping[str, str]) -> str:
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
    """Populate env defaults from ~/.config/nexus/fleet.env (optional)."""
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


# ── Models & injectable seams ───────────────────────────────────────────────


class PromoteError(Exception):
    """Operational error during release promotion."""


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


@dataclass(frozen=True)
class CiCheckResult:
    ok: bool
    state: str  # "pass" | "skipped" | "failed" | "pending" | "missing"
    run_id: str | None = None
    detail: str = ""


@dataclass
class PromoteConfig:
    api_base: str
    repo_dir: Path
    repository: str = DEFAULT_REPOSITORY
    branch: str = DEFAULT_BRANCH
    sha: str | None = None
    min_migration: str | None = None
    reason: str = DEFAULT_REASON
    approved_by: str = "operator"
    ci_run_id: str | None = None
    skip_ci_check: bool = False
    check_only: bool = False
    no_wait: bool = False
    timeout_sec: float = 1800.0
    poll_interval_sec: float = 10.0
    http_timeout_sec: float = 15.0
    halt_release_id: str | None = None
    rollback_release_id: str | None = None
    target_sha: str | None = None
    target_release_id: str | None = None
    as_json: bool = False


def _validate_http_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported or invalid HTTP URL: {url!r}")
    return url


def _safe_json_loads(text: str) -> Any:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


class UrllibHttpClient:
    """Stdlib-only HTTP JSON client with bounded timeouts and idempotent retries."""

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
                    return HttpResponse(status=status, data=_safe_json_loads(text), text=text)
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
                if status >= 500 and attempt_idx < max_attempts:
                    self._backoff(attempt_idx)
                    continue
                return HttpResponse(status=status, data=_safe_json_loads(text), text=text)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt_idx < max_attempts:
                    self._backoff(attempt_idx)
                    continue
                raise PromoteError(f"{upper_method} {url} failed: {exc}") from exc

        raise PromoteError(f"{upper_method} {url} failed: {last_err}")

    def _backoff(self, attempt_idx: int) -> None:
        jitter = random.uniform(0.0, 0.25)
        self.sleep_fn(min(10.0, self.base_backoff_sec * (2 ** (attempt_idx - 1)) + jitter))


def default_git_runner(
    args: Sequence[str],
    repo_dir: Path,
    timeout: float = 60.0,
) -> CommandResult:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            check=False,
        )
        return CommandResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return CommandResult(returncode=1, stdout="", stderr=str(exc))


def default_ci_checker(repository: str, sha: str, branch: str) -> CiCheckResult:
    """Verify GitHub Actions CI status on exact SHA via `gh` CLI (optional)."""
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return CiCheckResult(
            ok=True,
            state="skipped",
            run_id=None,
            detail="gh CLI not found; CI check skipped gracefully",
        )
    try:
        proc = subprocess.run(
            [
                gh_bin,
                "run",
                "list",
                "--repo",
                repository,
                "--commit",
                sha,
                "--json",
                "databaseId,status,conclusion,name",
                "--limit",
                "20",
            ],
            capture_output=True,
            text=True,
            timeout=30.0,
            shell=False,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return CiCheckResult(ok=False, state="failed", detail=f"gh invocation failed: {exc}")

    if proc.returncode != 0:
        return CiCheckResult(
            ok=False,
            state="failed",
            detail=f"gh run list exited {proc.returncode}: {proc.stderr.strip()}",
        )

    runs = _safe_json_loads(proc.stdout)
    if not isinstance(runs, list) or not runs:
        return CiCheckResult(
            ok=False,
            state="missing",
            detail=f"No CI runs found for {repository}@{sha}",
        )

    failed_runs = [
        r
        for r in runs
        if isinstance(r, dict)
        and str(r.get("conclusion") or "").lower() in ("failure", "timed_out", "action_required", "cancelled")
    ]
    if failed_runs:
        names = ", ".join(str(r.get("name") or r.get("databaseId")) for r in failed_runs)
        return CiCheckResult(
            ok=False,
            state="failed",
            detail=f"CI failed on {sha}: {names}",
        )

    in_progress = [
        r
        for r in runs
        if isinstance(r, dict) and str(r.get("status") or "").lower() != "completed"
    ]
    if in_progress:
        names = ", ".join(str(r.get("name") or r.get("databaseId")) for r in in_progress)
        return CiCheckResult(
            ok=False,
            state="pending",
            detail=f"CI still in progress on {sha}: {names}",
        )

    passed = [
        r
        for r in runs
        if isinstance(r, dict) and str(r.get("conclusion") or "").lower() == "success"
    ]
    if not passed:
        return CiCheckResult(
            ok=False,
            state="missing",
            detail=f"No successful CI runs found for {sha}",
        )

    run_id = str(passed[0].get("databaseId") or "") or None
    return CiCheckResult(ok=True, state="pass", run_id=run_id, detail="CI verified via gh")


@dataclass
class PromoteDeps:
    http_client: Any = field(default_factory=UrllibHttpClient)
    git_runner: Callable[..., CommandResult] = default_git_runner
    ci_checker: Callable[[str, str, str], CiCheckResult] = default_ci_checker
    sleep_fn: Callable[[float], None] = time.sleep
    now_fn: Callable[[], float] = time.monotonic


# ── Helpers ─────────────────────────────────────────────────────────────────


def _short_hash(parts: Sequence[str]) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:16]


def _normalize_sha(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip().lower()
    return s if SHA_RE.match(s) else None


def _is_release_fully_reconciled(status_payload: Mapping[str, Any]) -> bool:
    release = status_payload.get("release")
    running = status_payload.get("running")
    halt = status_payload.get("halt")
    if isinstance(halt, Mapping) and halt.get("active"):
        return False
    if not isinstance(release, Mapping):
        return False
    rel_state = str(release.get("state") or "").lower()
    if rel_state == "succeeded":
        return True
    if not isinstance(running, Mapping):
        return False
    desired_hosts = int(running.get("desiredHosts") or 0)
    healthy_hosts = int(running.get("healthyHosts") or 0)
    failed_hosts = int(running.get("failedHosts") or 0)
    run_state = str(running.get("state") or "").upper()
    return run_state == "RUNNING" and desired_hosts > 0 and healthy_hosts >= desired_hosts and failed_hosts == 0


def _is_release_halted_or_failed(status_payload: Mapping[str, Any]) -> tuple[bool, str | None]:
    release = status_payload.get("release")
    running = status_payload.get("running")
    halt = status_payload.get("halt")

    if isinstance(halt, Mapping) and halt.get("active"):
        return True, str(halt.get("reason") or "Release halted")
    if isinstance(release, Mapping):
        rel_state = str(release.get("state") or "").lower()
        if rel_state in ("halted", "failed", "cancelled"):
            return True, f"Release entered state '{rel_state}'"
    if isinstance(running, Mapping):
        run_state = str(running.get("state") or "").upper()
        failed_hosts = int(running.get("failedHosts") or 0)
        if run_state in ("HALTED", "FAILED") or failed_hosts > 0:
            return True, f"Fleet running state={run_state} failedHosts={failed_hosts}"
    return False, None


def _poll_release_status(
    config: PromoteConfig,
    deps: PromoteDeps,
    release_id: str,
) -> tuple[int, dict[str, Any]]:
    url = f"{config.api_base}/fleet/release-status?{urllib.parse.urlencode({'releaseId': release_id})}"
    deadline = deps.now_fn() + max(0.0, config.timeout_sec)
    last_payload: dict[str, Any] = {}

    while True:
        resp = deps.http_client.request("GET", url, timeout=config.http_timeout_sec)
        if resp.status != 200 or not isinstance(resp.data, dict):
            return EXIT_ERROR, {
                "status": "api_error",
                "exitCode": EXIT_ERROR,
                "releaseId": release_id,
                "error": f"GET /fleet/release-status returned HTTP {resp.status}: {resp.text[:300]}",
            }
        last_payload = resp.data

        halted_or_failed, reason = _is_release_halted_or_failed(last_payload)
        if halted_or_failed:
            return EXIT_HALTED_OR_FAILED, {
                "status": "halted_or_failed",
                "exitCode": EXIT_HALTED_OR_FAILED,
                "releaseId": release_id,
                "reason": reason,
                "running": last_payload.get("running"),
                "halt": last_payload.get("halt"),
            }

        if _is_release_fully_reconciled(last_payload):
            return EXIT_OK, {
                "status": "succeeded",
                "exitCode": EXIT_OK,
                "releaseId": release_id,
                "release": last_payload.get("release"),
                "running": last_payload.get("running"),
            }

        remaining = deadline - deps.now_fn()
        if remaining <= 0:
            return EXIT_TIMEOUT, {
                "status": "timeout",
                "exitCode": EXIT_TIMEOUT,
                "releaseId": release_id,
                "timeoutSec": config.timeout_sec,
                "running": last_payload.get("running"),
            }
        deps.sleep_fn(min(config.poll_interval_sec, remaining))


# ── Operator actions ────────────────────────────────────────────────────────


def _handle_halt(config: PromoteConfig, deps: PromoteDeps) -> tuple[int, dict[str, Any]]:
    rel_id = (config.halt_release_id or "").strip()
    if not UUID_RE.match(rel_id):
        return EXIT_ERROR, {
            "status": "validation_failed",
            "exitCode": EXIT_ERROR,
            "error": f"--halt requires a valid release UUID, got {rel_id!r}",
        }
    reason = config.reason.strip() or "Operator requested halt"
    idem_key = f"halt:{rel_id}:{_short_hash([reason])}"
    resp = deps.http_client.request(
        "POST",
        f"{config.api_base}/fleet/releases/{urllib.parse.quote(rel_id, safe='')}/halt",
        body={"reason": reason},
        headers={"Idempotency-Key": idem_key},
        timeout=config.http_timeout_sec,
    )
    if resp.status not in (200, 201) or not isinstance(resp.data, dict):
        return EXIT_ERROR, {
            "status": "halt_failed",
            "exitCode": EXIT_ERROR,
            "releaseId": rel_id,
            "httpStatus": resp.status,
            "error": (resp.data or {}).get("message") if isinstance(resp.data, dict) else resp.text[:300],
        }
    return EXIT_OK, {
        "status": "halted",
        "exitCode": EXIT_OK,
        "releaseId": rel_id,
        "release": resp.data,
    }


def _handle_rollback(config: PromoteConfig, deps: PromoteDeps) -> tuple[int, dict[str, Any]]:
    rel_id = (config.rollback_release_id or "").strip()
    if not UUID_RE.match(rel_id):
        return EXIT_ERROR, {
            "status": "validation_failed",
            "exitCode": EXIT_ERROR,
            "error": f"--rollback requires a valid release UUID, got {rel_id!r}",
        }
    payload: dict[str, Any] = {
        "requestedBy": config.approved_by,
        "approvedBy": config.approved_by,
        "autoApprove": True,
        "reason": config.reason.strip() or f"Operator rollback of {rel_id}",
    }
    if config.target_sha:
        norm = _normalize_sha(config.target_sha)
        if not norm:
            return EXIT_ERROR, {
                "status": "validation_failed",
                "exitCode": EXIT_ERROR,
                "error": f"--target-sha must be a 7-64 char hex SHA, got {config.target_sha!r}",
            }
        payload["targetSha"] = norm
    if config.target_release_id:
        if not UUID_RE.match(config.target_release_id.strip()):
            return EXIT_ERROR, {
                "status": "validation_failed",
                "exitCode": EXIT_ERROR,
                "error": f"--target-release-id must be a valid UUID, got {config.target_release_id!r}",
            }
        payload["targetReleaseId"] = config.target_release_id.strip()

    idem_key = f"rollback:{rel_id}:{payload.get('targetSha') or payload.get('targetReleaseId') or 'previous'}"
    resp = deps.http_client.request(
        "POST",
        f"{config.api_base}/fleet/releases/{urllib.parse.quote(rel_id, safe='')}/rollback",
        body=payload,
        headers={"Idempotency-Key": idem_key},
        timeout=config.http_timeout_sec,
    )
    if resp.status not in (200, 201) or not isinstance(resp.data, dict):
        return EXIT_ERROR, {
            "status": "rollback_failed",
            "exitCode": EXIT_ERROR,
            "releaseId": rel_id,
            "httpStatus": resp.status,
            "error": (resp.data or {}).get("message") if isinstance(resp.data, dict) else resp.text[:300],
        }

    new_id = str(resp.data.get("id") or resp.data.get("releaseId") or "")
    if config.no_wait or not new_id:
        return EXIT_OK, {
            "status": "rollback_promoted",
            "exitCode": EXIT_OK,
            "sourceReleaseId": rel_id,
            "releaseId": new_id,
            "release": resp.data,
        }

    code, poll_summary = _poll_release_status(config, deps, new_id)
    poll_summary["sourceReleaseId"] = rel_id
    return code, poll_summary


def promote_release(
    config: PromoteConfig,
    deps: PromoteDeps | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute the operator promote/halt/rollback workflow."""
    eff_deps = deps or PromoteDeps()

    try:
        if config.halt_release_id:
            return _handle_halt(config, eff_deps)
        if config.rollback_release_id:
            return _handle_rollback(config, eff_deps)

        # 1. Validate optional min_migration label
        if config.min_migration and not MIGRATION_LABEL_RE.match(config.min_migration.strip()):
            return EXIT_ERROR, {
                "status": "validation_failed",
                "exitCode": EXIT_ERROR,
                "error": f"--min-migration must match ^V[0-9]+__[A-Za-z0-9_.-]+$, got {config.min_migration!r}",
            }

        # 2. Resolve target SHA
        if config.sha:
            sha = _normalize_sha(config.sha)
            if not sha:
                return EXIT_ERROR, {
                    "status": "validation_failed",
                    "exitCode": EXIT_ERROR,
                    "error": f"--sha must be a 7-64 char hex SHA, got {config.sha!r}",
                }
        else:
            ref = f"origin/{config.branch}"
            git_res = eff_deps.git_runner(["rev-parse", "--verify", f"{ref}^{{commit}}"], config.repo_dir)
            sha = _normalize_sha(git_res.stdout) if git_res.returncode == 0 else None
            if not sha:
                return EXIT_ERROR, {
                    "status": "git_error",
                    "exitCode": EXIT_ERROR,
                    "error": f"Failed to resolve {ref} in {config.repo_dir}: {git_res.stderr.strip()}",
                }

        # 3. Verify CI status on exact SHA
        ci_run_id = config.ci_run_id
        ci_result: CiCheckResult
        if ci_run_id:
            ci_result = CiCheckResult(
                ok=True,
                state="skipped",
                run_id=ci_run_id,
                detail="Using operator-supplied --ci-run-id",
            )
        elif config.skip_ci_check:
            ci_result = CiCheckResult(
                ok=True,
                state="skipped",
                run_id=None,
                detail="CI check skipped via --skip-ci-check",
            )
        else:
            ci_result = eff_deps.ci_checker(config.repository, sha, config.branch)
            if not ci_result.ok:
                return EXIT_ERROR, {
                    "status": "ci_failed",
                    "exitCode": EXIT_ERROR,
                    "sha": sha,
                    "ci": {
                        "state": ci_result.state,
                        "runId": ci_result.run_id,
                        "detail": ci_result.detail,
                    },
                    "error": ci_result.detail or f"CI verification failed for {sha}",
                }
            ci_run_id = ci_result.run_id

        # 4. Check current fleet status for idempotent already-current no-op
        cur_resp = eff_deps.http_client.request(
            "GET",
            f"{config.api_base}/fleet/release-status?releaseId=current",
            timeout=config.http_timeout_sec,
        )
        if cur_resp.status != 200 or not isinstance(cur_resp.data, dict):
            return EXIT_ERROR, {
                "status": "api_error",
                "exitCode": EXIT_ERROR,
                "sha": sha,
                "error": f"GET /fleet/release-status returned HTTP {cur_resp.status}: {cur_resp.text[:300]}",
            }

        cur_data = cur_resp.data
        cur_release = cur_data.get("release") if isinstance(cur_data.get("release"), Mapping) else None
        if cur_release and str(cur_release.get("desiredSha") or "").lower() == sha:
            cur_id = str(cur_release.get("id") or "")
            if _is_release_fully_reconciled(cur_data):
                return EXIT_OK, {
                    "status": "already-reconciled",
                    "exitCode": EXIT_OK,
                    "releaseId": cur_id,
                    "sha": sha,
                    "ci": {"state": ci_result.state, "runId": ci_run_id, "detail": ci_result.detail},
                    "running": cur_data.get("running"),
                    "message": "already-reconciled",
                }
            halted, halt_reason = _is_release_halted_or_failed(cur_data)
            if halted:
                return EXIT_HALTED_OR_FAILED, {
                    "status": "halted",
                    "exitCode": EXIT_HALTED_OR_FAILED,
                    "releaseId": cur_id,
                    "sha": sha,
                    "reason": halt_reason,
                }
            cur_state = str(cur_release.get("state") or "").lower()
            if cur_state in ("approved", "running"):
                if config.check_only or config.no_wait:
                    return EXIT_OK, {
                        "status": "already_active",
                        "exitCode": EXIT_OK,
                        "releaseId": cur_id,
                        "releaseState": cur_state,
                        "sha": sha,
                        "running": cur_data.get("running"),
                    }
                return _poll_release_status(config, eff_deps, cur_id)

        if config.check_only:
            return EXIT_OK, {
                "status": "check_only",
                "exitCode": EXIT_OK,
                "sha": sha,
                "repository": config.repository,
                "branch": config.branch,
                "ci": {"state": ci_result.state, "runId": ci_run_id, "detail": ci_result.detail},
                "currentRelease": cur_release,
                "running": cur_data.get("running"),
            }

        # 5. Create release (deterministic Idempotency-Key)
        create_key = f"release:{config.repository}:{config.branch}:{sha}"
        create_body: dict[str, Any] = {
            "source": {
                "repository": config.repository,
                "branch": config.branch,
                "sha": sha,
            },
            "mergedSha": sha,
            "desiredSha": sha,
            "releaseKey": f"{config.branch}@{sha[:12]}",
            "requestedBy": config.approved_by,
            "reason": config.reason,
        }
        if config.min_migration:
            create_body["minMigrationLabel"] = config.min_migration.strip()
        if ci_run_id:
            create_body["ciRunId"] = ci_run_id

        create_resp = eff_deps.http_client.request(
            "POST",
            f"{config.api_base}/fleet/releases",
            body=create_body,
            headers={"Idempotency-Key": create_key},
            timeout=config.http_timeout_sec,
        )
        if create_resp.status not in (200, 201) or not isinstance(create_resp.data, dict):
            return EXIT_ERROR, {
                "status": "create_failed",
                "exitCode": EXIT_ERROR,
                "sha": sha,
                "httpStatus": create_resp.status,
                "error": (create_resp.data or {}).get("message")
                if isinstance(create_resp.data, dict)
                else create_resp.text[:300],
            }

        rel = create_resp.data
        release_id = str(rel.get("id") or rel.get("releaseId") or "")
        rel_state = str(rel.get("state") or "").lower()
        if not release_id:
            return EXIT_ERROR, {
                "status": "create_failed",
                "exitCode": EXIT_ERROR,
                "sha": sha,
                "error": "POST /fleet/releases response missing release id",
            }
        if rel_state == "halted":
            return EXIT_HALTED_OR_FAILED, {
                "status": "halted",
                "exitCode": EXIT_HALTED_OR_FAILED,
                "releaseId": release_id,
                "sha": sha,
                "reason": rel.get("haltedReason") or "Release is halted",
            }

        # 6. Promote release if still draft
        if rel_state == "draft":
            promote_key = f"promote:{release_id}:{sha}"
            promote_body: dict[str, Any] = {
                "approvedBy": config.approved_by,
                "expectedSourceSha": sha,
                "dryRun": False,
            }
            if config.min_migration:
                promote_body["minMigrationLabel"] = config.min_migration.strip()
            if ci_run_id:
                promote_body["ciRunId"] = ci_run_id

            prom_resp = eff_deps.http_client.request(
                "POST",
                f"{config.api_base}/fleet/releases/{urllib.parse.quote(release_id, safe='')}/promote",
                body=promote_body,
                headers={"Idempotency-Key": promote_key},
                timeout=config.http_timeout_sec,
            )
            if prom_resp.status not in (200, 201) or not isinstance(prom_resp.data, dict):
                err_code = prom_resp.data.get("error") if isinstance(prom_resp.data, dict) else None
                err_msg = (
                    prom_resp.data.get("message")
                    if isinstance(prom_resp.data, dict)
                    else prom_resp.text[:300]
                )
                exit_code = EXIT_HALTED_OR_FAILED if err_code == "halted" else EXIT_ERROR
                return exit_code, {
                    "status": "promote_failed",
                    "exitCode": exit_code,
                    "releaseId": release_id,
                    "sha": sha,
                    "httpStatus": prom_resp.status,
                    "errorCode": err_code,
                    "error": err_msg,
                }
            rel = prom_resp.data

        if config.no_wait:
            return EXIT_OK, {
                "status": "promoted",
                "exitCode": EXIT_OK,
                "releaseId": release_id,
                "sha": sha,
                "ci": {"state": ci_result.state, "runId": ci_run_id, "detail": ci_result.detail},
                "release": rel,
            }

        # 7. Poll GET /api/fleet/release-status until complete / halted / timeout
        return _poll_release_status(config, eff_deps, release_id)
    except PromoteError as exc:
        return EXIT_ERROR, {
            "status": "api_error",
            "exitCode": EXIT_ERROR,
            "error": str(exc),
        }


# ── CLI argument parsing & entrypoint ───────────────────────────────────────


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nexus-promote-release.py",
        description='Operator CLI for "Promote main to the lab" (Plan #8261681).',
    )
    p.add_argument("--sha", help="Target git SHA (defaults to origin/<branch>).")
    p.add_argument("--repository", default=DEFAULT_REPOSITORY, help=f"Git repository (default {DEFAULT_REPOSITORY}).")
    p.add_argument("--branch", default=DEFAULT_BRANCH, help=f"Git branch (default {DEFAULT_BRANCH}).")
    p.add_argument("--min-migration", help="Required Wave-0 migration label (e.g. V246__deploy_release_control_plane).")
    p.add_argument("--reason", default=DEFAULT_REASON, help="Release, halt, or rollback reason.")
    p.add_argument("--approved-by", help="Operator identity for approval/request attribution.")
    p.add_argument("--ci-run-id", help="Verified CI run ID (skips gh check when provided).")
    p.add_argument("--skip-ci-check", action="store_true", help="Skip external gh CI verification.")
    p.add_argument("--check-only", action="store_true", help="Check SHA/CI/fleet status without mutating.")
    p.add_argument("--no-wait", action="store_true", help="Return after promotion without polling fleet convergence.")
    p.add_argument("--timeout", type=float, default=1800.0, help="Poll timeout in seconds (default 1800).")
    p.add_argument("--poll-interval", type=float, default=10.0, help="Poll interval in seconds (default 10).")

    action_grp = p.add_mutually_exclusive_group()
    action_grp.add_argument("--halt", dest="halt_release_id", help="Halt an active release UUID.")
    action_grp.add_argument("--rollback", dest="rollback_release_id", help="Roll back a release UUID.")

    p.add_argument("--target-sha", help="Optional explicit target SHA for --rollback.")
    p.add_argument("--target-release-id", help="Optional target release UUID for --rollback.")
    p.add_argument("--api-base", help="Override NEBULA_API_BASE (default http://localhost:3101/api).")
    p.add_argument("--repo-dir", help="Override NEXUS_REPO_DIR (default /home/codex/dev/nexus).")
    p.add_argument("--json", dest="as_json", action="store_true", help="Emit structured JSON output.")
    return p


def config_from_args(
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,
) -> PromoteConfig:
    eff_env = os.environ if env is None else env
    api_base = resolve_api_base(eff_env, args.api_base)
    repo_dir = Path(args.repo_dir or eff_env.get("NEXUS_REPO_DIR") or DEFAULT_REPO_DIR)
    try:
        default_actor = eff_env.get("NEXUS_OPERATOR") or getpass.getuser() or "operator"
    except Exception:
        default_actor = "operator"

    return PromoteConfig(
        api_base=api_base,
        repo_dir=repo_dir,
        repository=args.repository,
        branch=args.branch,
        sha=args.sha,
        min_migration=args.min_migration,
        reason=args.reason,
        approved_by=(args.approved_by or default_actor).strip() or "operator",
        ci_run_id=args.ci_run_id,
        skip_ci_check=bool(args.skip_ci_check),
        check_only=bool(args.check_only),
        no_wait=bool(args.no_wait),
        timeout_sec=max(0.0, float(args.timeout)),
        poll_interval_sec=max(0.1, float(args.poll_interval)),
        halt_release_id=args.halt_release_id,
        rollback_release_id=args.rollback_release_id,
        target_sha=args.target_sha,
        target_release_id=args.target_release_id,
        as_json=bool(args.as_json),
    )


def _render_human(summary: Mapping[str, Any]) -> str:
    status = summary.get("status", "unknown")
    rel_id = summary.get("releaseId")
    sha = summary.get("sha")
    lines = [f"[nexus-promote-release] status={status}"]
    if rel_id or sha:
        lines.append(f"  release={rel_id or '-'} sha={sha or '-'}")
    running = summary.get("running")
    if isinstance(running, Mapping):
        lines.append(
            f"  fleet: state={running.get('state')} "
            f"healthy={running.get('healthyHosts', 0)}/{running.get('desiredHosts', 0)} "
            f"failed={running.get('failedHosts', 0)}"
        )
    if summary.get("reason"):
        lines.append(f"  reason: {summary['reason']}")
    if summary.get("error"):
        lines.append(f"  error: {summary['error']}")
    if summary.get("message"):
        lines.append(f"  {summary['message']}")
    return "\n".join(lines)


def main(
    argv: Sequence[str] | None = None,
    deps: PromoteDeps | None = None,
) -> int:
    load_fleet_env_defaults()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_arg_parser()
    args = parser.parse_args(raw_argv)
    config = config_from_args(args)
    code, summary = promote_release(config, deps=deps)
    if config.as_json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(_render_human(summary))
    return code


if __name__ == "__main__":
    sys.exit(main())
