#!/usr/bin/env python3
"""workrequest_lane.py — scheduled CLI lane for job-bound WorkRequest claims.

Implements planner plan c85fe1ea (architect ruling 5c2f1432, APPROVE):
one scheduled lane claims a role-targeted WorkRequest through the SQL
authority (resolution.work_request_claim_next), dispatches it through
harness-srv /run-direct with the claim id so harness-srv binds the durable
harness job before the child starts, and lets the completing agent write a
typed outcome through the nebula-srv work-request outcome route.

The lane does not read or write nebula.implementation_plans, vision.tickets,
or execution.requests. Existing plan and ticket pipeline checks are untouched.

Invocation (systemd user timer, once per minute):

    cd /home/codex/dev/nexus/python && \
    PYTHONPATH=/home/codex/dev/nexus/python \
    CONDUIT_PG_DSN=postgresql://pguser:pgpass@localhost:5432/nexus \
    python3 -m tackle.workrequest_lane tick

psycopg2 is imported lazily in connect() so the pure helpers and hermetic tests
also run on interpreters without psycopg2.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import re
import shlex
import subprocess
from urllib.parse import urlsplit
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable

_log = logging.getLogger("workrequest-lane")

DEFAULT_PROJECT_DIR = "/home/codex/dev/nexus"
DEFAULT_TIMEOUT_MS = 600_000
DEFAULT_LEASE_SECONDS = 900
DEFAULT_HARNESS_URL = os.environ.get("HARNESS_SRV_URL", "http://localhost:3420")
DEFAULT_OUTCOME_TYPES = ("completed", "blocked", "failed")
DEFAULT_MAX_CLAIMS_PER_ROLE_PER_TICK = 4
DEFAULT_MAX_CLAIMS_PER_TICK = 6
DEFAULT_BASE_REF = "origin/main"
WORKTREE_ISOLATED_ROLES = frozenset({"engineer", "builder", "devops", "architect", "tester"})
_SLUG_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_-]+")

LOAD_LANES_SQL = """
    SELECT id, role, enabled, project_dir, timeout_ms, lease_seconds
      FROM tackle.workrequest_lane
     WHERE enabled = true
     ORDER BY id ASC
"""

EXPIRED_CLAIMS_SQL = """
    SELECT id AS claim_id, request_id,
           'lease_expired'::text AS reason
      FROM resolution.work_request_claim
     WHERE state = 'ACTIVE'
       AND lease_expires_at <= %s::timestamptz
     ORDER BY claimed_at ASC, id ASC
"""

TERMINAL_JOB_CLAIMS_SQL = """
    SELECT c.id AS claim_id,
           c.request_id,
           CASE j.state
             WHEN 'failed'    THEN 'job_failed'
             WHEN 'timed_out' THEN 'job_timed_out'
             WHEN 'cancelled' THEN 'job_cancelled'
             ELSE 'no_outcome'
           END AS reason
      FROM resolution.work_request_claim c
      JOIN nebula.harness_jobs j ON j.job_id = c.harness_job_id
     WHERE c.state = 'ACTIVE'
       AND j.state IN ('completed', 'failed', 'timed_out', 'cancelled')
     ORDER BY c.claimed_at ASC, c.id ASC
"""

CLAIM_NEXT_SQL = """
    SELECT claim_id, request_id, role, title, description, context,
           constraints, request_kind, prior_business_status, lease_expires_at
      FROM resolution.work_request_claim_next(%s, %s)
"""

RELEASE_CLAIM_SQL = """
    SELECT resolution.work_request_claim_release(%s::uuid, %s)
"""

# Single-flight advisory lock shared by every tick caller (both the lane timer
# and the agent-scheduler timer). Session-scoped: the holder unlocks in finally.
TICK_LOCK_SQL = (
    "SELECT pg_try_advisory_lock(hashtext('tackle.workrequest_lane.tick')) AS acquired"
)
TICK_UNLOCK_SQL = (
    "SELECT pg_advisory_unlock(hashtext('tackle.workrequest_lane.tick'))"
)

# Context keys that may name a registered Tackle task for this WorkRequest.
# The task supplies the instructions and acceptance contract; the
# WorkRequest supplies the subject, objective, and evidence.
TASK_SLUG_KEYS = ("tackle_task_slug", "task_slug")

RESOLVE_TASK_SQL = """
    SELECT t.task_slug, t.role, t.active, t.acceptance_criteria,
           p.id AS prompt_id, p.slug AS prompt_slug,
           p.version AS prompt_version, p.title AS prompt_title,
           p.body_md AS prompt_body,
           (SELECT max(p2.version)
              FROM tackle.prompts p2
             WHERE p2.role = p.role AND p2.slug = p.slug) AS latest_prompt_version
      FROM tackle.tasks t
      JOIN tackle.prompts p ON p.id = t.prompt_id
     WHERE t.task_slug = %s
"""

ADMISSION_LIMITS_SQL = """
    SELECT dimension, dimension_key, max_active, reserved, enabled
      FROM resolution.admission_limit
     WHERE enabled = true
       AND (
             (dimension = 'global' AND dimension_key = '*')
          OR (dimension = 'role' AND dimension_key IN (%s, '*'))
       )
"""

ADMISSION_ACTIVE_COUNTS_SQL = """
    SELECT count(*)::int AS global_active,
           count(*) FILTER (WHERE role = %s)::int AS role_active
      FROM resolution.work_request_admission_active()
"""

CHECK_ROLE_LEASE_SQL = """
    SELECT id, role, channel, model, budget_units, consumed_units, window_end, expires_at
      FROM tackle.role_leases
     WHERE role = %s
       AND scope = %s
       AND status = 'ACTIVE'
       AND COALESCE(expires_at, window_end) > NOW()
     ORDER BY (budget_units IS NULL OR consumed_units < budget_units) DESC,
              COALESCE(expires_at, window_end) DESC
     LIMIT 1
