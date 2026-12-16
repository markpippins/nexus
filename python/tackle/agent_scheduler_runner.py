#!/usr/bin/env python3
"""agent_scheduler_runner.py — Tackle-owned scheduler runner (T14/T15).

Implements the single evaluation loop ratified in decision `85ae61af`
(scheduler/tackle/wind, 2026-08-03): one timed tick, cron notation +
event-stream criteria. Storage conforms via V091 (cron_expr,
event_criteria columns on tackle.agent_scheduler).

Responsibilities
----------------
- ``evaluate_tick()`` — the ONE evaluator. Called from cron every minute
  (or in tests). Determines which enabled entries are due:
    * ``cron``     — 5-field cron expression matched against the window
                     since ``last_run_at`` (missed ticks fire).
    * ``interval`` — legacy seconds-based schedule (kept for
                     backward-compatible readers; normalized cron lives in
                     cron_expr).
    * ``event``    — matches unconsumed ``wind.events`` rows against
                     ``event_criteria`` JSONB; matching events are stamped
                     ``consumed_at`` (consumed events cannot re-fire).
    * ``manual``   — Run Now only; never evaluated by the tick.
- Launch construction is delegated to ``nexus_core.harness.launcher``
  (T05/T14 boundary) — no bare ``opencode`` PATH assumption, model IDs
  resolved through Tackle (``tackle.db.get_role_config`` fallback).
- A bound ``task_slug`` is resolved against ``tackle.tasks`` +
  ``tackle.prompts`` and its template body and acceptance criteria become
  the launch prompt. An unbound entry keeps the title-as-prompt behaviour.
  A BOUND entry whose prompt is missing or blank is refused with a reason in
  both shadow and real mode: falling back to the title is how a Planner was
  launched with ``nightshift-planner-triage`` as its entire instruction.
- The Planner's work source is SonarQube only for tasks whose
  ``tackle.tasks.scope`` is a Sonar-triage scope: the gate keys off the task,
  not the role, so another Planner lane is not refused because Sonar is down.
  Other roles fall through to their queue checks.
- Conduit ``main.py --run`` branch preserved; ``CONDUIT_DIR`` resolved
  explicitly with a safe default.
- Shadow mode (``--shadow``): evaluates + reports without launching and
  without stamping events — used for T15/T16 acceptance before the cron
  line is re-enabled.

Invocation (cron, once per minute)::

    cd /home/codex/dev/nexus/python && \\
    PYTHONPATH=/home/codex/dev/nexus/python \\
    /home/codex/opt/anaconda3/bin/python3 \\
        -m tackle.agent_scheduler_runner [--shadow]

Supersedes: python/conduit/agent_scheduler_runner.py (deprecated shim).
"""

from __future__ import annotations

import argparse
import base64
import calendar
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

import psycopg2

from nexus_core.harness.enums import ExecutionMode
from nexus_core.harness.launcher import HarnessLauncher, DEFAULT_BINARIES

_log = logging.getLogger("agent-scheduler")

SLEEP_AFTER_LAUNCH = int(os.environ.get("AGENT_SCHEDULER_SLEEP", "5"))

# Task slugs that name placeholder/smoke work rather than a real queue. A row
# bound to one of these has no work source behind it: rows 164 (engineer-ii)
# and 165 (devops) fired every 30 minutes off `test-task`, 30 launches each
# with zero agent records to show for it.
PLACEHOLDER_TASK_SLUGS = frozenset({
    "test",
    "test-task",
    "placeholder",
    "placeholder-task",
    "smoke",
    "smoke-test",
})

#: ``tackle.tasks.scope`` values whose work source is SonarQube. The Planner
#: gate is scoped to the TASK, not the role: a Planner lane bound to any other
#: task (or to no task) keeps its historical behaviour and must not be refused
#: because the SonarQube probe is down.
SONAR_TASK_SCOPES = frozenset({"sonar-triage"})

# ── Planner work source (night-shift triage) ───────────────────────────
#
# The Planner is the one night-shift role whose work source is external:
# its triage input is the open SonarQube findings for the project, not a
# queue row in this database. Launching it without that check is what the
# `interval` rows did — a Planner every 30 minutes whether or not there was
# anything to triage, and even when SonarQube was unreachable.
#: Per-user directory for agent transcripts. Deliberately NOT a shared
#: world-writable location: the transcript carries the full task prompt.
AGENT_LOG_DIR = os.environ.get(
    "NEXUS_AGENT_LOG_DIR",
    os.path.join(os.path.expanduser("~"), ".cache", "nexus", "nightshift-agents"),
)

# ── Detached-agent lifecycle ───────────────────────────────────────────
#
# A launch is detached from its tick on purpose: opencode `run` needs a PTY,
# and the oneshot tick must not die waiting for a 5-minute agent. The unit
# sets `KillMode=process` so systemd stops the TICK without killing the
# child. That trade makes the runner — not systemd — the owner of the child's
# lifetime, so the policy is written down here and enforced by code:
#
#   1. Bounded: `timeout --kill-after=<grace> <cap>` wraps every launch, so a
#      detached agent can never outlive AGENT_MAX_RUNTIME (default 90 min).
#   2. Tracked: every launch writes a run record under AGENT_RUN_DIR, which
#      is what the next sweep reads. There is no loose process to hunt.
#   3. Reaped: every tick sweeps the run records and kills a tracked run that
#      outlived its cap or whose pid is gone; it also refuses a new launch for
#      a role that still has a live run, so two Planners never overlap.
#   4. Retained: transcripts and run records older than
#      AGENT_LOG_RETENTION_DAYS (default 14) are pruned by the same sweep.
#   5. Stoppable: `systemctl --user stop` does NOT stop a detached agent. The
#      explicit stop path is `-m tackle.agent_scheduler_runner --reap-only
#      --max-runtime 0`, which kills every tracked run now.
AGENT_RUN_DIR = os.environ.get(
    "NEXUS_AGENT_RUN_DIR", os.path.join(AGENT_LOG_DIR, "runs")
)
AGENT_MAX_RUNTIME = int(os.environ.get("NEXUS_AGENT_MAX_RUNTIME", "5400"))
AGENT_KILL_GRACE = int(os.environ.get("NEXUS_AGENT_KILL_GRACE", "60"))
AGENT_LOG_RETENTION_DAYS = int(os.environ.get("NEXUS_AGENT_LOG_RETENTION_DAYS", "14"))


SONAR_PROJECT_KEY = os.environ.get("NIGHT_SHIFT_SONAR_PROJECT", "nexus")
SONAR_STATUS_PATH = "/api/system/status"
SONAR_ISSUES_PATH = "/api/issues/search"
SONAR_TCP_TIMEOUT = 3.0
SONAR_HTTP_TIMEOUT = 8.0

#: Page size and page cap for the open-issue key read. The Planner gate
#: compares every page against the keys pending plans already claim, so it must
#: hold the whole open set before it may say "everything is covered" — one page
#: never does (nexus measured 1163 open findings on 2026-12-13). The cap bounds
#: a runaway read: 10 pages of 500 is 5000 findings, far above the live set.
SONAR_ISSUE_PAGE_SIZE = 500
SONAR_ISSUE_MAX_PAGES = 10

