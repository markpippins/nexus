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
import shlex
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


def claim_next(conn, role: str, lease_seconds: int) -> dict[str, Any] | None:
    rows = _query_dicts(conn, CLAIM_NEXT_SQL, (role, int(lease_seconds)))
    if not rows:
        return None
    row = dict(rows[0])
    row["claim_id"] = str(row["claim_id"])
    row["request_id"] = str(row["request_id"])
    return row


def dispatch_claim(
    conn,
    lane: dict[str, Any],
    claim: dict[str, Any],
    *,
    http_post: Callable[[str, dict], tuple[int, Any]] = post_harness_run,
    harness_url: str | None = None,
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
    payload = {
        "role": role,
        "prompt": build_prompt(role, claim, task=task),
        "work_dir": lane.get("project_dir") or DEFAULT_PROJECT_DIR,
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
        return {"status": "error", "claim_id": claim_id, "error": str(exc)}

    # Shared admission governor denied capacity: this is a queue outcome, not
    # a failed launch. Release without consuming an attempt or dead-lettering.
    if status == 429 or (isinstance(body, dict) and body.get("error") == "capacity_denied"):
        release_claim(conn, claim_id, "capacity_denied")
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
        return {
            "status": "error",
            "claim_id": claim_id,
            "http_status": status,
            "error": str(detail or f"harness-srv returned HTTP {status}"),
        }

    return {
        "status": "dispatched",
        "claim_id": claim_id,
        "request_id": str(claim.get("request_id") or ""),
        "job_id": str(body["job_id"]),
    }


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
) -> dict[str, Any]:
    """One scheduled lane tick: recover stale claims, claim, and dispatch.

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
        _tick_locked(conn, summary, lanes=lanes, http_post=http_post,
                     now=now, harness_url=harness_url)
    finally:
        release_tick_lock(conn)
    return summary


def _tick_locked(
    conn,
    summary: dict[str, Any],
    *,
    lanes: list[dict[str, Any]] | None = None,
    http_post: Callable[[str, dict], tuple[int, Any]] = post_harness_run,
    now: datetime | None = None,
    harness_url: str | None = None,
) -> None:
    recovered = recover_claims(conn, now=now)
    summary["recovered"] = len(recovered)
    if recovered:
        summary["items"].extend({"action": "recovered", **r} for r in recovered)

    lane_rows = load_enabled_lanes(conn) if lanes is None else lanes
    for lane in lane_rows or []:
        if not lane.get("enabled", True):
            continue
        role = str(lane.get("role") or "").strip()
        if not role:
            summary["errors"] += 1
            summary["items"].append({"action": "error", "error": "lane has empty role"})
            continue
        lease_seconds = int(lane.get("lease_seconds") or DEFAULT_LEASE_SECONDS)
        try:
            claim = claim_next(conn, role, lease_seconds)
        except Exception as exc:  # noqa: BLE001 — one lane error must not kill the tick
            summary["errors"] += 1
            summary["items"].append({"action": "error", "role": role, "error": str(exc)})
            _log.warning("claim_next failed for lane role=%s: %s", role, exc)
            continue
        if not claim:
            continue
        summary["claimed"] += 1
        _log.info(
            "claimed WorkRequest %s for role=%s (claim=%s)",
            claim.get("request_id"), role, claim.get("claim_id"),
        )
        result = dispatch_claim(
            conn, lane, claim, http_post=http_post, harness_url=harness_url
        )
        if result.get("status") == "dispatched":
            summary["dispatched"] += 1
            summary["items"].append({"action": "dispatched", "role": role, **result})
            _log.info(
                "dispatched WorkRequest %s to harness job %s (claim=%s)",
                claim.get("request_id"), result.get("job_id"), claim.get("claim_id"),
            )
        elif result.get("status") == "queued":
            summary["queued"] += 1
            summary["items"].append({"action": "queued", "role": role, **result})
            _log.info(
                "WorkRequest %s queued for role=%s: %s (claim=%s)",
                claim.get("request_id"), role, result.get("reason"), claim.get("claim_id"),
            )
        else:
            summary["errors"] += 1
            summary["items"].append({"action": "error", "role": role, **result})
            _log.warning(
                "WorkRequest %s dispatch failed for role=%s: %s",
                claim.get("request_id"), role, result.get("error"),
            )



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
        summary = tick(conn)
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