"""

CONSUME_ROLE_LEASE_SQL = """
    UPDATE tackle.role_leases
       SET consumed_units = consumed_units + 1,
           updated_at = NOW()
     WHERE id = %s::uuid
       AND role = %s
       AND scope = %s
       AND status = 'ACTIVE'
       AND COALESCE(expires_at, window_end) > NOW()
       AND (budget_units IS NULL OR consumed_units < budget_units)
    RETURNING id, role, channel, model, consumed_units, budget_units, window_end
"""

EXHAUST_ROLE_LEASE_SQL = """
    UPDATE tackle.role_leases
       SET status = 'RELEASED',
           released_at = NOW(),
           release_reason = 'exhausted',
           updated_at = NOW()
     WHERE id = %s::uuid
       AND role = %s
       AND scope = %s
       AND status = 'ACTIVE'
    RETURNING id
"""


def connect(dsn: str | None = None):
    """Open a PostgreSQL connection with the scheduler DSN convention."""
    resolved = dsn or os.environ.get("CONDUIT_PG_DSN")
    if not resolved:
        raise RuntimeError("CONDUIT_PG_DSN must be set")
    import psycopg2  # lazy: hermetic imports must not require psycopg2

    conn = psycopg2.connect(resolved)
    conn.autocommit = True
    return conn


# ── Small DB helpers (cursor semantics match psycopg2) ─────────────────────

def _names(cur) -> list[str]:
    out: list[str] = []
    for desc in cur.description or []:
        if hasattr(desc, "name"):
            out.append(desc.name)
        elif isinstance(desc, (tuple, list)) and desc:
            out.append(str(desc[0]))
        else:
            out.append(str(desc))
    return out


def _query_dicts(conn, sql: str, params: tuple | list = ()) -> list[dict[str, Any]]:
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        if not getattr(cur, "description", None):
            return []
        names = _names(cur)
        return [dict(zip(names, row)) for row in cur.fetchall()]
    finally:
        try:
            cur.close()
        except Exception:
            pass


# ── Prompt and dispatch ────────────────────────────────────────────────────

def _context_of(claim: dict) -> dict:
    raw = claim.get("context")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _json_value(value: Any) -> Any:
    """Decode a JSON string field when present; keep raw values otherwise."""
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass
    return value


def task_slug_of(claim: dict) -> str | None:
    """Return the Tackle task slug named by this WorkRequest, if any."""
    ctx = _context_of(claim)
    for key in TASK_SLUG_KEYS:
        value = ctx.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def resolve_task(conn, role: str, slug: str) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve a named Tackle task for a lane role.

    Returns (task, None) on success or (None, reason) when the lane must fail
    closed instead of dispatching a generic prompt. Reasons are stable
    strings (also used as claim release reasons): ``task_unknown``,
    ``task_inactive``, ``task_role_mismatch``, ``stale_prompt``.
    """
    rows = _query_dicts(conn, RESOLVE_TASK_SQL, (slug,))
    if not rows:
        return None, "task_unknown"
    row = dict(rows[0])
    if not row.get("active", True):
        return None, "task_inactive"
    if str(row.get("role") or "") != role:
        return None, "task_role_mismatch"
    prompt_version = row.get("prompt_version")
    latest = row.get("latest_prompt_version")
    if prompt_version is not None and latest is not None and prompt_version < latest:
        return None, "stale_prompt"
    return row, None