# ── Pending-plan coverage ──────────────────────────────────────────────
#
# SonarQube knows which findings are closed; it does not know which open
# findings are already claimed by a plan that has not been built yet. The
# 2026-12-13 02:51 cycle re-planned findings that plans 0001-0005 already
# covered, so the same debt got two plans and two builder tickets. Coverage
# is therefore read from the plan store, not from Sonar:
#
#   * every plan carries its claimed keys as `inputs.sonar.issueKeys` /
#     `hotspotKeys` (ruling b1396dce), so the keys are in the plan text;
#   * the launch prompt lists the covered keys, so the Planner never groups
#     them; and
#   * the work-source gate refuses a cycle whose open findings are ALL
#     covered, because that cycle has nothing left to plan.
#
# Only `status = 'pending'` plans count. A completed plan's findings would
# have dropped out of the Sonar query anyway; including it would hide work
# that a failed plan left behind.
PENDING_PLAN_COVERAGE_SQL = """
    SELECT plan_number, title, goal, acceptance_criteria
      FROM nebula.implementation_plans
     WHERE status = 'pending'
     ORDER BY plan_number
"""

#: `"issueKeys": [...]` / `'hotspotKeys' = [...]` in any plan text. The
#: acceptance criteria carry the block as JSON inside a markdown string, so
#: the scan is on text, not on a parsed object.
_SONAR_KEY_ARRAY = re.compile(
    r"[\"']?(issueKeys|hotspotKeys)[\"']?\s*[:=]\s*\[([^\]]*)\]"
)
#: One quoted key inside such an array. Sonar keys are 20-40 chars of
#: `[A-Za-z0-9_-]`; the bounds reject prose that merely sits in brackets.
_SONAR_KEY_TOKEN = re.compile(r"[\"']([A-Za-z0-9_-]{8,64})[\"']")
#: Keys written as prose rather than as an array (the "gate debt" plans list
#: only `Spot-check keys: ...`). Sonar keys mix case and carry a digit, so a
#: plain word (`implementation_plans`) or a path (`python/conduit/main.py`)
#: cannot match. A false positive here is harmless: it can only exclude a
#: token that is not a finding, while a miss re-plans real work.
_SONAR_KEY_SHAPE = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z0-9][A-Za-z0-9_-]{19,39})(?![A-Za-z0-9_-])")
_SONAR_CONTEXT = re.compile(r"sonar", re.IGNORECASE)

#: Repo root (…/nexus), used to find the same checkout-local `.env` files the
#: sonar-mcp server documents as its credential surface.
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DOTENV_CANDIDATES = (
    _REPO_ROOT / "typescript" / "sonar-mcp" / ".env",
    _REPO_ROOT / ".env",
)


class SonarProbe(NamedTuple):
    """Result of the read-only SonarQube work-source probe."""

    ready: bool
    open_findings: int | None
    reason: str


class PlanCoverage(NamedTuple):
    """Sonar keys that pending plans already claim.

    ``plans`` is one entry per pending plan that claims at least one key
    (``plan_number``, ``title``, ``key_count``); ``issue_keys`` and
    ``hotspot_keys`` are the union of every claimed key.
    """

    plans: list[dict]
    issue_keys: frozenset[str]
    hotspot_keys: frozenset[str]

    @property
    def empty(self) -> bool:
        return not self.issue_keys and not self.hotspot_keys


def extract_sonar_keys(texts) -> tuple[frozenset[str], frozenset[str]]:
    """Read claimed `issueKeys` / `hotspotKeys` out of plan text.

    Tolerant on purpose: the same block appears as clean JSON in one plan and
    as prose-quoted markdown in another. Returns ``(issue_keys, hotspot_keys)``.
    """
    issues: set[str] = set()
    hotspots: set[str] = set()
    for text in texts:
        if not text:
            continue
        if isinstance(text, (list, tuple)):
            for item in text:
                sub_issues, sub_hotspots = extract_sonar_keys([item])
                issues |= sub_issues
                hotspots |= sub_hotspots
            continue
        raw = str(text)
        found = False
        for match in _SONAR_KEY_ARRAY.finditer(raw):
            target = issues if match.group(1) == "issueKeys" else hotspots
            target.update(_SONAR_KEY_TOKEN.findall(match.group(2)))
            found = True
        if found or not _SONAR_CONTEXT.search(raw):
            continue
        for token in _SONAR_KEY_SHAPE.findall(raw):
            if any(c.isdigit() for c in token) and any(c.isupper() for c in token):
                issues.add(token)
    return frozenset(issues), frozenset(hotspots)


def pending_plan_coverage(conn) -> PlanCoverage:
    """Read the Sonar keys that pending plans already claim.

    Raises on a query failure. The caller decides whether that is fatal: a
    scheduled launch must not die because the coverage read missed, but the
    gate must not claim coverage it did not read.
    """
    cur = conn.cursor()
    try:
        cur.execute(PENDING_PLAN_COVERAGE_SQL)
        rows = cur.fetchall()
    finally:
        cur.close()

    plans: list[dict] = []
    issues: set[str] = set()
    hotspots: set[str] = set()
    for row in rows:
        plan_number, title, goal, criteria = row[0], row[1], row[2], row[3]
        row_issues, row_hotspots = extract_sonar_keys([goal, criteria])
        if not row_issues and not row_hotspots:
            continue
        plans.append({
            "plan_number": plan_number,
            "title": title,
            "key_count": len(row_issues) + len(row_hotspots),
        })
        issues |= row_issues
        hotspots |= row_hotspots
    return PlanCoverage(plans=plans, issue_keys=frozenset(issues),
                        hotspot_keys=frozenset(hotspots))


def format_plan_coverage(coverage: PlanCoverage | None) -> str:
    """Prompt block that names the findings a pending plan already claims.

    An empty coverage adds nothing: the prompt must not grow a section that
    says "no coverage" on every cycle.
    """
    if coverage is None or coverage.empty:
        return ""
    lines = [
        "## Pending-plan coverage — do not re-plan these findings",
        "",
        "Pending plans already claim the Sonar keys below. Exclude every one of",
        "them from the grouping pass. Do not emit a batch, plan, or work request",
        "that covers a listed key, even when it is still open in SonarQube:",
        "Sonar reports what is fixed, not what is already planned.",
        "",
        "| Plan | Title | Claimed keys |",
        "|---|---|---|",
    ]
    for plan in coverage.plans:
        title = (plan.get("title") or "").replace("|", "/")
        lines.append(f"| {plan.get('plan_number')} | {title} | {plan.get('key_count')} |")
    if coverage.issue_keys:
        lines.extend(["", f"Covered issue keys ({len(coverage.issue_keys)}):"])
        lines.append(", ".join(sorted(coverage.issue_keys)))
    if coverage.hotspot_keys:
        lines.extend(["", f"Covered hotspot keys ({len(coverage.hotspot_keys)}):"])
        lines.append(", ".join(sorted(coverage.hotspot_keys)))
    lines.extend(["", "A key that is not listed here is free to plan."])
    return "\n".join(lines)


def _setup_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))
    _log.addHandler(handler)
    _log.setLevel(logging.INFO)


def _get_dsn() -> str:
    dsn = os.environ.get("CONDUIT_PG_DSN")
    if not dsn:
        raise RuntimeError("CONDUIT_PG_DSN must be set")
    return dsn


# ── Agent launch: PTY + transcript file ───────────────────────────────

def agent_log_path(role: str, now: datetime | None = None) -> str:
    """Path of the transcript for one scheduled launch."""
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in role)
    os.makedirs(AGENT_LOG_DIR, mode=0o700, exist_ok=True)
    return os.path.join(AGENT_LOG_DIR, f"nightshift-agent-{safe}-{stamp}.log")


def pty_wrapper(cmd: list[str], log_path: str, max_runtime: int | None = None) -> list[str]:
    """Run a harness command on a pseudo-terminal, keeping a transcript.

    opencode's ``run`` subcommand waits for a terminal when stdout is a pipe;
    it produced no output and never reached its first model call. The old
    spawn also held the pipe's read end in the oneshot runner, so the child
    died when the tick ended.

    ``script`` supplies the PTY and writes the transcript to ``log_path``, so
    the launch outlives the runner and the output survives for inspection.

    ``timeout`` puts the wall-clock bound on that outliving: without it a
    detached agent that wedges (waiting on a model, a lock, or stdin) runs
    for ever, because nothing upstream of it is waiting to notice. GNU
    ``timeout`` signals the child's whole process group, so the opencode
    grandchildren go down with ``script``.
    """
    cap = AGENT_MAX_RUNTIME if max_runtime is None else int(max_runtime)
    script_cmd = ["script", "-q", "-e", "-c", shlex.join(cmd), log_path]
    if cap <= 0:
        return script_cmd
    return [
        "timeout",
        "--signal=TERM",
        f"--kill-after={AGENT_KILL_GRACE}",
        str(cap),
    ] + script_cmd


# ── Detached-agent lifecycle (see the policy block above) ──────────────

def agent_run_path(pid: int) -> str:
    """Run record for one detached launch, keyed by pid."""
    return os.path.join(AGENT_RUN_DIR, f"{int(pid)}.json")


def register_agent_run(
    pid: int,
    role: str,
    entry_id: int | str,
    log_path: str,
    now: datetime | None = None,
) -> str:
    """Record a detached launch so a later sweep can find and bound it."""
    os.makedirs(AGENT_RUN_DIR, mode=0o700, exist_ok=True)
    record = {
        "pid": int(pid),
        "role": role,
        "entry_id": entry_id,
        "log": log_path,
        "started_at": (now or datetime.now(timezone.utc)).isoformat(),
    }
    path = agent_run_path(pid)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(record, fh)
    return path


def _read_agent_run(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as fh:
            record = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(record, dict) or not isinstance(record.get("pid"), int):
        return None
    return record


def _pid_alive(pid: int) -> bool:
    """True if the pid is a running process (a zombie is not).

    A reaped-but-not-yet-waited child still answers ``kill(pid, 0)``, so a run
    that was just killed would look alive until its parent waits for it. The
    ``/proc`` state letter settles it: ``Z`` means the process is gone.
    """
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            state = fh.read().rsplit(b")", 1)[1].split()[0]
        if state == b"Z":
            return False
        return True
    except (OSError, IndexError):
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _run_age_seconds(record: dict, now: datetime) -> float:
    started = record.get("started_at")
    try:
        began = datetime.fromisoformat(str(started))
    except (TypeError, ValueError):
        return 0.0
    if began.tzinfo is None:
        began = began.replace(tzinfo=timezone.utc)
    return (now - began).total_seconds()


def stop_agent_run(pid: int, grace: int = AGENT_KILL_GRACE) -> bool:
    """Terminate one detached launch: its process group, then the pid.

    The child is spawned with ``start_new_session=True``, so its process group
    is its own. The runner never signals its own group.
    """
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return False

    def _signal(sig: int) -> None:
        if pgid != os.getpgrp():
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)

    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 0)):
        try:
            _signal(sig)
        except ProcessLookupError:
            return True
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return True
            time.sleep(0.05)
        if not _pid_alive(pid):
            return True
    return not _pid_alive(pid)


def reap_stale_agents(
    max_runtime: int | None = None,
    now: datetime | None = None,
    grace: int = AGENT_KILL_GRACE,
) -> dict:
    """Kill tracked runs past the cap and drop records whose pid is gone.

    ``max_runtime=0`` reaps every tracked run: that is the stop path for
    detached agents, which ``systemctl stop`` deliberately does not reach.
    """
    cap = AGENT_MAX_RUNTIME if max_runtime is None else int(max_runtime)
    now = now or datetime.now(timezone.utc)
    reaped: list[dict] = []
    kept = 0
    try:
        names = sorted(os.listdir(AGENT_RUN_DIR))
    except FileNotFoundError:
        return {"reaped": reaped, "kept": kept, "max_runtime": cap}

    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(AGENT_RUN_DIR, name)
        record = _read_agent_run(path)
        if record is None:
            os.unlink(path)
            continue
        pid = record["pid"]
        if not _pid_alive(pid):
            os.unlink(path)
            continue
        age = _run_age_seconds(record, now)
        if age < cap:
            kept += 1
            continue
        stopped = stop_agent_run(pid, grace=grace)
        os.unlink(path)
        reaped.append({**record, "age_seconds": round(age, 1), "stopped": stopped})
    return {"reaped": reaped, "kept": kept, "max_runtime": cap}


def live_agent_run(role: str) -> dict | None:
    """The tracked, still-running launch for a role, if there is one."""
    try:
        names = sorted(os.listdir(AGENT_RUN_DIR))
    except FileNotFoundError:
        return None
    for name in names:
        if not name.endswith(".json"):
            continue
        record = _read_agent_run(os.path.join(AGENT_RUN_DIR, name))
        if record is None or record.get("role") != role:
            continue
        if _pid_alive(record["pid"]):
            return record
    return None


def prune_agent_logs(
    retention_days: int | None = None, now: datetime | None = None
) -> int:
    """Delete transcripts older than the retention window. Returns the count."""
    days = AGENT_LOG_RETENTION_DAYS if retention_days is None else int(retention_days)
    cutoff = (now or datetime.now(timezone.utc)).timestamp() - days * 86400
    removed = 0
    try:
        entries = list(os.scandir(AGENT_LOG_DIR))
    except FileNotFoundError:
        return 0
    for entry in entries:
        if not entry.name.startswith("nightshift-agent-") or not entry.name.endswith(".log"):
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                os.unlink(entry.path)
                removed += 1
        except OSError:
            continue
    return removed


# ── SonarQube work-source probe (read-only) ────────────────────────────


def _dotenv_values(path: Path) -> dict[str, str]:
    """Parse a minimal KEY=VALUE file; never raises, never echoes values."""
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def sonar_settings() -> tuple[str, str | None]:
    """Return (base_url, token) for the SonarQube probe.

    Process env wins; otherwise the checkout-local `.env` files the
    sonar-mcp server already uses (`typescript/sonar-mcp/.env`, then the
    repo `.env`) are read, so the systemd unit does not have to carry the
    token. Values are never logged.

    There is deliberately no built-in URL default: the deployment declares
    where SonarQube lives (`SONAR_HOST_URL`/`SONAR_BASE_URL`), and an
    unconfigured host makes the Planner refuse rather than silently assume
    an endpoint.
    """
    base_url = (os.environ.get("SONAR_HOST_URL") or os.environ.get("SONAR_BASE_URL") or "").strip()
    token = (os.environ.get("SONAR_TOKEN") or os.environ.get("SONAR_LOGIN") or "").strip()

    candidates = list(_DOTENV_CANDIDATES)
    extra = os.environ.get("NEXUS_SONAR_ENV_FILE")
    if extra:
        candidates.insert(0, Path(extra))

    for path in candidates:
        if base_url and token:
            break
        values = _dotenv_values(path)
        base_url = base_url or (values.get("SONAR_HOST_URL") or values.get("SONAR_BASE_URL") or "").strip()
        token = token or (values.get("SONAR_TOKEN") or values.get("SONAR_LOGIN") or "").strip()

    return base_url.rstrip("/"), (token or None)