def build_prompt(role: str, claim: dict, task: dict[str, Any] | None = None) -> str:
    """Build the compact role prompt for one claimed WorkRequest."""
    request_id = str(claim.get("request_id") or "")
    claim_id = str(claim.get("claim_id") or "")
    title = str(claim.get("title") or "").strip()
    description = str(claim.get("description") or "").strip()
    ctx = _context_of(claim)
    objective = str(ctx.get("objective") or description or title).strip()
    revision = ctx.get("resume_revision") or {}
    snapshot = revision.get("latest_snapshot") or {}
    if isinstance(snapshot, dict) and snapshot:
        # A refinement may retain the historical blocking objective.
        title = snapshot.get("title") or title
        objective = snapshot.get("scope") or snapshot.get("objective") or objective
        description = snapshot.get("description") or ""
    else:
        snapshot = {}
    source_outcome_id = str(ctx.get("source_outcome_id") or "").strip()
    source_outcome_summary = str(ctx.get("source_outcome_summary") or "").strip()
    source_outcome_evidence = _json_value(ctx.get("source_outcome_evidence"))
    live_urls: list[str] = []
    raw_live_urls = _json_value(ctx.get("live_urls"))
    candidates = list(raw_live_urls) if isinstance(raw_live_urls, (list, tuple)) else []
    candidates.extend([ctx.get("list_url"), ctx.get("detail_url")])
    for value in candidates:
        if isinstance(value, str):
            text = value.strip()
            if urlsplit(text).scheme in ("http", "https") and text not in live_urls:
                live_urls.append(text)
    has_source_evidence = source_outcome_evidence not in (None, "", {}, [])
    acceptance = snapshot.get("acceptance_criteria", ctx.get("acceptance_criteria"))
    acceptance_text = (
        json.dumps(acceptance, indent=2, sort_keys=True)
        if acceptance is not None
        else "(no explicit acceptance criteria; follow the description)"
    )
    request_kind = str(claim.get("request_kind") or "").strip()
    raw_constraints = _json_value(claim.get("constraints"))
    suggested_role = ""
    for key in ("suggested_role", "suggested_followup_role", "followup_role"):
        candidate = ctx.get(key)
        if isinstance(candidate, str) and candidate.strip():
            if candidate.strip().lower() != role.strip().lower():
                suggested_role = candidate.strip()
                break
    list_url = str(ctx.get("list_url") or "").strip()
    detail_url = str(ctx.get("detail_url") or "").strip()
    evidence_sample: dict[str, Any] = {}
    if list_url:
        evidence_sample["list_url"] = list_url
    if detail_url:
        evidence_sample["detail_url"] = detail_url
    if list_url or detail_url:
        evidence_sample.update({
            "list_status": "<HTTP status int>",
            "detail_status": "<HTTP status int>",
            "matched": "<int>",
            "mismatched": "<int>",
            "unreadable": "<int>",
        })

    lines = [
        "One-shot harness run (AGENTS.md R13). Only perform this WorkRequest.",
        "Skip interactive session routines, clock-in/out, inbox and forum checks,",
        "checkpoint updates, service sweeps and unrelated status records.",
        f"You are running as the {role} role for one WorkRequest.",
        "",
        f"WorkRequest id: {request_id}",
        f"Claim id: {claim_id}",
        f"Title: {title}",
        f"Objective: {objective}",
    ]
    if revision:
        lines.extend([
            f"Current revision: {revision['latest_revision_id']}",
            f"Changes since {revision['last_acted_revision_id']} (historical evidence):",
            json.dumps(revision["delta"], sort_keys=True),
            "Use the current scope above. Ignore superseded directions in the history.",
        ])
        remaining = {k: v for k, v in snapshot.items()
                     if k not in ("title", "objective", "scope", "description", "acceptance_criteria")}
        if remaining:
            lines.append("Other current fields: " + json.dumps(remaining, sort_keys=True))
    if ctx.get("assistance_answers"):
        lines.extend([
            "Resume with these dependency answers as evidence. Do not repeat resolved questions.",
            json.dumps(ctx["assistance_answers"], sort_keys=True),
        ])
    if ctx.get("source_outcome_type") == "blocked" and ctx.get("source_work_request_id"):
        lines.append(f"Assistance for WorkRequest {ctx['source_work_request_id']}.")
        if role == "architect":
            lines.append(f"Subject revision: {ctx.get('subject_revision_id') or 'unversioned'}. "
                         "Use the decision receipt and refinement procedure under existing authority. "
                         "A typed outcome alone cannot authorize a refinement.")
    if request_kind:
        lines.append(f"Request kind: {request_kind}")
    if suggested_role:
        lines.append(f"Requested follow-up role: {suggested_role}")
    if source_outcome_id or source_outcome_summary or has_source_evidence or live_urls:
        lines.append("")
        if source_outcome_id:
            lines.append(f"Source outcome: {source_outcome_id}")
        if source_outcome_summary:
            lines.append(f"Source outcome summary: {source_outcome_summary}")
        if has_source_evidence:
            lines.append("Source outcome evidence:")
            if isinstance(source_outcome_evidence, str):
                lines.append(source_outcome_evidence)
            else:
                lines.append(
                    json.dumps(source_outcome_evidence, indent=2, sort_keys=True)
                )
        if live_urls:
            lines.append("Live URLs:")
            lines.extend(f"- {url}" for url in live_urls)
    if raw_constraints:
        lines.extend([
            "Constraints:",
            json.dumps(raw_constraints, indent=2, sort_keys=True),
        ])
    if task is not None:
        task_criteria = task.get("acceptance_criteria") or []
        if isinstance(task_criteria, str):
            task_criteria = [task_criteria]
        lines.extend([
            "",
            f"Tackle task: {task.get('task_slug')}",
            f"Task prompt: {task.get('prompt_title')} "
            f"(prompt version {task.get('prompt_version')}, "
            f"current version {task.get('latest_prompt_version')})",
            "Task instructions:",
            str(task.get('prompt_body') or '').strip(),
            "Task acceptance criteria (take precedence over the WorkRequest "
            "acceptance criteria below):",
        ])
        lines.extend(f"- {criterion}" for criterion in task_criteria)
        lines.append(
            "Resolution order: the task supplies the instructions, "
            "procedures, and acceptance contract; this WorkRequest supplies "
            "the subject, objective, and evidence."
        )
        decision_output = any(
            str(criterion).strip().lower().startswith("output:")
            and "decision" in str(criterion).lower()
            for criterion in task_criteria
        )
        if decision_output:
            lines.append(
                "Decision output: record the decision as a completed typed "
                "outcome. Evidence JSON must contain decision "
                "(approved / rejected / deferred), rationale, trade_offs, "
                "and analysis_requests (array of strings, may be empty)."
            )
    lines.extend([
        "Acceptance criteria:",
        acceptance_text,
    ])
    if description:
        lines.extend(["", "Description:", description])
    # V243 only resumes a blocked parent on a structured Reviewer answer.
    review_assistance = (
        role == "reviewer"
        and request_kind == "attestation"
        and ctx.get("source_outcome_type") == "blocked"
        and bool(source_outcome_id)
        and bool(ctx.get("source_work_request_id"))
    )
    evidence_template = "<json object>"
    if review_assistance:
        evidence_sample.update({
            "disposition": "<resolved|unresolved>",
            "result": "<conclusion and supporting evidence>",
        })
        evidence_template = json.dumps(evidence_sample, sort_keys=True)
    outcome_command = (
        f"  python3 bin/workrequest-outcome.py --request-id {request_id} "
        f"--claim-id {claim_id} --outcome-type <completed|blocked|failed> "
        f"--summary \"<short result>\" --evidence-json {shlex.quote(evidence_template)}"
    )
    if suggested_role:
        outcome_command += f" --suggested-role {suggested_role}"

    lines.extend([
        "",
        "Rules:",
        "- Complete the objective and gather evidence. Do not change code outside what this request needs.",
        "- Do not edit nebula.implementation_plans, vision.tickets, execution.requests, or the existing plan/ticket pipeline.",
        "- Record the typed outcome with this exact command (HARNESS_JOB_ID and HARNESS_ROLE are read from the environment):",
        outcome_command,
        "- Add `--suggested-role <other-role>` only when a follow-up must go to a DIFFERENT role. Never suggest the same role. With no suggestion, a completed outcome settles with no follow-up so the lane stays idle.",
    ])
    if suggested_role:
        lines.append(
            f"- This request asks for a follow-up to `{suggested_role}`. "
            f"The outcome command above already includes `--suggested-role {suggested_role}`; do not omit it."
        )
    allowed = ctx.get("assistance_roles")
    if isinstance(allowed, list):
        targets = [r for r in ("architect", "reviewer") if r in allowed and r != role]
        if targets:
            lines.append(
                "- If blocked, request assistance with --suggested-role from "
                + ", ".join(targets)
                + " and a specific question in evidence JSON under question. "
                "The lane will wait for the answer."
            )
    if review_assistance:
        lines.append(
            "- Set disposition in --evidence-json to resolved only if the evidence "
            "clears the dependency. Otherwise use unresolved. A summary alone "
            "cannot release the parent. Summarize the supporting evidence in result."
        )
    if list_url or detail_url:
        lines.extend([
            "- Evidence JSON MUST be one JSON object with these exact keys and actual values (replace angle-bracket placeholders):",
            "  " + json.dumps(evidence_sample, sort_keys=True),
            "- Keep `list_url` and `detail_url` as full http(s) URLs from the Live URLs above so the follow-up inherits populated live_urls.",
        ])
    lines.extend([
        "- Use completed when the objective was reached, blocked when a decision or dependency is needed, failed when the attempt failed.",
        "- The command must succeed before you finish. If it fails, report the error; do not claim success.",
        "- After a successful outcome, stop immediately. No further tool calls. "
        "The scheduler owns all follow-ups and resumption.",
    ])
    return "\n".join(lines) + "\n"