def probe_sonar_open_keys(
    base_url: str | None = None,
    token: str | None = None,
    project_key: str = SONAR_PROJECT_KEY,
    timeout: float = SONAR_HTTP_TIMEOUT,
    page_size: int = SONAR_ISSUE_PAGE_SIZE,
    max_pages: int = SONAR_ISSUE_MAX_PAGES,
) -> list[str] | None:
    """Read every open issue key, paging until the reported total is held.

    Read-only GETs. The caller compares this set with the keys pending plans
    claim, so a partial read would be read as coverage it does not have:
    ``None`` means "could not read", never "nothing open".
    """
    if base_url is None or token is None:
        resolved_url, resolved_token = sonar_settings()
        base_url = base_url or resolved_url
        token = token or resolved_token
    base_url = (base_url or "").rstrip("/")
    if not base_url or not token:
        return None

    auth = base64.b64encode(f"{token}:".encode()).decode()
    keys: list[str] = []
    total: int | None = None
    for page in range(1, max(1, int(max_pages)) + 1):
        query = urllib.parse.urlencode({
            "projectKeys": project_key,
            "resolved": "false",
            "ps": str(page_size),
            "p": str(page),
        })
        try:
            with urllib.request.urlopen(
                urllib.request.Request(
                    f"{base_url}{SONAR_ISSUES_PATH}?{query}",
                    headers={"Accept": "application/json",
                             "Authorization": f"Basic {auth}"},
                ),
                timeout=timeout,
            ) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError, OSError,
                TimeoutError, json.JSONDecodeError) as exc:
            _log.warning("open-key read failed on page %d: %s", page, exc)
            return None

        issues = payload.get("issues")
        if not isinstance(issues, list):
            return None
        keys.extend(str(i.get("key")) for i in issues
                    if isinstance(i, dict) and i.get("key"))
        reported = payload.get("total")
        if isinstance(reported, int):
            total = reported
        if not issues or total is None or len(keys) >= total:
            break

    if total is not None and len(keys) < total:
        _log.info(
            "open-key read stopped at %d of %d after %d page(s) — the cap, not the "
            "project, ended it",
            len(keys), total, max_pages,
        )
    return keys


def probe_sonar_findings(
    base_url: str | None = None,
    token: str | None = None,
    project_key: str = SONAR_PROJECT_KEY,
    timeout: float = SONAR_HTTP_TIMEOUT,
) -> SonarProbe:
    """Read-only probe: is SonarQube up, and does it report open findings?

    Two GETs, no writes: `/api/system/status` (liveness, no auth needed) then
    `/api/issues/search?resolved=false` (needs a token). Any failure is
    reported as not-ready, so the Planner refuses to launch rather than
    burning a scheduled run with no work source behind it.
    """
    if base_url is None or token is None:
        resolved_url, resolved_token = sonar_settings()
        base_url = base_url or resolved_url
        token = token or resolved_token
    base_url = (base_url or "").rstrip("/")
    if not base_url:
        return SonarProbe(False, None, "no Sonar host configured (SONAR_HOST_URL)")

    headers = {"Accept": "application/json"}
    try:
        with urllib.request.urlopen(
            urllib.request.Request(f"{base_url}{SONAR_STATUS_PATH}", headers=headers),
            timeout=min(timeout, SONAR_TCP_TIMEOUT),
        ) as resp:
            if resp.status != 200:
                return SonarProbe(False, None, f"status endpoint HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        return SonarProbe(False, None, f"status endpoint answered HTTP {exc.code}")
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return SonarProbe(False, None, f"SonarQube unreachable at {base_url}: {exc}")

    if not token:
        return SonarProbe(False, None, "no Sonar token configured (SONAR_TOKEN/SONAR_LOGIN)")

    query = urllib.parse.urlencode(
        {"projectKeys": project_key, "resolved": "false", "ps": "1"}
    )
    auth = base64.b64encode(f"{token}:".encode()).decode()
    headers = {**headers, "Authorization": f"Basic {auth}"}
    try:
        with urllib.request.urlopen(
            urllib.request.Request(f"{base_url}{SONAR_ISSUES_PATH}?{query}", headers=headers),
            timeout=timeout,
        ) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return SonarProbe(False, None, f"issue search answered HTTP {exc.code}")
    except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError) as exc:
        return SonarProbe(False, None, f"issue search failed: {exc}")

    total = payload.get("total")
    if not isinstance(total, int):
        return SonarProbe(False, None, "issue search returned no total")
    return SonarProbe(True, total, f"{total} open finding(s) for project {project_key}")


# ── Attached task prompt (tackle.tasks + tackle.prompts) ───────────────


def format_task_prompt(
    role: str,
    task_slug: str,
    task: dict,
    coverage: PlanCoverage | None = None,
) -> str:
    """Render an attached task as the instruction the scheduled agent gets.

    Without this the runner passed the entry's title string as the prompt, so
    a bound `task_slug` produced a launch whose entire instruction was, e.g.,
    `nightshift-planner-triage`. The task template body and its acceptance
    criteria are what make the launch a unit of work rather than a no-op.

    ``coverage`` names the Sonar keys a pending plan already claims; it is
    appended so a Sonar-triage run never re-plans covered findings.
    """
    title = (task.get("prompt_title") or task.get("prompt_slug") or task_slug).strip()
    body = (task.get("prompt_body_md") or "").strip()
    criteria = [c.strip() for c in (task.get("acceptance_criteria") or []) if c and c.strip()]

    lines = [f"## Scheduled task: {title}", f"Role: {role} · task_slug: {task_slug}"]
    if body:
        lines.extend(["", body])
    coverage_block = format_plan_coverage(coverage)
    if coverage_block:
        lines.extend(["", coverage_block])
    if criteria:
        lines.extend(["", "## Acceptance criteria"])
        lines.extend(f"- {c}" for c in criteria)
    return "\n".join(lines)


# ── Minimal 5-field cron matcher (no external dependency) ──────────────
#
# Field grammar: `*`, `*/step`, `a-b`, `a-b/step`, `v1,v2,v3`, or a literal
# value. Fields: minute(0-59) hour(0-23) dom(1-31) month(1-12) dow(0-6,
# Sunday=0). Standard Vixie day semantics: when BOTH dom and dow are
# restricted a date matches if EITHER field matches; when one is `*` the
# other field's restriction must hold (AND).


def _parse_field(spec: str, lo: int, hi: int) -> set[int]:
    if spec == "*":
        return set(range(lo, hi + 1))
    values: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
            if base == "*":
                values.update(range(lo, hi + 1, step))
            else:
                a, b = (int(x) for x in base.split("-")) if "-" in base else (int(base), hi)
                values.update(range(a, min(b, hi) + 1, step))
        elif "-" in part:
            a, b = (int(x) for x in part.split("-"))
            values.update(range(a, min(b, hi) + 1))
        else:
            values.add(int(part))
    return {v for v in values if lo <= v <= hi}


def parse_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    fields = expr.strip().split()
    if len(fields) != 5:
        raise ValueError(f"cron expression must have 5 fields, got {len(fields)}: {expr!r}")
    minute, hour, dom, month, dow = fields
    dow_set = {0 if d == 7 else d for d in _parse_field(dow, 0, 7)}
    return (
        _parse_field(minute, 0, 59),
        _parse_field(hour, 0, 23),
        _parse_field(dom, 1, 31),
        _parse_field(month, 1, 12),
        dow_set,
    )


def _dow_ok(dow_set: set[int], dt: datetime) -> bool:
    # Normalize Python weekday (Mon=0..Sun=6) to cron dow (Sun=0..Sat=6).
    cron_dow = (dt.weekday() + 1) % 7
    return cron_dow in dow_set


def _dom_ok(dom_set: set[int], dt: datetime) -> bool:
    return dt.day in dom_set


def cron_matches_window(expr: str, since: datetime, until: datetime, max_minutes: int = 720) -> bool:
    """True if the cron would have fired at any minute in [since, until].

    Both ``since`` and ``until`` are timezone-aware; the walk is minute
    granularity. ``max_minutes`` guards against pathological windows
    (default 12h); the normal tick window is <= a few minutes.
    """
    try:
        minutes, hours, dom, months, dow = parse_cron(expr)
    except (ValueError, TypeError) as e:
        _log.error("Invalid cron_expr %r: %s", expr, e)
        return False

    # Walk minute-by-minute over the open window (since, until): a match at
    # ``since`` belongs to the PREVIOUS tick (missed-tick semantics), and a
    # match at ``until`` belongs to the NEXT tick. Round the cursor UP so the
    # window is deterministic at minute granularity.
    dom_full = dom == set(range(1, 32))
    dow_full = dow == set(range(0, 7))
    cursor = since.replace(second=0, microsecond=0)
    if cursor <= since:
        cursor += timedelta(minutes=1)
    steps = 0
    while cursor < until and steps <= max_minutes:
        if (cursor.minute in minutes and cursor.hour in hours
                and cursor.month in months):
            if dom_full and dow_full:
                day_ok = True
            elif dom_full:
                day_ok = _dow_ok(dow, cursor)
            elif dow_full:
                day_ok = _dom_ok(dom, cursor)
            else:
                day_ok = _dom_ok(dom, cursor) or _dow_ok(dow, cursor)
            if day_ok:
                return True
        cursor += timedelta(minutes=1)
        steps += 1
    return False