def post_harness_run(url: str, payload: dict, timeout: float = 15.0) -> tuple[int, Any]:
    """POST /run-direct to harness-srv. Returns (status_code, parsed_body)."""
    target = url.rstrip("/") + "/run-direct"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        target,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            try:
                body = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                body = {"raw": raw}
            return getattr(resp, "status", 200), body
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"error": raw[:500]}
        return exc.code, body


# ── Claim lifecycle ────────────────────────────────────────────────────────

def load_enabled_lanes(conn) -> list[dict[str, Any]]:
    return _query_dicts(conn, LOAD_LANES_SQL)


def release_claim(conn, claim_id: str, reason: str) -> bool:
    """Release one ACTIVE claim through the SQL authority.

    A claim already completed/released (e.g. outcome raced recovery) is not an
    error for the caller; the release simply reports False.
    """
    try:
        _query_dicts(conn, RELEASE_CLAIM_SQL, (str(claim_id), reason))
        return True
    except Exception as exc:  # noqa: BLE001 — recovery must not kill the tick
        msg = str(exc).lower()
        if "claim_not_active" in msg or "claim_not_found" in msg:
            _log.info("claim %s already settled before release (%s)", claim_id, reason)
            return False
        _log.warning("claim release failed for %s (%s): %s", claim_id, reason, exc)
        return False


def recover_claims(conn, now: datetime | None = None) -> list[dict[str, Any]]:
    """Release expired leases and claims whose bound harness job is terminal."""
    when = now or datetime.now(timezone.utc)
    recovered: list[dict[str, Any]] = []
    seen: set[str] = set()

    for row in _query_dicts(conn, EXPIRED_CLAIMS_SQL, (when,)):
        claim_id = str(row["claim_id"])
        if claim_id in seen:
            continue
        seen.add(claim_id)
        if release_claim(conn, claim_id, str(row["reason"])):
            recovered.append({
                "claim_id": claim_id,
                "request_id": str(row.get("request_id") or ""),
                "reason": str(row["reason"]),
            })

    for row in _query_dicts(conn, TERMINAL_JOB_CLAIMS_SQL):
        claim_id = str(row["claim_id"])
        if claim_id in seen:
            continue
        seen.add(claim_id)
        reason = str(row["reason"])
        if reason not in (
            "launch_failed", "job_failed", "job_timed_out",
            "job_cancelled", "no_outcome", "lease_expired",
        ):
            reason = "no_outcome"
        if release_claim(conn, claim_id, reason):
            recovered.append({
                "claim_id": claim_id,
                "request_id": str(row.get("request_id") or ""),
                "reason": reason,
            })

    return recovered


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
        return parsed if parsed > 0 else default
    except ValueError:
        return default


# ── Per-claim R8.0 git worktree isolation ──────────────────────────────────

def claim_worktree_slug(claim_id: str) -> str:
    """Derive a safe 12-char worktree/branch suffix from a claim id."""
    cleaned = _SLUG_UNSAFE_RE.sub("-", str(claim_id or "")[:12]).strip("-")
    return cleaned or "claim"