class Runner:
    def __init__(self):
        self._conn: psycopg2.connection | None = None

    def connect(self):
        self._conn = psycopg2.connect(_get_dsn())
        self._conn.autocommit = True

    # ── Evaluation (T15: the single evaluator) ─────────────────────────

    def get_enabled_entries(self) -> list[dict]:
        cur = self._conn.cursor()
        cur.execute(
            """
            SELECT id, role, model_id, harness, agent_config,
                   schedule_type, schedule_value, cron_expr, event_criteria,
                   project_dir, last_run_at, metadata, task_slug
            FROM tackle.agent_scheduler
            WHERE enabled = 1
            ORDER BY last_run_at ASC NULLS FIRST
            """
        )
        cols = [d.name for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        cur.close()
        return rows

    def _due_cron(self, entry: dict, now: datetime) -> bool:
        expr = entry.get("cron_expr")
        if not expr:
            _log.warning("entry %d schedule_type=cron but cron_expr empty", entry["id"])
            return False
        last = entry.get("last_run_at")
        since = last if last is not None else now - timedelta(minutes=1)
        if isinstance(since, str):
            since = datetime.fromisoformat(since.replace("Z", "+00:00"))
        return cron_matches_window(expr, since, now)

    def _due_interval(self, entry: dict, now: datetime) -> bool:
        last = entry.get("last_run_at")
        if last is None:
            return True
        if isinstance(last, str):
            last = datetime.fromisoformat(last.replace("Z", "+00:00"))
        seconds = int(entry.get("schedule_value") or 0)
        return (now - last).total_seconds() >= seconds

    def _matching_events(self, entry: dict) -> list[dict]:
        criteria = entry.get("event_criteria")
        if not criteria:
            _log.warning("entry %d schedule_type=event but event_criteria empty", entry["id"])
            return []
        if isinstance(criteria, str):
            try:
                criteria = json.loads(criteria)
            except (json.JSONDecodeError, TypeError):
                criteria = {}

        event_type = criteria.get("event_type")
        where = ["consumed_at IS NULL"]
        params: list[Any] = []
        if event_type:
            where.append("event_type = %s")
            params.append(event_type)

        # Optional subject/type filter from criteria (kept generic).
        subject = criteria.get("subject")
        if subject:
            where.append("subject = %s")
            params.append(subject)

        cur = self._conn.cursor()
        cur.execute(
            f"SELECT id, event_type, subject, payload, created_at "
            f"FROM wind.events WHERE {' AND '.join(where)} ORDER BY created_at ASC LIMIT 10",
            params,
        )
        cols = [d.name for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        cur.close()
        return rows

    def _stamp_consumed(self, event_ids: list[str]) -> None:
        if not event_ids:
            return
        cur = self._conn.cursor()
        cur.execute(
            "UPDATE wind.events SET consumed_at = NOW() "
            "WHERE id = ANY(%s::uuid[]) AND consumed_at IS NULL",
            (event_ids,),
        )
        cur.close()

    # ── Launch construction (T14: harness.launcher delegation) ─────────

    def _load_attached_task(self, entry: dict) -> dict | None:
        """Resolve `task_slug` against tackle.tasks + tackle.prompts.

        Returns None when the entry is unbound, the task is missing, the prompt
        is unusable, or the lookup fails. Prefer `_resolve_task_binding()`:
        this accessor intentionally hides WHY a bound entry has no task, and
        the launch path must refuse rather than fall back on a None here.
        """
        task, _problem = self._resolve_task_binding(entry)
        return task

    def _resolve_task_binding(self, entry: dict) -> tuple[dict | None, str | None]:
        """Resolve `task_slug` and judge whether the bound prompt is usable.

        Returns ``(task, problem)``. ``problem`` is None for an unbound entry
        (title-as-prompt is the documented behaviour) and for a bound entry
        whose prompt carries a body. Everything else is a refusal reason: the
        tick must not launch, and shadow mode must not report the entry as due.

        Shadow mode used to append to ``due`` before the prompt was ever
        resolved, so a shadow run could report a launch that the real path would
        perform with the entry title as its only instruction. Resolving here, in
        the shared preflight, makes the two modes agree.
        """
        slug = (entry.get("task_slug") or "").strip()
        if not slug:
            return None, None
        role = entry.get("role")
        if self._conn is None:
            return None, (f"task_slug {slug!r} is bound but cannot be resolved: "
                          f"no database connection")
        try:
            cur = self._conn.cursor()
            cur.execute(
                """SELECT t.task_slug, t.scope, t.acceptance_criteria,
                          p.title AS prompt_title, p.slug AS prompt_slug,
                          p.body_md AS prompt_body_md
                   FROM tackle.tasks t
                   LEFT JOIN tackle.prompts p ON p.id = t.prompt_id
                   WHERE t.role = %s AND t.task_slug = %s AND t.active = TRUE
                   ORDER BY t.updated_at DESC LIMIT 1""",
                (role, slug),
            )
            row = cur.fetchone()
            cur.close()
        except Exception as e:  # noqa: BLE001 — a lookup miss must not kill the tick
            return None, f"task_slug {slug!r} lookup failed: {e}"
        if not row:
            return None, (f"task_slug {slug!r} is bound for role {role!r} but no "
                          f"active tackle.tasks row matches")
        task = {
            "task_slug": row[0],
            "scope": row[1],
            "acceptance_criteria": row[2],
            "prompt_title": row[3],
            "prompt_slug": row[4],
            "prompt_body_md": row[5],
        }
        if not (task["prompt_body_md"] or "").strip():
            where = (f"prompt {task['prompt_slug']!r}" if task["prompt_slug"]
                     else "no joined tackle.prompts row (prompt_id unset or dangling)")
            return task, (f"task_slug {slug!r} resolves, but its {where} has no "
                          f"body_md — launching would carry no task instructions")
        return task, None

    def _pending_plan_coverage(self) -> PlanCoverage | None:
        """Coverage read for the launch/gate path; None when it cannot read.

        A missing read must not stop a launch or claim coverage it never saw:
        None means "unknown", and both callers treat it as no coverage.
        """
        if self._conn is None:
            return None
        try:
            return pending_plan_coverage(self._conn)
        except Exception as e:  # noqa: BLE001 — a coverage miss must not kill the tick
            _log.warning("pending-plan coverage read failed: %s", e)
            return None

    def _resolve_model_identifier(self, model_id: str) -> str:
        """Translate a ``tackle.models`` id into the harness's model id.

        The scheduler rows store a Tackle model id (e.g.
        ``mod-nightshift-deepseek-v4-flash``), but opencode resolves models as
        ``provider/model`` (e.g. ``opencode/deepseek-v4.1-flash``). Passing the
        Tackle id straight through made every scheduled launch die at model
        resolution before the first turn.

        Falls back to the id as given when there is no row, no connection, or
        the lookup fails: an unfound mapping must not kill the tick.
        """
        if not model_id:
            return model_id
        if self._conn is None:
            return model_id
        try:
            cur = self._conn.cursor()
            cur.execute(
                "SELECT model_identifier FROM tackle.models WHERE id = %s",
                (model_id,),
            )
            row = cur.fetchone()
            cur.close()
        except Exception as e:  # noqa: BLE001 — a lookup miss must not kill the tick
            _log.warning("model lookup failed for %r: %s — using the id as given", model_id, e)
            return model_id
        identifier = (row[0] or "").strip() if row else ""
        if identifier and identifier != model_id:
            _log.info("model %s -> %s", model_id, identifier)
        return identifier or model_id

    def _launch_command(self, entry: dict, task: dict | None = None) -> tuple[list[str], str]:
        """Build the launch command via nexus_core.harness.launcher.

        Returns (cmd, launch_cwd). Conduit branch preserved; opencode
        branch fully delegated — no bare ``opencode`` PATH assumption.

        A bound entry whose prompt is unusable raises: the caller returns an
        error instead of launching an agent with the entry title as its whole
        instruction. `task` is the binding already resolved by the tick.
        """
        role = entry["role"]
        harness = entry.get("harness", "opencode")
        agent_config = {}
        raw = entry.get("agent_config")
        if raw:
            try:
                agent_config = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                pass
        extra_args = agent_config.get("extra_args", [])

        if harness == "conduit":
            run_title = agent_config.get("title", f"scheduled-pipeline-{role}")
            conduit_python = os.environ.get(
                "CONDUIT_PYTHON", "/home/codex/opt/anaconda3/bin/python3"
            )
            conduit_dir = os.environ.get(
                "CONDUIT_DIR",
                os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "conduit"),
            )
            cmd = [conduit_python, "main.py", "--run", role] + extra_args
            return cmd, conduit_dir

        # opencode (default): delegate construction to the canonical launcher.
        model_id = entry.get("model_id") or agent_config.get("model_id") or ""
        model_id = self._resolve_model_identifier(model_id)
        project_dir = entry.get("project_dir") or "/home/codex/dev"
        run_title = agent_config.get("title", f"scheduled-{role}")

        if task is None:
            task, problem = self._resolve_task_binding(entry)
            if problem:
                raise ValueError(problem)
        coverage = None
        if task is not None:
            scope = (task.get("scope") or "").strip().lower()
            if scope in SONAR_TASK_SCOPES:
                coverage = self._pending_plan_coverage()
                if coverage is not None and not coverage.empty:
                    _log.info(
                        "launch prompt carries %d covered issue key(s) from %d pending plan(s)",
                        len(coverage.issue_keys), len(coverage.plans),
                    )
        prompt = (format_task_prompt(role, entry.get("task_slug") or "", task,
                                     coverage=coverage)
                  if task else run_title)

        launcher = HarnessLauncher(
            binary=DEFAULT_BINARIES.get("opencode", "opencode"),
            capabilities={"model": True, "agent": True, "working_directory": True},
            execution_mode=ExecutionMode.INTERACTIVE,
            semantics={
                "model": {"type": "flag", "flag": "--model"},
                "agent": {"type": "flag", "flag": "--agent"},
                "working_directory": {"type": "flag", "flag": "--dir"},
            },
            execution_data={"mode": "interactive", "subcommand": "run"},
        )
        if model_id:
            launcher.set_model(model_id)
        launcher.set_agent(role)
        launcher.set_working_directory(project_dir)
        launcher.set_prompt(prompt)
        cmd = launcher.build() + extra_args
        return cmd, project_dir

    # ── Execution ──────────────────────────────────────────────────────

    def launch_agent(self, entry: dict, task: dict | None = None) -> dict:
        role = entry["role"]
        try:
            cmd, launch_cwd = self._launch_command(entry, task=task)
        except Exception as e:  # noqa: BLE001 — construction must not kill the tick
            _log.error("Failed to build launch command for entry %d: %s", entry["id"], e)
            return {"status": "error", "error": str(e)}

        log_path = agent_log_path(role)
        _log.info("Launching: %s (entry=%d role=%s)", " ".join(cmd), entry["id"], role)
        _log.info("Agent transcript: %s", log_path)
        try:
            proc = subprocess.Popen(
                pty_wrapper(cmd, log_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=launch_cwd,
                start_new_session=True,
            )
            register_agent_run(proc.pid, role, entry["id"], log_path)
            _log.info("Launched PID %d for entry %d (role=%s) — tracked under %s",
                      proc.pid, entry["id"], role, AGENT_RUN_DIR)
            return {"status": "launched", "pid": proc.pid, "log": log_path}
        except FileNotFoundError:
            _log.error("Binary not found for: %s", cmd[0])
            return {"status": "error", "error": f"{cmd[0]} not found"}
        except Exception as e:  # noqa: BLE001
            _log.error("Failed to launch agent: %s", e)
            return {"status": "error", "error": str(e)}

    def record_run(self, entry_id: int, result: dict) -> None:
        cur = self._conn.cursor()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        status = result.get("status", "unknown")
        pid = result.get("pid")
        meta = json.dumps({"last_pid": pid, "last_status": status})
        cur.execute(
            """UPDATE tackle.agent_scheduler
               SET last_run_at = %s, last_run_status = %s,
                   metadata = %s, updated_at = %s
               WHERE id = %s""",
            (now, status, meta, now, entry_id),
        )
        cur.close()

    def live_agent_for(self, role: str) -> dict | None:
        """The tracked, still-running launch for a role, if there is one.

        Method (not a bare call) so tests and subclasses can answer without
        reaching into the real run directory.
        """
        return live_agent_run(role)

    def _is_interactive_hosted(self, role: str) -> bool:
        """Check whether a role is INTERACTIVE-hosted (runs inside Freebuff).

        Roles whose active config_bundle resolves to invocation_mode=
        'INTERACTIVE' (harness harn-freebuff) are executed by the Freebuff
        interactive session — the scheduler must NEVER launch them via
        opencode/ollama. This mirrors the harness-srv /run guard.
        """
        try:
            cur = self._conn.cursor()
            cur.execute(
                """SELECT invocation_mode FROM tackle.config_bundle
                   WHERE role = %s AND is_active = 1
                   ORDER BY priority ASC LIMIT 1""",
                (role,),
            )
            row = cur.fetchone()
            cur.close()
            return bool(row and row[0] == "INTERACTIVE")
        except Exception as e:
            # Fail CLOSED: if we can't confirm the role is launchable, we
            # must not launch it. A skipped tick is benign; wrongly spawning
            # a Freebuff-resident role defeats the entire guard.
            _log.warning(
                "interactive-hosted check failed for role=%s: %s — assuming interactive-hosted (refusing launch)",
                role, e,
            )
            return True

    def _has_eligible_work(self, role: str, entry: dict | None = None) -> bool:
        """Check whether a role (and its scheduled entry) has eligible work.

        This is the 1285 remediation: the runaway-reviewer incident
        (e6d854da) happened because the scheduler launched reviewer with
        0 eligible plans — the agent burned CPU generating nothing.

        Checks:
          - placeholder task_slug on the entry → never eligible, whatever the
            role. Rows 164/165 (engineer-ii, devops) launched ~30×/hour off
            `test-task` with no queue behind them.
        Checks (per role):
          - planner  → SonarQube reachable, open findings > 0 for the project
                       (the night-shift triage work source), and at least one
                       of them not already claimed by a pending plan
          - builder  → READY execution.requests count > 0
          - reviewer → open reviewer tickets in vision.tickets > 0
          - other    → assume eligible (conservative fallback)

        engineer-ii / devops have no queue check on purpose: neither role has
        ever held a vision.tickets row (only builder, reviewer, planner and
        critic do), conduit only ever bootstraps `builder` tickets, wind.titles
        has no title for them, and their work arrives as interactive prompts
        rather than as queued rows. The placeholder guard is the whole gate
        for them — inventing a queue here would be a guess, not a check.
        """
        slug = ((entry or {}).get("task_slug") or "").strip().lower()
        if slug in PLACEHOLDER_TASK_SLUGS:
            _log.warning(
                "skip (role=%s, task_slug=%r) — placeholder task binding, not a work source",
                role, slug,
            )
            return False

        # Planner: SonarQube is the work source for SONAR-TRIAGE TASKS, not for
        # the role in general. Refuse to launch a Sonar task when the probe is
        # unreachable or reports nothing to triage — a scheduled Planner with no
        # findings burns a whole agent run. Keying the gate off the role blocked
        # every other Planner lane on the Sonar probe, which is not its source.
        if role == "planner":
            task, problem = self._resolve_task_binding(entry or {})
            if problem:
                _log.warning("skip (role=planner) — %s", problem)
                return False
            scope = ((task or {}).get("scope") or "").strip().lower()
            if scope not in SONAR_TASK_SCOPES:
                _log.info(
                    "planner eligible — task_slug=%r scope=%r is not a Sonar-triage "
                    "task; the Sonar work-source gate does not apply",
                    (entry or {}).get("task_slug"), scope or None,
                )
                return True
            probe = probe_sonar_findings()
            if not probe.ready:
                _log.warning("skip (role=planner) — Sonar work source unavailable: %s",
                             probe.reason)
                return False
            if not probe.open_findings:
                _log.info("skip (role=planner) — %s", probe.reason)
                return False

            # Pending-plan coverage: an open finding a pending plan already
            # claims is not work for this cycle. When every open finding is
            # claimed, the cycle has nothing left to plan and must not launch
            # (2026-12-13: plans 0007-0014 re-planned 0001-0005's findings).
            coverage = self._pending_plan_coverage()
            if coverage is not None and coverage.issue_keys:
                open_keys = probe_sonar_open_keys()
                if open_keys is None:
                    _log.warning(
                        "planner eligibility — open issue keys unreadable; "
                        "coverage cannot be subtracted, launching")
                elif probe.open_findings is not None and len(open_keys) >= probe.open_findings:
                    uncovered = [k for k in open_keys if k not in coverage.issue_keys]
                    if not uncovered:
                        _log.info(
                            "skip (role=planner) — all %d open finding(s) are already "
                            "covered by pending plans %s",
                            len(open_keys),
                            ",".join(str(p.get("plan_number")) for p in coverage.plans),
                        )
                        return False
                    _log.info(
                        "planner eligible — %d of %d open finding(s) are not covered "
                        "by a pending plan (%s)",
                        len(uncovered), len(open_keys), probe.reason,
                    )
                    return True
                else:
                    _log.info(
                        "planner eligibility — open-key set (%d) is smaller than the "
                        "reported total (%s); coverage cannot be subtracted, launching",
                        len(open_keys), probe.open_findings,
                    )

            _log.info("planner eligible — %s", probe.reason)
            return True

        try:
            cur = self._conn.cursor()
            if role == "builder":
                cur.execute(
                    "SELECT COUNT(*) AS n FROM execution.requests WHERE status = 'READY'"
                )
                return cur.fetchone()[0] > 0
            if role == "reviewer":
                cur.execute(
                    "SELECT COUNT(*) AS n FROM vision.tickets WHERE role = 'reviewer' AND status = 'open'"
                )
                return cur.fetchone()[0] > 0
            # Conservative: roles without a specific check are assumed to have work
            return True
        except Exception as e:
            _log.warning("eligibility check failed for role=%s: %s — assuming eligible", role, e)
            return True  # fail open — don't block the scheduler on a query error

    def evaluate_tick(self, *, shadow: bool = False) -> dict:
        """The single evaluation tick. Returns a summary dict.

        In shadow mode: reports what WOULD launch / be consumed without
        launching or stamping (used for T15/T16 acceptance).
        """
        now = datetime.now(timezone.utc)
        summary: dict[str, Any] = {
            "evaluated": 0, "due": [], "events_consumed": 0, "launched": 0,
            "errors": 0, "skipped_empty": 0, "skipped_interactive": 0,
            "skipped_no_prompt": 0, "skipped_busy": 0,
        }
        for entry in self.get_enabled_entries():
            summary["evaluated"] += 1
            entry_id = entry["id"]
            role = entry.get("role", "?")
            stype = entry.get("schedule_type", "interval")

            events: list[dict] = []
            due = False
            if stype == "cron":
                due = self._due_cron(entry, now)
            elif stype == "event":
                events = self._matching_events(entry)
                due = bool(events)
            elif stype == "interval":
                due = self._due_interval(entry, now)
            # 'manual' is never evaluated by the tick (Run Now only).

            if not due:
                continue

            item = {"entry_id": entry_id, "role": role, "schedule_type": stype}
            if events:
                item["event_ids"] = [str(e["id"]) for e in events]

            # ── Interactive-hosted guard (Freebuff roles) ────────────
            # Roles running inside Freebuff (config_bundle invocation_mode
            # = INTERACTIVE, harn-freebuff) are never launched by the
            # scheduler — the interactive session IS their executor.
            if self._is_interactive_hosted(role):
                _log.info("skip (role=%s, interactive-hosted) — runs inside Freebuff, not launchable", role)
                summary["skipped_interactive"] = summary.get("skipped_interactive", 0) + 1
                continue

            # ── Bound-prompt gate (both modes) ──────────────────────
            # A bound task_slug must resolve to a prompt that actually carries
            # instructions. This runs BEFORE the shadow branch so shadow's
            # "due" list is evidence about the same launch the real path would
            # perform — previously shadow reported due without resolving the
            # binding, so its verdict was compatible with an instruction-less
            # launch. The resolved task is reused by launch_agent(), so the
            # decision and the launch cannot disagree.
            task, prompt_problem = self._resolve_task_binding(entry)
            if prompt_problem:
                _log.warning(
                    "skip (role=%s, task_slug=%r) — bound prompt unusable: %s",
                    role, entry.get("task_slug"), prompt_problem,
                )
                summary["skipped_no_prompt"] += 1
                continue

            # ── Emptiness check (1285 remediation slice 1) ──────────
            # Before launching, verify the role has eligible work.
            # This prevents the runaway-reviewer incident: reviewer
            # launched with 0 plans and burned CPU generating nothing.
            # Runs before both shadow and real paths so it's visible in shadow mode.
            if not self._has_eligible_work(role, entry):
                _log.info("skip (role=%s, eligible=0) — no work to do", role)
                summary["skipped_empty"] = summary.get("skipped_empty", 0) + 1
                continue

            # ── One live agent per role (detached-agent lifecycle) ───
            # A detached agent outlives its tick, so the next tick can arrive
            # while it is still working. Two Planners on one Sonar batch is
            # duplicate work, so the launch is refused until the running one
            # exits or the sweep reaps it. Dead records are ignored here.
            running = self.live_agent_for(role)
            if running:
                _log.info(
                    "skip (role=%s) — detached agent still running (pid=%s, started %s)",
                    role, running.get("pid"), running.get("started_at"),
                )
                summary["skipped_busy"] += 1
                # Stamp the skip so the cron window advances. Without this the
                # entry stays due on every following tick (its window still
                # contains the missed fire) and launches again the moment the
                # running agent exits — observed 2026-12-13: a busy skip at
                # 03:00 was followed by a fresh Planner launch at 03:01, a
                # second triage of the same findings. Shadow mode writes
                # nothing.
                if not shadow:
                    self.record_run(entry_id, {"status": "skipped_busy"})
                continue

            if shadow:
                _log.info("[shadow] would launch entry %d (%s, %s), events=%d",
                          entry_id, role, stype, len(events))
                summary["due"].append(item)
                continue

            # Stamp consumed events BEFORE launching so a crash mid-tick
            # cannot re-fire the same event (idempotent dispatch).
            if events:
                self._stamp_consumed([str(e["id"]) for e in events])
                summary["events_consumed"] += len(events)

            result = self.launch_agent(entry, task=task)
            self.record_run(entry_id, result)
            if result.get("status") == "launched":
                summary["launched"] += 1
            else:
                summary["errors"] += 1
            summary["due"].append({**item, "result": result.get("status")})

            time.sleep(SLEEP_AFTER_LAUNCH)

        return summary

    def close(self):
        if self._conn:
            self._conn.close()


def run_workrequest_lane_tick(conn, *, shadow: bool = False) -> dict | None:
    """Drive one WorkRequest CLI lane tick on the scheduler's connection.

    The agent scheduler tick runs once per minute (nexus-agent-scheduler.timer),
    so invoking the lane tick here is what gives the scheduled lane its
    1-minute cadence without touching the plan/ticket pipeline or the existing
    per-role scheduler checks. Shadow mode evaluates only and never claims or
    dispatches a WorkRequest.
    """
    if shadow or conn is None:
        return None
    from tackle import workrequest_lane

    try:
        summary = workrequest_lane.tick(conn)
    except Exception as exc:  # noqa: BLE001 — a lane fault must not kill the tick
        _log.warning("WorkRequest lane tick failed: %s", exc)
        return {
            "recovered": 0, "claimed": 0, "dispatched": 0, "errors": 1,
            "items": [{"action": "error", "error": str(exc)}],
        }
    _log.info(
        "WorkRequest lane tick — recovered=%d claimed=%d dispatched=%d errors=%d",
        summary.get("recovered", 0), summary.get("claimed", 0),
        summary.get("dispatched", 0), summary.get("errors", 0),
    )
    return summary


def main():
    parser = argparse.ArgumentParser(description="Tackle agent scheduler runner (single tick)")
    parser.add_argument("--shadow", action="store_true",
                        help="Evaluate only — do not launch or consume events (T15/T16 acceptance)")
    parser.add_argument("--reap-only", action="store_true",
                        help="Only sweep detached agents: reap runs past the cap and "
                             "prune old transcripts. The stop path for detached agents.")
    parser.add_argument("--max-runtime", type=int, default=None,
                        help="Wall-clock cap in seconds for one detached agent; "
                             "0 reaps every tracked run (default: NEXUS_AGENT_MAX_RUNTIME)")
    args = parser.parse_args()

    _setup_logging()
    max_runtime = AGENT_MAX_RUNTIME if args.max_runtime is None else args.max_runtime

    if args.reap_only:
        sweep = reap_stale_agents(max_runtime=max_runtime)
        pruned = prune_agent_logs()
        _log.info("Reap-only sweep — reaped=%d kept=%d pruned_transcripts=%d max_runtime=%ds",
                  len(sweep["reaped"]), sweep["kept"], pruned, max_runtime)
        for record in sweep["reaped"]:
            _log.info("reaped pid=%s role=%s age=%ss stopped=%s",
                      record.get("pid"), record.get("role"),
                      record.get("age_seconds"), record.get("stopped"))
        return

    _log.info("Agent scheduler runner starting (shadow=%s, max_runtime=%ds, retention=%dd)",
              args.shadow, max_runtime, AGENT_LOG_RETENTION_DAYS)
    sweep = reap_stale_agents(max_runtime=max_runtime)
    pruned = prune_agent_logs()
    if sweep["reaped"] or pruned:
        _log.info("Lifecycle sweep — reaped=%d kept=%d pruned_transcripts=%d",
                  len(sweep["reaped"]), sweep["kept"], pruned)
    runner = Runner()
    try:
        runner.connect()
        summary = runner.evaluate_tick(shadow=args.shadow)
        run_workrequest_lane_tick(runner._conn, shadow=args.shadow)
    finally:
        runner.close()
    _log.info("Tick complete — evaluated=%d launched=%d events_consumed=%d "
              "skipped_empty=%d skipped_interactive=%d skipped_no_prompt=%d "
              "skipped_busy=%d errors=%d due=%s",
              summary["evaluated"], summary["launched"],
              summary["events_consumed"],
              summary.get("skipped_empty", 0), summary.get("skipped_interactive", 0),
              summary.get("skipped_no_prompt", 0), summary.get("skipped_busy", 0),
              summary["errors"],
              [d["entry_id"] for d in summary["due"]])


if __name__ == "__main__":
    main()