def worktree_root_for(
    repo_dir: str | os.PathLike[str],
    worktree_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Return the canonical sibling worktree root (R8.0: NEVER inside repo_dir)."""
    repo_path = Path(repo_dir).resolve()
    root = (
        Path(worktree_root).resolve()
        if worktree_root is not None
        else (repo_path.parent / f"{repo_path.name}-worktrees").resolve()
    )
    if root == repo_path or repo_path in root.parents:
        raise ValueError(
            f"R8.0 violation: worktree root {root} must be a sibling of {repo_path}, never inside it"
        )
    return root


def _git(repo_or_wt: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_or_wt), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def is_git_repo(path: str | os.PathLike[str]) -> bool:
    target = Path(path)
    if not target.exists():
        return False
    res = _git(target, "rev-parse", "--is-inside-work-tree")
    return res.returncode == 0 and res.stdout.strip().lower() == "true"


def _resolve_base_ref(repo_path: Path, base_ref: str) -> str:
    for candidate in (base_ref, "main", "HEAD"):
        if not candidate:
            continue
        check = _git(repo_path, "rev-parse", "--verify", "--quiet", candidate)
        if check.returncode == 0:
            return candidate
    return "HEAD"


def allocate_claim_worktree(
    repo_dir: str | os.PathLike[str],
    claim_id: str,
    base_ref: str = DEFAULT_BASE_REF,
    *,
    worktree_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Allocate a per-claim sibling git worktree compliant with AGENTS.md R8.0.

    Creates `<sibling_worktrees_root>/wr-<claim_id[:12]>` on branch
    `wr/<claim_id[:12]>` (e.g. `/home/codex/dev/nexus-worktrees/wr-<slug>` for
    `/home/codex/dev/nexus`). Never places worktrees inside `repo_dir`.
    Safely falls back to `repo_dir` when `repo_dir` is not a git repository.
    """
    repo_path = Path(repo_dir).resolve()
    if not is_git_repo(repo_path):
        return {
            "isolated": False,
            "work_dir": str(repo_dir),
            "branch": None,
            "base_ref": None,
            "reason": "not_a_git_repo",
        }

    slug = claim_worktree_slug(claim_id)
    root = worktree_root_for(repo_path, worktree_root=worktree_root)
    wt_path = (root / f"wr-{slug}").resolve()
    if wt_path == repo_path or repo_path in wt_path.parents:
        raise ValueError(f"R8.0 violation: worktree path {wt_path} cannot reside inside {repo_path}")

    branch = f"wr/{slug}"
    effective_base = _resolve_base_ref(repo_path, base_ref)

    if wt_path.exists() and is_git_repo(wt_path):
        return {
            "isolated": True,
            "work_dir": str(wt_path),
            "branch": branch,
            "base_ref": effective_base,
            "repo_dir": str(repo_path),
            "reused": True,
        }

    root.mkdir(parents=True, exist_ok=True)
    branch_exists = _git(repo_path, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
    if branch_exists:
        res = _git(repo_path, "worktree", "add", str(wt_path), branch)
    else:
        res = _git(repo_path, "worktree", "add", "-b", branch, str(wt_path), effective_base)

    if res.returncode != 0:
        raise RuntimeError(
            f"git worktree add failed for {wt_path} (branch {branch}): {(res.stderr or res.stdout).strip()}"
        )

    return {
        "isolated": True,
        "work_dir": str(wt_path),
        "branch": branch,
        "base_ref": effective_base,
        "repo_dir": str(repo_path),
        "reused": False,
    }


def cleanup_claim_worktree(
    repo_dir: str | os.PathLike[str],
    worktree_path: str | os.PathLike[str],
    *,
    branch: str | None = None,
    base_ref: str = DEFAULT_BASE_REF,
) -> dict[str, Any]:
    """Remove a claim worktree on clean no-diff settlement; preserve commits or dirty edits.

    - Dirty working tree (modified or untracked files): preserved.
    - Branch has commits ahead of `base_ref`: preserved for PR handoff.
    - Clean working tree with 0 commits ahead: worktree removed and empty `wr/*` branch deleted.
    """
    repo_path = Path(repo_dir).resolve()
    wt_path = Path(worktree_path).resolve()
    if wt_path == repo_path or not wt_path.exists():
        return {"removed": False, "preserved": False, "reason": "missing", "branch": branch}
    if not is_git_repo(repo_path) or not is_git_repo(wt_path):
        return {"removed": False, "preserved": False, "reason": "not_a_git_repo", "branch": branch}

    head_branch_res = _git(wt_path, "rev-parse", "--abbrev-ref", "HEAD")
    current_branch = branch or (head_branch_res.stdout.strip() if head_branch_res.returncode == 0 else None)

    status_res = _git(wt_path, "status", "--porcelain")
    if status_res.returncode != 0 or status_res.stdout.strip():
        return {
            "removed": False,
            "preserved": True,
            "reason": "dirty_worktree",
            "branch": current_branch,
        }

    effective_base = _resolve_base_ref(repo_path, base_ref)
    ahead_res = _git(wt_path, "rev-list", "--count", f"{effective_base}..HEAD")
    commits_ahead = 0
    if ahead_res.returncode == 0:
        try:
            commits_ahead = int(ahead_res.stdout.strip() or "0")
        except ValueError:
            commits_ahead = 1
    if commits_ahead > 0:
        return {
            "removed": False,
            "preserved": True,
            "reason": "has_commits",
            "commits_ahead": commits_ahead,
            "branch": current_branch,
        }

    rm_res = _git(repo_path, "worktree", "remove", str(wt_path))
    if rm_res.returncode != 0:
        return {
            "removed": False,
            "preserved": True,
            "reason": "remove_failed",
            "error": (rm_res.stderr or rm_res.stdout).strip(),
            "branch": current_branch,
        }

    if current_branch and current_branch.startswith("wr/"):
        _git(repo_path, "branch", "-d", current_branch)

    return {
        "removed": True,
        "preserved": False,
        "reason": "clean_no_diff",
        "branch": current_branch,
    }


# ── Admission headroom & role-lease budget helpers ─────────────────────────

def query_admission_headroom(conn, role: str) -> tuple[int | None, int | None]:
    """Read remaining (global_remaining, role_remaining) capacity from V238 tables.

    Returns `(None, None)` when the connection has no `admission_limit` rows
    (for example hermetic test stubs), allowing callers to fall back to static
    per-tick caps.
    """
    try:
        limit_rows = _query_dicts(conn, ADMISSION_LIMITS_SQL, (role,))
    except Exception:  # noqa: BLE001 — fallback cleanly on pre-V238 schemas
        return None, None
    if not limit_rows:
        return None, None

    global_cap: int | None = None
    role_specific_cap: int | None = None
    role_wildcard_cap: int | None = None
    for row in limit_rows:
        dim = str(row.get("dimension") or "")
        key = str(row.get("dimension_key") or "")
        cap = max(0, int(row.get("max_active") or 0) - int(row.get("reserved") or 0))
        if dim == "global" and key == "*":
            global_cap = cap
        elif dim == "role" and key == role:
            role_specific_cap = cap
        elif dim == "role" and key == "*":
            role_wildcard_cap = cap

    role_cap = role_specific_cap if role_specific_cap is not None else role_wildcard_cap

    try:
        active_rows = _query_dicts(conn, ADMISSION_ACTIVE_COUNTS_SQL, (role,))
    except Exception:  # noqa: BLE001
        return None, None

    active_row = active_rows[0] if active_rows else {}
    global_active = int(active_row.get("global_active") or 0)
    role_active = int(active_row.get("role_active") or 0)

    global_remaining = max(0, global_cap - global_active) if global_cap is not None else None
    role_remaining = max(0, role_cap - role_active) if role_cap is not None else None
    return global_remaining, role_remaining


def check_role_lease_available(conn, role: str, scope: str = "default") -> tuple[bool, str | None, dict[str, Any] | None]:
    """Fail-closed check for an active, unexpired `tackle.role_leases` row with budget."""
    rows = _query_dicts(conn, CHECK_ROLE_LEASE_SQL, (role, scope))
    if not rows:
        return False, "LEASE_REQUIRED", None
    lease = dict(rows[0])
    budget = lease.get("budget_units")
    consumed = int(lease.get("consumed_units") or 0)
    if budget is not None and consumed >= int(budget):
        return False, "BUDGET_EXHAUSTED", lease
    return True, None, lease


def consume_role_lease(
    conn,
    role: str,
    *,
    lease_id: str | None = None,
    scope: str = "default",
) -> tuple[bool, str | None, dict[str, Any] | None]:
    """Consume 1 unit from an active `tackle.role_leases` row (fail-closed)."""
    target_id = lease_id
    if not target_id:
        ok, reason, lease = check_role_lease_available(conn, role, scope)
        if not ok or lease is None:
            return False, reason, lease
        target_id = str(lease["id"])

    rows = _query_dicts(conn, CONSUME_ROLE_LEASE_SQL, (str(target_id), role, scope))
    if not rows:
        return False, "BUDGET_EXHAUSTED", None
    updated = dict(rows[0])
    budget = updated.get("budget_units")
    consumed = int(updated.get("consumed_units") or 0)
    if budget is not None and consumed >= int(budget):
        try:
            _query_dicts(conn, EXHAUST_ROLE_LEASE_SQL, (str(updated["id"]), role, scope))
        except Exception:  # noqa: BLE001 — best effort exhaustion transition
            pass
    return True, None, updated


def claim_next(conn, role: str, lease_seconds: int) -> dict[str, Any] | None:
    rows = _query_dicts(conn, CLAIM_NEXT_SQL, (role, int(lease_seconds)))
    if not rows:
        return None
    row = dict(rows[0])
    row["claim_id"] = str(row["claim_id"])
    row["request_id"] = str(row["request_id"])
    return row


def _should_isolate_worktree(lane: dict[str, Any], isolate_worktree: bool | None) -> bool:
    if isolate_worktree is not None:
        return bool(isolate_worktree)
    if "isolate_worktree" in lane and lane["isolate_worktree"] is not None:
        return bool(lane["isolate_worktree"])
    return _env_flag("WORKREQUEST_LANE_ISOLATE_WORKTREE", default=False)


def _cleanup_allocated_worktree(
    cleaner: Callable[..., dict[str, Any]],
    base_project_dir: str,
    alloc: dict[str, Any] | None,
    base_ref: str,
) -> None:
    if not alloc or not alloc.get("isolated"):
        return
    try:
        cleaner(
            base_project_dir,
            alloc["work_dir"],
            branch=alloc.get("branch"),
            base_ref=base_ref,
        )
    except Exception as exc:  # noqa: BLE001 — cleanup must not mask dispatch status
        _log.warning("worktree cleanup failed for %s: %s", alloc.get("work_dir"), exc)


def dispatch_claim(
    conn,
    lane: dict[str, Any],
    claim: dict[str, Any],
    *,
    http_post: Callable[[str, dict], tuple[int, Any]] = post_harness_run,
    harness_url: str | None = None,
    isolate_worktree: bool | None = None,
    worktree_allocator: Callable[..., dict[str, Any]] = allocate_claim_worktree,
    worktree_cleaner: Callable[..., dict[str, Any]] = cleanup_claim_worktree,
    worktree_root: str | os.PathLike[str] | None = None,
    base_ref: str = DEFAULT_BASE_REF,
) -> dict[str, Any]:
    role = str(lane["role"])
    claim_id = str(claim["claim_id"])
    task: dict[str, Any] | None = None
    slug = task_slug_of(claim)
    if slug:
        task, reason = resolve_task(conn, role, slug)
        if task is None:
            release_claim(conn, claim_id, "task_unresolved")
            return {
                "status": "error",
                "claim_id": claim_id,
                "error": f"task {slug!r} unresolved for role {role}: {reason}",
            }

    base_project_dir = str(lane.get("project_dir") or DEFAULT_PROJECT_DIR)
    effective_work_dir = base_project_dir
    alloc: dict[str, Any] | None = None
    if _should_isolate_worktree(lane, isolate_worktree) and role in WORKTREE_ISOLATED_ROLES:
        try:
            if worktree_root is not None:
                alloc = worktree_allocator(
                    base_project_dir, claim_id, base_ref, worktree_root=worktree_root
                )
            else:
                alloc = worktree_allocator(base_project_dir, claim_id, base_ref)
            effective_work_dir = str(alloc.get("work_dir") or base_project_dir)
        except Exception as exc:  # noqa: BLE001 — fail closed and release claim on worktree failure
            release_claim(conn, claim_id, "launch_failed")
            return {
                "status": "error",
                "claim_id": claim_id,
                "error": f"worktree allocation failed: {exc}",
            }

    payload = {
        "role": role,
        "prompt": build_prompt(role, claim, task=task),
        "work_dir": effective_work_dir,
        "timeout_ms": int(lane.get("timeout_ms") or DEFAULT_TIMEOUT_MS),
        "channel": "workrequest",
        "async": True,
        "work_request_claim_id": claim_id,
    }
    url = harness_url or DEFAULT_HARNESS_URL
    try:
        status, body = http_post(url, payload)
    except Exception as exc:  # noqa: BLE001 — a failed launch must release the claim
        release_claim(conn, claim_id, "launch_failed")
        _cleanup_allocated_worktree(worktree_cleaner, base_project_dir, alloc, base_ref)
        return {"status": "error", "claim_id": claim_id, "error": str(exc)}

    # Shared admission governor denied capacity: this is a queue outcome, not
    # a failed launch. Release without consuming an attempt or dead-lettering.
    if status == 429 or (
        isinstance(body, dict)
        and body.get("error") in ("capacity_denied", "at_capacity", "deferred")
    ):
        release_claim(conn, claim_id, "capacity_denied")
        _cleanup_allocated_worktree(worktree_cleaner, base_project_dir, alloc, base_ref)
        return {
            "status": "queued",
            "reason": "capacity_denied",
            "claim_id": claim_id,
            "request_id": str(claim.get("request_id") or ""),
            "http_status": status,
            "detail": body.get("admission") if isinstance(body, dict) else None,
        }

    if status not in (200, 202) or not isinstance(body, dict) or not body.get("job_id"):
        detail = body.get("error") if isinstance(body, dict) else str(body)
        release_claim(conn, claim_id, "launch_failed")
        _cleanup_allocated_worktree(worktree_cleaner, base_project_dir, alloc, base_ref)
        return {
            "status": "error",
            "claim_id": claim_id,
            "http_status": status,
            "error": str(detail or f"harness-srv returned HTTP {status}"),
        }

    dispatched_result: dict[str, Any] = {
        "status": "dispatched",
        "claim_id": claim_id,
        "request_id": str(claim.get("request_id") or ""),
        "job_id": str(body["job_id"]),
    }
    if alloc and alloc.get("isolated"):
        dispatched_result["work_dir"] = effective_work_dir
        dispatched_result["branch"] = alloc.get("branch")
    return dispatched_result


def acquire_tick_lock(conn) -> bool:
    """Try the single-flight tick advisory lock.

    A fake cursor with no returned rows is treated as acquired so hermetic
    tests do not need to model PostgreSQL advisory locks.
    """
    try:
        rows = _query_dicts(conn, TICK_LOCK_SQL)
    except Exception as exc:  # noqa: BLE001 — missing function on old DB must not stop tick
        _log.warning("tick advisory lock unavailable, continuing unlocked: %s", exc)
        return True
    if not rows:
        return True
    return bool(rows[0].get("acquired"))


def release_tick_lock(conn) -> None:
    try:
        _query_dicts(conn, TICK_UNLOCK_SQL)
    except Exception:  # noqa: BLE001 — best effort unlock before close
        pass


def tick(
    conn,
    *,
    lanes: list[dict[str, Any]] | None = None,
    http_post: Callable[[str, dict], tuple[int, Any]] = post_harness_run,
    now: datetime | None = None,
    harness_url: str | None = None,
    max_claims_per_tick: int | None = None,
    max_claims_per_role: int | None = None,
    isolate_worktree: bool | None = None,
    worktree_allocator: Callable[..., dict[str, Any]] = allocate_claim_worktree,
    worktree_cleaner: Callable[..., dict[str, Any]] = cleanup_claim_worktree,
    worktree_root: str | os.PathLike[str] | None = None,
    consume_role_lease_budget: bool | None = None,
) -> dict[str, Any]:
    """One scheduled lane tick: recover stale claims, drain capacity, and dispatch.

    Takes a PostgreSQL advisory lock so the two 1-minute timers (lane and
    agent-scheduler) cannot run overlapping claim ticks. A second concurrent
    tick exits cleanly with ``already_running`` true.
    """
    summary: dict[str, Any] = {
        "recovered": 0,
        "claimed": 0,
        "dispatched": 0,
        "queued": 0,
        "errors": 0,
        "already_running": False,
        "items": [],
    }

    if not acquire_tick_lock(conn):
        summary["already_running"] = True
        _log.info("WorkRequest lane tick skipped: another tick holds the lock")
        return summary
    try:
        _tick_locked(
            conn,
            summary,
            lanes=lanes,
            http_post=http_post,
            now=now,
            harness_url=harness_url,
            max_claims_per_tick=max_claims_per_tick,
            max_claims_per_role=max_claims_per_role,
            isolate_worktree=isolate_worktree,
            worktree_allocator=worktree_allocator,
            worktree_cleaner=worktree_cleaner,
            worktree_root=worktree_root,
            consume_role_lease_budget=consume_role_lease_budget,
        )
    finally:
        release_tick_lock(conn)
    return summary


def _drain_lane(
    conn,
    summary: dict[str, Any],
    lane: dict[str, Any],
    *,
    role: str,
    role_cap: int,
    global_remaining: int,
    seen_claim_ids: set[str],
    http_post: Callable[[str, dict], tuple[int, Any]],
    harness_url: str | None,
    isolate_worktree: bool | None,
    worktree_allocator: Callable[..., dict[str, Any]],
    worktree_cleaner: Callable[..., dict[str, Any]],
    worktree_root: str | os.PathLike[str] | None,
    enforce_role_lease: bool,
) -> tuple[int, bool]:
    """Drain up to `min(role_cap, global_remaining)` claims for one lane.

    Returns `(dispatched_count, global_capacity_exhausted)`.
    """
    lease_seconds = int(lane.get("lease_seconds") or DEFAULT_LEASE_SECONDS)
    role_dispatched = 0
    limit = min(role_cap, global_remaining)

    while role_dispatched < limit:
        lease_row: dict[str, Any] | None = None
        if enforce_role_lease:
            lease_ok, lease_reason, lease_row = check_role_lease_available(conn, role)
            if not lease_ok:
                summary["queued"] += 1
                summary["items"].append({
                    "action": "queued",
                    "role": role,
                    "reason": lease_reason or "LEASE_REQUIRED",
                })
                _log.info("WorkRequest lane role=%s halted: %s", role, lease_reason)
                return role_dispatched, False

        try:
            claim = claim_next(conn, role, lease_seconds)
        except Exception as exc:  # noqa: BLE001 — one lane error must not kill the tick
            summary["errors"] += 1
            summary["items"].append({"action": "error", "role": role, "error": str(exc)})
            _log.warning("claim_next failed for lane role=%s: %s", role, exc)
            return role_dispatched, False

        if not claim:
            return role_dispatched, False

        claim_id = str(claim.get("claim_id") or "")
        if claim_id and claim_id in seen_claim_ids:
            return role_dispatched, False
        if claim_id:
            seen_claim_ids.add(claim_id)

        if enforce_role_lease:
            consumed_ok, consume_reason, _ = consume_role_lease(
                conn,
                role,
                lease_id=str(lease_row["id"]) if lease_row and lease_row.get("id") else None,
            )
            if not consumed_ok:
                release_claim(conn, claim_id, "capacity_denied")
                summary["queued"] += 1
                summary["items"].append({
                    "action": "queued",
                    "role": role,
                    "claim_id": claim_id,
                    "reason": consume_reason or "BUDGET_EXHAUSTED",
                })
                return role_dispatched, False

        summary["claimed"] += 1
        _log.info(
            "claimed WorkRequest %s for role=%s (claim=%s)",
            claim.get("request_id"), role, claim_id,
        )
        result = dispatch_claim(
            conn,
            lane,
            claim,
            http_post=http_post,
            harness_url=harness_url,
            isolate_worktree=isolate_worktree,
            worktree_allocator=worktree_allocator,
            worktree_cleaner=worktree_cleaner,
            worktree_root=worktree_root,
        )
        if result.get("status") == "dispatched":
            summary["dispatched"] += 1
            summary["items"].append({"action": "dispatched", "role": role, **result})
            _log.info(
                "dispatched WorkRequest %s to harness job %s (claim=%s)",
                claim.get("request_id"), result.get("job_id"), claim_id,
            )
            role_dispatched += 1
        elif result.get("status") == "queued":
            summary["queued"] += 1
            summary["items"].append({"action": "queued", "role": role, **result})
            _log.info(
                "WorkRequest %s queued for role=%s: %s (claim=%s)",
                claim.get("request_id"), role, result.get("reason"), claim_id,
            )
            detail = result.get("detail")
            global_denied = isinstance(detail, dict) and detail.get("dimension") == "global"
            return role_dispatched, global_denied
        else:
            summary["errors"] += 1
            summary["items"].append({"action": "error", "role": role, **result})
            _log.warning(
                "WorkRequest %s dispatch failed for role=%s: %s",
                claim.get("request_id"), role, result.get("error"),
            )
            return role_dispatched, False

    return role_dispatched, False


def _tick_locked(
    conn,
    summary: dict[str, Any],
    *,
    lanes: list[dict[str, Any]] | None = None,
    http_post: Callable[[str, dict], tuple[int, Any]] = post_harness_run,
    now: datetime | None = None,
    harness_url: str | None = None,
    max_claims_per_tick: int | None = None,
    max_claims_per_role: int | None = None,
    isolate_worktree: bool | None = None,
    worktree_allocator: Callable[..., dict[str, Any]] = allocate_claim_worktree,
    worktree_cleaner: Callable[..., dict[str, Any]] = cleanup_claim_worktree,
    worktree_root: str | os.PathLike[str] | None = None,
    consume_role_lease_budget: bool | None = None,
) -> None:
    recovered = recover_claims(conn, now=now)
    summary["recovered"] = len(recovered)
    if recovered:
        summary["items"].extend({"action": "recovered", **r} for r in recovered)

    global_cap = (
        int(max_claims_per_tick)
        if max_claims_per_tick is not None
        else _env_positive_int("WORKREQUEST_LANE_MAX_CLAIMS_PER_TICK", DEFAULT_MAX_CLAIMS_PER_TICK)
    )
    per_role_cap = (
        int(max_claims_per_role)
        if max_claims_per_role is not None
        else _env_positive_int("WORKREQUEST_LANE_MAX_CLAIMS_PER_ROLE", DEFAULT_MAX_CLAIMS_PER_ROLE_PER_TICK)
    )
    enforce_role_lease = (
        bool(consume_role_lease_budget)
        if consume_role_lease_budget is not None
        else _env_flag("WORKREQUEST_LANE_CONSUME_ROLE_LEASE", default=False)
    )

    lane_rows = load_enabled_lanes(conn) if lanes is None else lanes
    global_dispatched = 0
    seen_claim_ids: set[str] = set()

    for lane in lane_rows or []:
        if global_dispatched >= global_cap:
            break
        if not lane.get("enabled", True):
            continue
        role = str(lane.get("role") or "").strip()
        if not role:
            summary["errors"] += 1
            summary["items"].append({"action": "error", "error": "lane has empty role"})
            continue

        global_headroom, role_headroom = query_admission_headroom(conn, role)
        if global_headroom == 0:
            summary["queued"] += 1
            summary["items"].append({
                "action": "queued",
                "role": role,
                "reason": "at_capacity",
                "detail": {"dimension": "global", "remaining": 0},
            })
            break
        if role_headroom == 0:
            summary["queued"] += 1
            summary["items"].append({
                "action": "queued",
                "role": role,
                "reason": "at_capacity",
                "detail": {"dimension": "role", "remaining": 0},
            })
            continue

        effective_role_cap = min(per_role_cap, role_headroom) if role_headroom is not None else per_role_cap
        remaining_global = global_cap - global_dispatched
        if global_headroom is not None:
            remaining_global = min(remaining_global, global_headroom)

        dispatched_here, global_denied = _drain_lane(
            conn,
            summary,
            lane,
            role=role,
            role_cap=effective_role_cap,
            global_remaining=remaining_global,
            seen_claim_ids=seen_claim_ids,
            http_post=http_post,
            harness_url=harness_url,
            isolate_worktree=isolate_worktree,
            worktree_allocator=worktree_allocator,
            worktree_cleaner=worktree_cleaner,
            worktree_root=worktree_root,
            enforce_role_lease=enforce_role_lease,
        )
        global_dispatched += dispatched_here
        if global_denied:
            break


def _setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))
    _log.addHandler(handler)
    _log.setLevel(logging.INFO)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WorkRequest scheduled CLI lane")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("tick", help="run one lane tick (recover, claim, dispatch)")
    args = parser.parse_args(argv)
    if args.command != "tick":
        parser.error(f"unknown command: {args.command}")

    _setup_logging()
    conn = connect()
    try:
        summary = tick(
            conn,
            isolate_worktree=_env_flag("WORKREQUEST_LANE_ISOLATE_WORKTREE", default=True),
        )
    finally:
        conn.close()
    _log.info(
        "WorkRequest lane tick — recovered=%d claimed=%d dispatched=%d errors=%d",
        summary["recovered"], summary["claimed"], summary["dispatched"], summary["errors"],
    )
    print(json.dumps(summary, default=str))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
