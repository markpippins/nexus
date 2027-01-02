#!/usr/bin/env python3
"""freebuff-boot.py — Freebuff-conformance boot shim (one-shot session boot).

Freebuff (and similar general-purpose harnesses) do not mount nexus MCP tools
and do not execute the R13/R16/R17/R18 session rituals. This shim closes that
gap voluntarily: one command any agent can run at session start that performs
the conformant boot and REPORTS degraded services instead of failing silently.

What it does, in order:

  1. Pre-flight  — probe every dependency (nebula-mcp, assembly-srv, timeclock,
                   tackle-mcp) with a cheap read-only request.
  2. Role lease  — renew the role's ACTIVE lease (role_lease_renew) or issue a
                   new one (role_lease_issue) via nebula-mcp. --lease skip opts
                   out; --dry-run computes the decision without mutating.
  3. Clock-in    — POST /clock-in on the timeclock (R13), unless --dry-run.
  4. Inbox       — nebula_get_inbox via nebula-mcp (R17); --update-pointer
                   advances the stored pointer to the newest record.
  5. Forum scan  — issues-and-open-questions + to-do threads via assembly-srv
                   (R13/R16), plus the latest change-log entries (R18).
  6. Procedures  — memory_get_procedures via tackle-mcp; count + top slugs.

Degraded-mode philosophy: a down OPTIONAL dependency (tackle-mcp, timeclock,
assembly forums) is reported as `degraded` and the boot continues; governance
here is protocol-portable, so surface the gap and let the operator decide.
Exit codes: 0 = ok (degraded allowed), 1 = strict mode or a requested mutation
failed, 2 = usage error.

Full documentation: docs/freebuff-boot.md (flags, boot phases, degraded mode,
service preconditions, known caveats).

Usage:
    freebuff-boot.py --role <role> [--model <model>] [--channel <channel>]
                     [--ttl <seconds>] [--budget <units>]
                     [--lease auto|skip] [--update-pointer] [--limit N]
                     [--dry-run] [--strict] [--json] [-h]

Env overrides (all optional, for tests and split deployments):
    NEBULA_MCP_BASE      nebula-mcp base      (default http://localhost:3102)
    TACKLE_MCP_BASE      tackle-mcp base      (default http://localhost:3400)
    ASSEMBLY_API         assembly-srv API     (default http://localhost:3107/api)
    NEXUS_TIMECLOCK_URL  timeclock base       (default http://localhost:3600)
    NEXUS_FLEET_ENV      optional env file    (default ~/.config/nexus/fleet.env)
    NEXUS_NO_FLEET_ENV   set to 1 to skip loading fleet.env
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote as _url_quote, urlparse as _urlparse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "python", "nebula-mcp-client"))

try:
    from nebula_mcp_client import McpClient  # type: ignore
except Exception as _e:  # pragma: no cover - only when repo layout broken
    McpClient = None  # type: ignore
    _MCP_IMPORT_ERROR = _e

_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_DOUBLE_QUOTED_RE = re.compile(r'^"((?:\\.|[^"\\])*)"(?:\s*(?:#.*)?)?$')
_SINGLE_QUOTED_RE = re.compile(r"^'([^']*)'(?:\s*(?:#.*)?)?$")
_BRACE_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?-)([^{}]*))?\}")
_SIMPLE_VAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


def _expand_fleet_value(raw: str, env: dict[str, str]) -> str:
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


def _load_fleet_env_defaults(path: str | None = None) -> None:
    """Populate os.environ defaults from ~/.config/nexus/fleet.env (optional).

    Explicit env vars always win (never overwritten). Set NEXUS_NO_FLEET_ENV=1
    to disable loading, or NEXUS_FLEET_ENV to point at an alternate file.
    Missing or unreadable files are silently ignored.
    """
    if os.environ.get("NEXUS_NO_FLEET_ENV") == "1":
        return
    env_path = path or os.environ.get("NEXUS_FLEET_ENV") or os.path.expanduser(
        "~/.config/nexus/fleet.env"
    )
    try:
        with open(env_path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return

    preexisting = set(os.environ.keys())
    view = dict(os.environ)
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
            os.environ[key] = val
            view[key] = val


_load_fleet_env_defaults()

NEBULA_MCP = os.environ.get("NEBULA_MCP_BASE", "http://localhost:3102")
TACKLE_MCP = os.environ.get("TACKLE_MCP_BASE", "http://localhost:3400")
ASSEMBLY_API = os.environ.get("ASSEMBLY_API", "http://localhost:3107/api")
TIMECLOCK = os.environ.get("NEXUS_TIMECLOCK_URL", "http://localhost:3600")
# Local CalendarEvent accumulation (Q3 slice, design a330914e): the JSONL
# calendar the --calendar step and timer emitters append to. File-backed,
# no DB — consolidation waits on Q1/Q2.
CALENDAR_STATE_DIR = os.environ.get(
    "CALENDAR_STATE_DIR",
    os.path.expanduser("~/.local/state/nexus-calendar"))

DEFAULT_TTL = 4 * 3600          # 4h lease window
DEFAULT_BUDGET = 10             # budget units
DEFAULT_CHANNEL = "interactive"  # R18: Freebuff agents lease the interactive channel
DEFAULT_SCOPE = "default"        # V247: default lease/inbox/blackboard isolation scope


# ── helpers ───────────────────────────────────────────────────────────────

def iso_of(epoch_ms: int) -> str:
    """ISO-8601 UTC at millisecond precision — the precision a pointer needs.

    Records carry createdAt as epoch MILLISECONDS while created_at holds
    microseconds, so a pointer truncated to whole seconds claims up to 999ms
    of mail was read that was never shown. /api/inbox-pointers flattens every
    stored pointer to ...000Z, so the reader cannot recover precision the
    writer threw away — only the writer can preserve it. Both writers (this
    shim and bin/check-inbox.sh) therefore emit .mmmZ;
    bin/inbox_pointer_watchdog.py still accepts the second-granular pointers
    written before this change (PR #856).
    """
    secs, ms = divmod(int(epoch_ms), 1000)
    stamp = datetime.fromtimestamp(secs, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}.{ms:03d}Z"


def text_of(mcp_result: object) -> str:
    """Flatten an MCP tool result into its text payload."""
    if isinstance(mcp_result, dict) and isinstance(mcp_result.get("content"), list):
        return "".join(
            c.get("text", "") for c in mcp_result["content"]
            if isinstance(c, dict) and c.get("type") == "text"
        )
    return mcp_result if isinstance(mcp_result, str) else json.dumps(mcp_result or {})


def parse_json(text: str):
    try:
        return json.loads(text)
    except Exception:
        return None


def http_json(url: str, method: str = "GET", body: dict | None = None, timeout: float = 5.0):
    """REST helper. Returns (status, parsed_body). Raises on transport errors."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode() or "{}"
        return r.status, (json.loads(raw) if raw.strip() else {})


def probe(url: str, timeout: float = 3.0) -> tuple[bool, str]:
    """REST liveness/health probe. Only 2xx counts as ok; 4xx/5xx report as
    degraded so wrong paths or unhealthy services never masquerade as ok."""
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if 200 <= r.status < 300:
                return True, f"HTTP {r.status}"
            return False, f"HTTP {r.status} (unexpected status)"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code} (listening, degraded)"
    except Exception as e:
        return False, type(e).__name__


def _parse_mcp_jsonrpc(raw: str) -> dict | None:
    """Extract a JSON-RPC object from a plain JSON or SSE-framed MCP response."""
    lines = raw.splitlines()
    if raw.lstrip().startswith("event:") or any(line.startswith("data:") for line in lines):
        data = None
        for line in lines:
            if not line.startswith("data:"):
                continue
            chunk = line[5:].strip()
            if not chunk or chunk == "[DONE]":
                continue
            try:
                parsed = json.loads(chunk)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
        return data
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def probe_mcp(base: str, timeout: float = 3.0) -> tuple[bool, str]:
    """Streamable-HTTP MCP usability probe via JSON-RPC `initialize`.

    Returns (True, "MCP ok ...") ONLY on HTTP 2xx with a valid JSON-RPC 2.0
    MCP response (plain JSON or SSE-framed). Returns (False, ...) on 404/405/
    5xx, non-MCP HTTP endpoints (e.g. REST gateways), JSON-RPC errors, or
    transport failures. Cleans up ephemeral sessionful sessions best-effort.
    """
    url = base.rstrip("/")
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "freebuff-boot-preflight", "version": "1.0"},
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        method="POST",
    )
    sid: str | None = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = r.status
            sid = r.headers.get("mcp-session-id")
            raw = r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code} (listening, not an MCP endpoint)"
    except Exception as e:
        return False, type(e).__name__
    finally:
        if sid:
            try:
                del_req = urllib.request.Request(
                    url,
                    headers={"mcp-session-id": sid},
                    method="DELETE",
                )
                with urllib.request.urlopen(del_req, timeout=min(timeout, 1.0)):
                    pass
            except Exception:
                pass

    if not (200 <= status < 300):
        return False, f"HTTP {status} (listening, not an MCP endpoint)"
    doc = _parse_mcp_jsonrpc(raw)
    if not doc or doc.get("jsonrpc") != "2.0":
        return False, f"HTTP {status} (listening, not an MCP endpoint)"
    if "error" in doc:
        err = doc["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        return False, f"MCP error: {str(msg)[:100]}"
    result = doc.get("result")
    if not isinstance(result, dict):
        return False, f"HTTP {status} (listening, not an MCP endpoint)"
    server_info = result.get("serverInfo")
    server_name = server_info.get("name") if isinstance(server_info, dict) else None
    suffix = f", {server_name}" if server_name else ""
    return True, f"MCP ok (HTTP {status}{suffix})"


def _resolve_blackboard_dsn() -> str:
    """Resolve PG DSN for blackboard: NEXUS_BLACKBOARD_DSN > NEXUS_DB_DSN > NEXUS_PG_DSN > PGHOST* > localhost."""
    for key in ("NEXUS_BLACKBOARD_DSN", "NEXUS_DB_DSN", "NEXUS_PG_DSN"):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    host = (os.environ.get("PGHOST") or "").strip()
    if host:
        port = (os.environ.get("PGPORT") or "5432").strip() or "5432"
        db = (os.environ.get("PGDATABASE") or "nexus").strip() or "nexus"
        user = (os.environ.get("PGUSER") or "pguser").strip() or "pguser"
        password = os.environ.get("PGPASSWORD")
        if password is None:
            password = "pgpass"
        host_part = f"[{host}]" if ":" in host and not host.startswith("[") else host
        u = _url_quote(user, safe="")
        d = _url_quote(db, safe="")
        if password == "":
            return f"postgresql://{u}@{host_part}:{port}/{d}"
        p = _url_quote(password, safe="")
        return f"postgresql://{u}:{p}@{host_part}:{port}/{d}"
    return "postgresql://pguser:pgpass@localhost:5432/nexus"


def _resolve_redis_endpoint() -> tuple[str, int]:
    """Resolve Redis (host, port): NEXUS_REDIS_HOST > NEXUS_REDIS_URL > REDIS_HOST > REDIS_URL > localhost."""
    def _port(raw: str | None, default: int = 6379) -> int:
        try:
            v = int((raw or "").strip())
            return v if v > 0 else default
        except (TypeError, ValueError):
            return default

    fallback_port = _port(os.environ.get("NEXUS_REDIS_PORT") or os.environ.get("REDIS_PORT"), 6379)
    nexus_host = (os.environ.get("NEXUS_REDIS_HOST") or "").strip()
    if nexus_host:
        return nexus_host, fallback_port
    for url_key in ("NEXUS_REDIS_URL",):
        raw_url = (os.environ.get(url_key) or "").strip()
        if raw_url:
            parsed = _urlparse(raw_url if "://" in raw_url else f"redis://{raw_url}")
            return parsed.hostname or "localhost", parsed.port or fallback_port
    redis_host = (os.environ.get("REDIS_HOST") or "").strip()
    if redis_host:
        return redis_host, fallback_port
    redis_url = (os.environ.get("REDIS_URL") or "").strip()
    if redis_url:
        parsed = _urlparse(redis_url if "://" in redis_url else f"redis://{redis_url}")
        return parsed.hostname or "localhost", parsed.port or fallback_port
    return "localhost", fallback_port


# ── boot steps ────────────────────────────────────────────────────────────

class Boot:
    def __init__(self, role: str, model: str, channel: str, ttl: int, budget: int,
                 lease_policy: str, update_pointer: bool, limit: int,
                 dry_run: bool, strict: bool, want_digest: bool = False,
                 want_conn: bool = False, want_attest_scan: bool = True,
                 want_calendar: bool = True, want_consolidate: bool = True,
                 want_blackboard: bool = True, blackboard_advance: bool = False,
                 blackboard_advance_only: bool = False,
                 want_forum_hygiene: bool = True, hygiene_force: bool = False,
                 hygiene_state_dir: str | None = None,
                 scope: str | None = None,
                 session_id: str | None = None,
                 nexus_core_url: str | None = None):
        self.role = role
        self.model = model
        self.channel = channel
        self.nexus_core_url = (nexus_core_url or os.environ.get("NEXUS_CORE_URL") or "").strip().rstrip("/") or None
        self.scope = (scope or "").strip() or DEFAULT_SCOPE
        raw_sid = (session_id or "").strip() if session_id else ""
        if not raw_sid:
            raw_sid = (os.environ.get("FREEBUFF_SESSION_ID") or "").strip()
        if not raw_sid and self.scope != DEFAULT_SCOPE:
            raw_sid = f"{self.role}:{self.scope}:{os.getpid()}"
        self.session_id: str | None = raw_sid or None
        self.ttl = ttl
        self.budget = budget
        self.lease_policy = lease_policy
        self.update_pointer = update_pointer
        self.limit = limit
        self.dry_run = dry_run
        self.strict = strict
        self.want_digest = want_digest
        self.want_conn = want_conn
        self.want_attest_scan = want_attest_scan
        self.want_calendar = want_calendar
        self.want_consolidate = want_consolidate
        self.want_blackboard = want_blackboard
        self.blackboard_advance = blackboard_advance
        self.blackboard_advance_only = blackboard_advance_only
        self.want_forum_hygiene = want_forum_hygiene
        self.hygiene_force = hygiene_force
        self.hygiene_state_dir = hygiene_state_dir
        self.lease_instant: str | None = None  # captured at clock-in (Q2 anchor)
        # --attest payload: (cites_id, evidence list, session_id) or None
        self.attest_cmd: tuple | None = None
        self.lease_id = None        # captured by the lease step (census provenance)
        self.digest_summary = None  # captured by the digest step (handoff affordance)
        self.steps: list[dict] = []

    def _role_channel_label(self) -> str:
        if self.scope == DEFAULT_SCOPE:
            return f"{self.role}@{self.channel}"
        return f"{self.role}@{self.channel}[{self.scope}]"

    def record(self, name: str, status: str, detail: str) -> None:
        self.steps.append({"step": name, "status": status, "detail": detail})
        mark = {"ok": "[ok]", "skipped": "[skip]", "degraded": "[DEGRADED]", "failed": "[FAILED]"}.get(status, "[?]")
        print(f"  {mark} {name}: {detail}")

    # 1 ─ pre-flight -------------------------------------------------------
    def preflight(self) -> dict:
        if self.nexus_core_url:
            target = f"{self.nexus_core_url}/actuator/health"
            ok, detail = probe(target)
            print("== pre-flight (gestalt single-endpoint) ==")
            self.record("preflight nexus-core", "ok" if ok else "degraded", f"{target} → {detail}")
            return {"nebula-mcp": ok, "assembly-srv": ok, "timeclock": ok, "tackle-mcp": ok}
        checks = (
            ("nebula-mcp", NEBULA_MCP, probe_mcp),
            ("assembly-srv", f"{ASSEMBLY_API.rstrip('/')}/health", probe),
            ("timeclock", f"{TIMECLOCK.rstrip('/')}/healthz", probe),
            ("tackle-mcp", TACKLE_MCP, probe_mcp),
        )
        state = {}
        print("== pre-flight ==")
        for name, target, fn in checks:
            ok, detail = fn(target)
            state[name] = ok
            self.record(f"preflight {name}", "ok" if ok else "degraded", f"{target} → {detail}")
        return state

    # 1b ─ local tooling ---------------------------------------------------
    # gh releases before 2.82.1 fetch `projectCards` in the GraphQL lookup that
    # precedes every `pr edit`. GitHub answers NOT_FOUND for that field (Projects
    # classic sunset), the pull request node comes back null, and the command
    # exits 1 without touching title or body. The single error line reads like a
    # deprecation notice, so a session that pipes the command into tail/grep
    # loses the edit and sees exit 0 from the pipeline. Flag the binary at boot.
    GH_PR_EDIT_MIN = (2, 82, 1)

    def tooling(self) -> None:
        """Report whether the local `gh` can actually write PR title/body.

        Degraded, never failed: the boot continues, but the session knows not
        to trust `gh pr edit` on this host (strict mode counts it).
        """
        print("== tooling ==")
        gh = shutil.which("gh")
        if not gh:
            self.record("tooling-gh", "skipped", "gh not installed")
            return
        try:
            res = subprocess.run([gh, "--version"], capture_output=True, text=True, timeout=15)
        except Exception as e:
            self.record("tooling-gh", "degraded",
                        f"gh --version failed: {type(e).__name__}: {str(e)[:100]}")
            return
        m = re.search(r"gh version (\d+)\.(\d+)\.(\d+)", res.stdout or "")
        if not m:
            self.record("tooling-gh", "degraded",
                        f"unparseable gh version: {((res.stdout or '') + (res.stderr or '')).strip()[:100]}")
            return
        ver = tuple(int(x) for x in m.groups())
        shown = ".".join(str(x) for x in ver)
        if ver >= self.GH_PR_EDIT_MIN:
            self.record("tooling-gh", "ok", f"gh {shown} (>= 2.82.1: `pr edit` can write title/body)")
            return
        self.record("tooling-gh", "degraded",
                    f"gh {shown} < 2.82.1: `pr edit` fails on projectCards (NOT_FOUND) and "
                    f"drops title/body — upgrade gh, or install a current release ahead of "
                    f"it on PATH (e.g. ~/.local/bin/gh). Verify any edit with "
                    f"`gh pr view --json title,body`.")

    # 2 ─ role lease -------------------------------------------------------
    def lease(self) -> None:
        print("== role lease ==")
        if self.lease_policy == "skip":
            self.record("lease", "skipped", "--lease skip")
            return
        try:
            if self.nexus_core_url:
                qs = f"?status=ACTIVE" + (f"&scope={urllib.parse.quote(self.scope)}" if self.scope != DEFAULT_SCOPE else "")
                _, data = http_json(f"{self.nexus_core_url}/api/role-leases/{urllib.parse.quote(self.role)}/status{qs}")
                data = data or {}
            else:
                client = McpClient(NEBULA_MCP)
                status_args: dict = {"role": self.role, "status": "ACTIVE"}
                if self.scope != DEFAULT_SCOPE:
                    status_args["scope"] = self.scope
                result = client.call("role_lease_status", status_args)
                data = parse_json(text_of(result)) or {}
            items = data.get("items") or []
            mine = next(
                (l for l in items
                 if (l.get("channel") or self.channel) == self.channel
                 and (l.get("scope") or DEFAULT_SCOPE) == self.scope),
                None,
            )
            if mine is not None:
                action = "renew"
                lease_id = mine.get("id")
            else:
                action = "issue"
                lease_id = None
            label = self._role_channel_label()
            if self.dry_run:
                self.record("lease", "skipped",
                            f"dry-run: would {action}" + (f" lease {lease_id}" if lease_id else
                                                          f" ({label}, ttl={self.ttl}s, budget={self.budget})"))
                return
            if action == "renew":
                if self.nexus_core_url:
                    http_json(f"{self.nexus_core_url}/api/role-leases/{urllib.parse.quote(str(lease_id))}/renew",
                              method="POST", body={"ttlSeconds": self.ttl, "budgetUnits": self.budget})
                else:
                    client.call("role_lease_renew", {
                        "id": lease_id, "ttlSeconds": self.ttl, "budgetUnits": self.budget})
                self.record("lease", "ok", f"renewed {lease_id} (ttl={self.ttl}s, budget={self.budget})")
                self.lease_id = lease_id
            else:
                issue_args: dict = {
                    "role": self.role, "channel": self.channel, "model": self.model,
                    "ttlSeconds": self.ttl, "budgetUnits": self.budget,
                }
                if self.scope != DEFAULT_SCOPE:
                    issue_args["scope"] = self.scope
                if self.session_id:
                    issue_args["holder_session_id"] = self.session_id
                if self.nexus_core_url:
                    _, res = http_json(f"{self.nexus_core_url}/api/role-leases/issue", method="POST", body=issue_args)
                    res = res or {}
                else:
                    res = parse_json(text_of(client.call("role_lease_issue", issue_args))) or {}
                self.record("lease", "ok", f"issued {res.get('id', '?')} for {label} (ttl={self.ttl}s)")
                self.lease_id = res.get("id")
        except Exception as e:
            self.record("lease", "degraded", f"lease unavailable: {type(e).__name__}: {str(e)[:120]}")

    # 2b ─ lease precheck (checkpoint-only path) ---------------------------
    def lease_precheck(self) -> None:
        """Report lease presence before advancing checkpoints (R17.1).

        `--blackboard-advance-only` is deliberately checkpoint-only: no lease
        issue/renew, no clock-in, no inbox pull. That is the right shape for an
        end-of-turn step — but it also means a session can reach it having
        never run the full boot, and then advance checkpoints, write records,
        raise PRs and post to forums with no lease window covering any of it.
        Nothing said so; the report looked clean.

        This makes the gap visible without changing the path's shape: it
        READS the lease state and records `ok` / `degraded` accordingly. It
        never issues or renews — issuing here would open a window *after* the
        work and make the census claim coverage the session never had, which
        is worse than a visible gap.

        Degrades, never fails: an unreachable nebula-mcp is data, not a
        reason to lose the end-of-turn checkpoint advance.
        """
        print("== lease precheck (checkpoint-only) ==")
        if self.lease_policy == "skip":
            self.record("lease-precheck", "skipped", "--lease skip")
            return
        if not self.nexus_core_url and McpClient is None:
            # _MCP_IMPORT_ERROR is only bound when the import failed; a stub or
            # patched-out client (tests) leaves the name absent.
            err = globals().get("_MCP_IMPORT_ERROR", "client unavailable")
            self.record("lease-precheck", "degraded",
                        f"nebula-mcp-client library not importable: {err}")
            return
        try:
            if self.nexus_core_url:
                qs = "?status=ACTIVE" + (f"&scope={urllib.parse.quote(self.scope)}" if self.scope != DEFAULT_SCOPE else "")
                _, data = http_json(f"{self.nexus_core_url}/api/role-leases/{urllib.parse.quote(self.role)}/status{qs}")
                data = data or {}
            else:
                client = McpClient(NEBULA_MCP)
                status_args: dict = {"role": self.role, "status": "ACTIVE"}
                if self.scope != DEFAULT_SCOPE:
                    status_args["scope"] = self.scope
                data = parse_json(text_of(client.call("role_lease_status", status_args))) or {}
            items = data.get("items") or []
        except Exception as e:  # noqa: BLE001 — degrade, never fail the turn
            self.record("lease-precheck", "degraded",
                        f"nebula-mcp lease tools unavailable: {type(e).__name__}: {str(e)[:120]}")
            return
        mine = next(
            (l for l in items
             if (l.get("channel") or self.channel) == self.channel
             and (l.get("scope") or DEFAULT_SCOPE) == self.scope),
            None,
        )
        label = self._role_channel_label()
        if mine is not None:
            self.record("lease-precheck", "ok",
                        f"active lease {mine.get('id')} for {label} "
                        f"(expires {mine.get('expires_at') or '?'})")
            return
        elsewhere = sorted({(l.get("channel") or "?") for l in items})
        other = (f"; {self.role} holds ACTIVE leases on {', '.join(elsewhere)} only"
                 if elsewhere else f"; no ACTIVE lease for {self.role} anywhere")
        scope_flag = f" --scope {self.scope}" if self.scope != DEFAULT_SCOPE else ""
        self.record("lease-precheck", "degraded",
                    f"no ACTIVE lease for {label}{other} — "
                    "checkpoints advanced outside any lease window; run the full "
                    f"boot to issue one (freebuff-boot.py --role {self.role} "
                    f"--model {self.model}{scope_flag})")

    # 3 ─ clock-in ---------------------------------------------------------
    def clock_in(self) -> None:
        print("== clock-in (R13) ==")
        if self.dry_run:
            self.record("clock-in", "skipped", f"dry-run: would POST {TIMECLOCK}/clock-in for {self.role}")
            return
        try:
            payload: dict = {"role": self.role, "model": self.model}
            if self.session_id:
                payload["session_id"] = self.session_id
            tc_url = f"{self.nexus_core_url}/api/timeclock/clock-in" if self.nexus_core_url else f"{TIMECLOCK}/clock-in"
            status, body = http_json(tc_url, method="POST", body=payload)
            # Accept fleet timeclock ({success:true, record:{...}}), {status:"ok"},
            # and nexus-core-boot (201 with {id:..., status:"active"}).
            ok = status in (200, 201) and (
                body.get("success") is True
                or body.get("status") in ("ok", "active")
            )
            rec_id = (body.get("record") or {}).get("id") or body.get("id") or "?"
            detail = (f"clocked in ({rec_id})"
                      if ok else f"unexpected response: HTTP {status} {json.dumps(body)[:100]}")
            self.record("clock-in", "ok" if ok else "degraded", detail)
            # Q2 anchor: the clock-in instant is the session's window.start —
            # the calendar step emits anchored here, not at emit time.
            if ok:
                self.lease_instant = datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")
        except Exception as e:
            self.record("clock-in", "degraded", f"timeclock unavailable: {type(e).__name__}: {str(e)[:120]}")

    # 3b ─ calendar (session CalendarEvent, Q3 slice a330914e) --------------
    def calendar_step(self) -> None:
        """Emit the session CalendarEvent (Q3 slice, design a330914e).

        Records this boot as a kind=occurred event anchored at the lease
        instant (the session's true start, per PR #331 window semantics —
        the occurrence, not the emit instant). **Default-on** since PR
        #336: every session start lands in the calendar; --no-calendar is
        the explicit opt-out. Degrades, never fails:
        - --no-calendar          → step absent entirely
        - emitter subprocess any outcome → recorded as data, boot continues
        - --dry-run              → [skip] (zero-mutation stance)
        """
        if not self.want_calendar:
            return
        print("== calendar (session event) ==")
        if self.dry_run:
            self.record("calendar", "skipped",
                        "dry-run: session event not emitted (zero-mutation stance)")
            return
        window_start = self.lease_instant or datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        try:
            r = subprocess.run(
                [sys.executable, os.path.join(SCRIPT_DIR, "calendar-emit.py"),
                 "emit", "--kind", "occurred",
                 "--emitter", "boot-shim:session-start",
                 "--title", f"session start: {self.role}@{self.channel} ({self.model})",
                 "--role", self.role,
                 "--window-start", window_start,
                 "--state-dir", CALENDAR_STATE_DIR],
                capture_output=True, text=True, timeout=15,
            )
            detail = (r.stdout.strip().splitlines() or ["no output"])[-1][:160]
            status = "ok" if r.returncode == 0 and "[appended]" in detail else \
                     ("ok" if "[duplicate]" in detail else "degraded")
            self.record("calendar", status, detail)
        except Exception as e:  # emitter failure is data, not a boot failure
            self.record("calendar", "degraded",
                        f"emitter subprocess failed: {type(e).__name__}: {str(e)[:120]}")

    # 3b′ ─ consolidation (dormant fold-back, gated on V184) ----------------
    def consolidate_step(self) -> None:
        """Fold the JSONL calendar into vision.calendar_events when live.

        Dormant by construction (thread a330914e): the wrapper normalizes
        the observe tool's inert refusal (V184 absent) into a quiet [skip]
        and the fold fires automatically the moment V184 applies. Runs
        AFTER the calendar step so the boot's own session event is folded
        too. Degrades, never fails:
        - --no-consolidate      → step absent entirely
        - inert (gate closed)   → [skip] (quiescent, exit-0 path)
        - wrapper/DB failure    → degraded (data, boot continues)
        - --dry-run             → [skip] (zero-mutation stance)
        """
        if not self.want_consolidate:
            return
        if self.dry_run:
            print("== consolidation (fold-back, gated on V184) ==")
            self.record("consolidate", "skipped",
                        "dry-run: fold-back not run (zero-mutation stance)")
            return
        try:
            r = subprocess.run(
                [sys.executable, os.path.join(SCRIPT_DIR, "calendar-consolidate-run.py")],
                capture_output=True, text=True, timeout=60,
            )
            # timeout=60 must stay BELOW the wrapper's own 120s bound: the shim
            # is the outermost layer of this chain, and an outer timeout larger
            # than the inner one turns every inner stall into a long hang here.
            detail = (r.stdout.strip().splitlines() or
                      (r.stderr.strip().splitlines() or ["no output"]))[-1][:160]
            if r.returncode == 0:
                status = "skipped" if "[inert]" in detail else "ok"
                self.record("consolidate", status, detail)
            else:
                self.record("consolidate", "degraded", detail)
        except Exception as e:  # consolidation failure is data, not a boot failure
            self.record("consolidate", "degraded",
                        f"wrapper failed: {type(e).__name__}: {str(e)[:120]}")

    # 3c ─ connection record (V169 affordance census) -----------------------
    def connection_record(self) -> None:
        print("== connection record (affordance census) ==")
        if not self.want_conn:
            return
        if self.dry_run:
            self.record("conn-record", "skipped",
                        "dry-run: census not recorded (zero-mutation stance)")
            return
        try:
            # the digest step adds python/ to sys.path; --conn-record must not
            # depend on --digest having run first
            if os.path.join(SCRIPT_DIR, "..", "python") not in sys.path:
                sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "python"))
            from continuity.census import collect_census, record_connection
        except Exception as e:  # noqa: BLE001 — absence is a skip, not a failure
            self.record("conn-record", "skipped",
                        f"continuity census not importable ({e.__class__.__name__})")
            return
        try:
            row = collect_census(
                self.role, self.model, self.channel,
                session_id=self.session_id or os.environ.get("FREEBUFF_SESSION_ID"),
                lease_ref=self.lease_id,
                digest_result=self.digest_summary)
            result = record_connection(row)
            status = "ok" if result.get("recorded") else "skipped"
            detail = result.get("reason", "")
            if result.get("conn_id"):
                detail += f" ({str(result['conn_id'])[:8]})"
            self.record("conn-record", status, detail)
        except Exception as e:  # noqa: BLE001 — census must not fail the boot
            self.record("conn-record", "degraded",
                        f"census error: {e.__class__.__name__}: {str(e)[:120]}")

    # 3c ─ attest-scan (V179 open-chain surfacing; read-only, default-on) --
    def attest_scan(self) -> None:
        print("== attest-scan (open verification requests) ==")
        if not self.want_attest_scan:
            return
        if self.dry_run:
            self.record("attest-scan", "skipped", "dry-run: read-only scan not run")
            return
        try:
            # digest/conn-record steps add python/ to sys.path; standalone
            # boots must not depend on those flags having run first
            if os.path.join(SCRIPT_DIR, "..", "python") not in sys.path:
                sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "python"))
            from continuity import attest as attest_mod
            result = attest_mod.scan(None, self.role)
        except Exception as e:  # noqa: BLE001 — scan never fails the boot
            self.record("attest-scan", "degraded",
                        f"scan error: {e.__class__.__name__}: {str(e)[:120]}")
            return
        if not result.get("scanned"):
            self.record("attest-scan", "skipped", result.get("reason", "unavailable"))
            return
        actionable = [i for i in result.get("open", [])
                      if i.get("disposition") == "actionable"]
        for item in result.get("open", []):
            aid = str(item.get("attestation_id", ""))[:8]
            if item.get("disposition") == "actionable":
                print(f"    ACTIONABLE for {self.role}: {aid} — {item.get('note', '')}")
            elif item.get("disposition") == "g1_refused":
                print(f"    (yours, G1-refused: {aid} — {item.get('note', '')})")
        detail = (f"{len(result.get('open', []))} open request(s); "
                  f"{len(actionable)} actionable")
        self.record("attest-scan", "ok", detail)

    # 3d ─ attest --record (explicit gated recording; never default-on) ----
    def attest_record(self) -> None:
        if not self.attest_cmd:
            return
        self._attest_record_impl()

    # 7b ─ end-of-turn checkpoint advance (session-protocol step, R17 pair)
    def blackboard_advance_step(self) -> None:
        """End-of-turn: advance the role's inbox/todo checkpoints to now().

        Session-protocol v2 (operator directive 2026-09-21): pairs with the
        R17 end-of-turn inbox check — after reviewing the inbox, the agent
        records 'reviewed up to T' on the blackboard. Standalone: renders
        NOTHING (no boot digest re-print), mutates ONLY the checkpoint rows,
        and never fails the turn.

        Deliberate act, not automatic: runs only when the agent invokes the
        shim with --blackboard-advance-only (the session-protocol step), or
        full-boot --blackboard-advance. --dry-run -> zero mutation.
        """
        if self.dry_run:
            self.record("blackboard-advance", "skipped",
                        "dry-run: checkpoints not advanced (zero-mutation stance)")
            return
        sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "python"))
        try:
            from continuity.blackboard import advance_role_checkpoints
        except Exception as e:  # noqa: BLE001 — absence is a skip
            self.record("blackboard-advance", "skipped",
                        f"blackboard module not importable ({e.__class__.__name__})")
            return
        try:
            dsn = _resolve_blackboard_dsn()
            if self.scope != DEFAULT_SCOPE:
                r = advance_role_checkpoints(self.role, dsn, model=self.model, scope=self.scope)
            else:
                r = advance_role_checkpoints(self.role, dsn, model=self.model)
            if r["status"] == "ok":
                scope_note = f" [{self.scope}]" if self.scope != DEFAULT_SCOPE else ""
                self.record("blackboard-advance", "ok",
                            f"{r['advanced']} checkpoint(s) advanced to now() "
                            f"by {self.role}{scope_note}")
            else:
                self.record("blackboard-advance", "degraded",
                            r.get("reason", "unknown"))
        except Exception as e:  # noqa: BLE001 — keep the turn alive
            self.record("blackboard-advance", "degraded",
                        f"advance error: {e.__class__.__name__}")

    def _attest_record_impl(self):
        cites_id, evidence, session_id = self.attest_cmd
        if self.dry_run:
            self.record("attest-record", "skipped",
                        "dry-run: no attestation recorded (zero-mutation stance)")
            return
        try:
            if os.path.join(SCRIPT_DIR, "..", "python") not in sys.path:
                sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "python"))
            from continuity import attest as attest_mod
            result = attest_mod.record_attestation(
                None, self.role, cites_id, evidence, session_id=session_id,
                agent_record_id=os.environ.get("FREEBUFF_ATTEST_RECORD_REF"))
        except Exception as e:  # noqa: BLE001 — recording failures are data
            self.record("attest-record", "failed",
                        f"record error: {e.__class__.__name__}: {str(e)[:120]}")
            return
        if result.get("recorded"):
            aid = str(result.get("attestation_id") or "")[:8]
            self.record("attest-record", "ok",
                        f"{result.get('reason', '')} ({aid}, txid {result.get('txid', '?')})")
        else:
            self.record("attest-record", "failed", result.get("reason", "refused"))

    # 4 ─ inbox ------------------------------------------------------------
    def inbox(self) -> None:
        print("== inbox (R17) ==")
        try:
            if self.nexus_core_url:
                qs = f"?limit={self.limit}"
                if self.scope != DEFAULT_SCOPE:
                    qs += f"&scope={urllib.parse.quote(self.scope)}"
                if self.update_pointer and not self.dry_run:
                    qs += "&advance=true"
                _, data = http_json(f"{self.nexus_core_url}/api/inbox/{urllib.parse.quote(self.role)}{qs}")
                data = data or {}
            else:
                client = McpClient(NEBULA_MCP)
                inbox_args: dict = {"role": self.role, "limit": self.limit}
                if self.scope != DEFAULT_SCOPE:
                    inbox_args["scope"] = self.scope
                result = client.call("nebula_get_inbox", inbox_args)
                data = parse_json(text_of(result)) or {}
            items = data.get("items") or []
            pointer = data.get("pointer")
            summary = f"{len(items)} new record(s) since {pointer or '(no pointer)'}"
            if len(items) >= self.limit:
                summary += (f" — possible truncation at limit {self.limit}; "
                            f"re-run with a higher --limit if the list matters")
            self.record("inbox", "ok", summary)
            for rec in items[: self.limit]:
                ts = rec.get("createdAt", 0)
                try:
                    iso = iso_of(ts)
                except Exception:
                    iso = str(ts)
                print(f"    - {iso} | {rec.get('recordType', '?')} | {str(rec.get('title', ''))[:80]}")
            if self.update_pointer and items:
                if self.dry_run:
                    self.record("inbox pointer", "skipped", "dry-run: would advance pointer")
                    return
                if self.nexus_core_url:
                    if data.get("advanced"):
                        self.record("inbox pointer", "ok", f"advanced to {data.get('pointer')}")
                else:
                    newest = max((r.get("createdAt") or 0) for r in items)
                    if newest:
                        ptr_args: dict = {"role": self.role, "timestamp": iso_of(newest)}
                        if self.scope != DEFAULT_SCOPE:
                            ptr_args["scope"] = self.scope
                        client.call("nebula_set_inbox_pointer", ptr_args)
                        self.record("inbox pointer", "ok", f"advanced to {iso_of(newest)}")
        except Exception as e:
            self.record("inbox", "degraded", f"inbox unavailable: {type(e).__name__}: {str(e)[:120]}")

    # 5 ─ forum scan -------------------------------------------------------
    def forums(self) -> None:
        print("== forum scan (R13/R16/R18) ==")
        counts = {}
        forums_base = f"{self.nexus_core_url}/api" if self.nexus_core_url else ASSEMBLY_API
        try:
            for slug, label in (("issues-and-open-questions", "issues"),
                                ("to-do", "todos")):
                _, body = http_json(f"{forums_base}/forums/{slug}/threads?pageSize=5")
                items = body.get("items") if isinstance(body, dict) else body
                items = items or []
                counts[label] = len(items)
                for t in items[:3]:
                    print(f"    [{label}] {str(t.get('title', ''))[:90]}")
            _, cl = http_json(f"{forums_base}/forums/change-log/threads?pageSize=3")
            cl_items = cl.get("items") if isinstance(cl, dict) else cl
            self.record("forums", "ok",
                        f"issues={counts.get('issues', 0)} open, todos={counts.get('todos', 0)} open, change-log fetched")
        except Exception as e:
            self.record("forums", "degraded", f"forums unavailable: {type(e).__name__}: {str(e)[:120]}")

    # 5c ─ weekly forum-hygiene sweep (staleness audit, report-only) -------
    def forum_hygiene_step(self) -> None:
        """Weekly staleness audit for the issue forums (merge-evidence vs
        thread ratings).

        Compares open thread ratings against independently verifiable
        evidence (merged PRs via `gh`, resolution records via nebula) and
        REPORTS threads whose rating lags the evidence. Report-only by
        design: closing a thread is a role decision that must carry its
        own evidence comment (2026-10-01 issues-forum audit, record
        9f31ea64). Weekly-gated by a state file — the sweep itself decides
        due/not-due and persists its last-run stamp; --hygiene-force
        sweeps now; --no-hygiene opts out entirely.

        Degrades, never fails the boot (census lesson):
        - opted out                 -> step absent
        - --dry-run                 -> [skipped] (zero-mutation stance)
        - tool absent               -> [degraded]
        - all dependencies down     -> [degraded] (tool exit 1)
        """
        if not self.want_forum_hygiene:
            return
        if self.dry_run:
            self.record("forum-hygiene", "skipped",
                        "dry-run: staleness sweep not run (zero-mutation stance)")
            return
        tool = os.path.join(SCRIPT_DIR, os.pardir, "bin",
                            "forum_hygiene_sweep.py")
        if not os.path.exists(tool):
            self.record("forum-hygiene", "degraded",
                        "bin/forum_hygiene_sweep.py not present in this checkout")
            return
        cmd = [sys.executable, str(tool)]
        if self.hygiene_force:
            cmd.append("--force")
        if self.hygiene_state_dir:
            cmd.extend(["--state-file",
                        os.path.join(self.hygiene_state_dir,
                                     "forum-hygiene-sweep.json")])
        try:
            res = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=120,
                                 cwd=os.environ.get(
                                     "NEXUS_REPO_ROOT",
                                     str(Path(SCRIPT_DIR).parent)))
        except Exception as e:  # noqa: BLE001 — never fail the boot
            self.record("forum-hygiene", "degraded",
                        f"sweep failed to run: {type(e).__name__}: {str(e)[:120]}")
            return
        out = (res.stdout or "").strip()
        if res.returncode == 3:
            self.record("forum-hygiene", "skipped", "not due (weekly gate)")
            return
        if res.returncode not in (0, 1):
            self.record("forum-hygiene", "degraded",
                        f"tool error (exit {res.returncode}): "
                        f"{(res.stderr or '')[-140:]}")
            return
        if out:
            print("\n" + "\n".join("    " + ln for ln in out.splitlines()))
        header = next((ln for ln in out.splitlines() if " stale ==" in ln), "")
        self.record("forum-hygiene",
                    "ok" if res.returncode == 0 else "degraded",
                    header or (out.splitlines()[-1] if out else "no output"))

    # 6 ─ procedures -------------------------------------------------------
    def procedures(self) -> None:
        print("== procedure registry ==")
        try:
            if self.nexus_core_url:
                _, data = http_json(f"{self.nexus_core_url}/api/memory/procedures/{urllib.parse.quote(self.role)}")
                data = data or {}
            else:
                client = McpClient(TACKLE_MCP)
                result = client.call("memory_get_procedures", {"role": self.role})
                data = parse_json(text_of(result)) or {}
            count = data.get("count", 0)
            slugs = [p.get("slug") for p in (data.get("procedures") or [])][:5]
            detail = f"{count} card(s) for role {self.role!r}"
            if count == 0:
                detail += (
                    " (empty procedure registry — check role case or trigger "
                    "POST /memory/refresh on tackle-srv)"
                )
                self.record("procedures", "degraded", detail)
            else:
                detail += ": " + ", ".join(filter(None, slugs))
                self.record("procedures", "ok", detail)
        except Exception as e:
            self.record("procedures", "degraded",
                        f"tackle-mcp unavailable — procedure cards NOT visible this session "
                        f"({type(e).__name__}: {str(e)[:100]})")

    # report ---------------------------------------------------------------
    def report(self) -> int:
        ok = sum(1 for s in self.steps if s["status"] == "ok")
        degraded = sum(1 for s in self.steps if s["status"] == "degraded")
        failed = sum(1 for s in self.steps if s["status"] == "failed")
        skipped = sum(1 for s in self.steps if s["status"] == "skipped")
        print(f"\n== boot report: {ok} ok, {skipped} skipped, {degraded} degraded, {failed} failed "
              f"({'dry-run' if self.dry_run else 'live'}, role={self.role}@{self.channel}) ==")
        if degraded:
            # "unreachable OR unheld": a degraded lease-precheck means the service
            # answered and said no lease is held — accurate, but neither
            # unreachable nor a surface that was silently dropped.
            print("  DEGRADED MODE: some governance surfaces were unreachable or "
                  "unheld; the boot continued, but those surfaces were NOT "
                  "enforced this session.")
        exit_code = 0
        if self.strict and (degraded or failed):
            exit_code = 1
        return exit_code

    # 5b ─ SDK stamp drift (TypeSpec-edited-but-not-regenerated) -----------
    def sdk_drift_step(self) -> None:
        """Cheap stamp check: does any TypeSpec contract hash differ from the
        stamps committed next to the generated clients? Catches the
        'TypeSpec edited, SDK not regenerated' drift on machines without the
        tsp toolchain (CI's regen-diff is the authoritative byte-identity
        check). Degraded (never blocks boot); strict mode counts it."""
        checker = Path(SCRIPT_DIR).parent / "bin" / "check_sdk_drift.py"
        if not checker.exists():
            self.record("sdk-drift-stamp", "skipped",
                        "bin/check_sdk_drift.py not present in this checkout")
            return
        try:
            res = subprocess.run(
                [sys.executable, str(checker), "--mode", "stamp"],
                capture_output=True, text=True, timeout=60, cwd=str(Path(SCRIPT_DIR).parent),
            )
        except Exception as e:
            self.record("sdk-drift-stamp", "degraded",
                        f"checker failed to run: {type(e).__name__}: {str(e)[:120]}")
            return
        if res.returncode == 0:
            last = next((ln for ln in res.stdout.splitlines() if ln.startswith("ok ")), "")
            self.record("sdk-drift-stamp", "ok", last or "all provider stamps match")
        elif res.returncode == 1:
            drift = [ln for ln in res.stdout.splitlines() if ln.startswith("DRIFT")]
            self.record("sdk-drift-stamp", "degraded",
                        "; ".join(d[:160] for d in drift) or "TypeSpec drift detected")
        else:
            self.record("sdk-drift-stamp", "degraded",
                        f"tool error (exit {res.returncode}): {(res.stderr or '')[-160:]}")

    # 6 ─ continuity digest preview (optional, --digest) -------------------
    def digest_preview(self) -> None:
        """Print the role continuity digest preview (v0, read-only).

        Continuity thread 65fe85a8: at session start, an adopted role gets a
        compacted view assembled from canonical surfaces (open inbox, open
        to-do threads, recent record metadata — metadata-only, no LLM, no
        chat recycling). Runs AFTER the lease step so the preview is shown
        precisely when the role is (or just became) adopted. Persistence
        into session_context_snapshots is continuity step 4, gated on the
        roundtable's Q1/Q2 — this step only PREVIEWS.

        Degrades, never fails the boot:
        - digest mode off        → [skip]
        - continuity package absent (PR #274 not merged yet) → [skip]
        - assembly error         → [degraded]
        - --dry-run              → [skip] (preview is a read, but honor
                                   dry-run's zero-surprise stance)
        """
        if not self.want_digest:
            return
        if self.dry_run:
            self.record("digest", "skipped", "dry-run: preview not assembled (zero-mutation stance)")
            return
        try:
            sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "python"))
            from continuity.digest import _live_fetchers, assemble_digest  # noqa: I252
        except Exception as e:  # noqa: BLE001 — absence is a skip, not a failure
            self.record("digest", "skipped",
                        f"continuity package not importable ({e.__class__.__name__}) "
                        "— digest (PR #274) not merged yet?")
            return
        try:
            fetched = _live_fetchers(self.role)
            flease = fetched[4] if len(fetched) == 5 else None  # v0.1+: lease binding
            fin, fth, frec, ceiling = fetched[:4]
            import inspect
            if flease is not None and "fetch_lease" in inspect.signature(
                    assemble_digest).parameters:
                # v0.1+ assembler: pass the lease fetcher (adoption-time binding)
                digest = assemble_digest(self.role, self.model, fin, fth, frec,
                                         ceiling, fetch_lease=flease)
            else:
                # pre-v0.1 assembler: assemble unbound (still a valid v0 preview)
                digest = assemble_digest(self.role, self.model, fin, fth, frec, ceiling)
            c = digest.get("counts", {})
            self.digest_summary = {"counts": c,
                                   "digest_version": digest.get("digest_version"),
                                   "sources_degraded": digest.get("sources_degraded")}
            self.record("digest", "ok",
                        f"preview assembled: inbox={c.get('open_inbox', 0)} "
                        f"threads={c.get('open_threads', 0)} "
                        f"records={c.get('recent_records', 0)} "
                        f"degraded={len(digest.get('sources_degraded', []))} "
                        f"disposition={digest.get('disposition')}")
            print(json.dumps(digest, indent=2, default=str))
            # ── Step-4 pre-stage: attempt snapshot persistence ───────────
            # persist_digest is adoption-gated (bound digests only) and inert
            # by table detection until V167 is applied (roundtable Q1/Q2).
            # Import-guarded: pre-step-4 continuity modules simply skip.
            try:
                from continuity.persist import persist_digest
                result = persist_digest(digest)
                status = "ok" if result.get("persisted") else "skipped"
                self.record("snapshot", status, result.get("reason", ""))
            except ImportError:
                self.record("snapshot", "skipped",
                            "persistence hook not present in this continuity module "
                            "(pre-step-4)")
            except Exception as e:  # noqa: BLE001 — persist hook must not fail the boot
                self.record("snapshot", "degraded",
                            f"persist hook error: {e.__class__.__name__}")
        except Exception as e:  # noqa: BLE001 — surface as degraded, keep booting
            self.record("digest", "degraded", f"assembly error: {e}")

    # 7 ─ coordination blackboard digest (default-on, --no-blackboard opts out)
    def blackboard_step(self) -> None:
        """Print the per-role coordination blackboard digest (V192 companion).

        Thread 88385a46 slice 2: at session start, render the role's buckets
        from nebula.v_coordination_blackboard (To Do policy ac2d1382) with a
        Redis TTL cache. DEFAULT-ON since the V192 rollout (operator directive
        2026-09-21): --no-blackboard opts out. --blackboard-advance also
        advances the role's inbox/todo checkpoints (the deliberate agent act
        the V192 design requires — never automatic).

        Degrades, never fails the boot (census lesson):
        - flag opted out             -> step absent
        - view absent (V192 inert)   -> [skipped] inert-skip
        - PG down / module absent    -> [degraded]/[skipped]
        - --dry-run                  -> [skipped] (zero-mutation stance)
        """
        if not self.want_blackboard:
            return
        if self.dry_run:
            self.record("blackboard", "skipped",
                        "dry-run: digest not rendered, checkpoints not advanced "
                        "(zero-mutation stance)")
            return
        sys.path.insert(0, os.path.join(SCRIPT_DIR, "..", "python"))
        try:
            from continuity.blackboard import RedisCache, render_role_digest
        except Exception as e:  # noqa: BLE001 — absence is a skip
            self.record("blackboard", "skipped",
                        f"blackboard module not importable ({e.__class__.__name__})")
            return
        try:
            dsn = _resolve_blackboard_dsn()
            redis_host, redis_port = _resolve_redis_endpoint()
            cache = RedisCache(host=redis_host, port=redis_port)
            if self.scope != DEFAULT_SCOPE:
                r = render_role_digest(self.role, dsn, cache=cache,
                                       advance=self.blackboard_advance,
                                       model=self.model, scope=self.scope)
            else:
                r = render_role_digest(self.role, dsn, cache=cache,
                                       advance=self.blackboard_advance,
                                       model=self.model)
            if r["status"] == "ok":
                print(r["format"])
                print(json.dumps(r["digest"], indent=2, default=str))
                self.record("blackboard", "ok",
                            f"digest rendered (cache {r['cache']})"
                            + (", checkpoints advanced"
                               if self.blackboard_advance else ""))
            elif r["status"] == "inert-skip":
                self.record("blackboard", "skipped", r["reason"])
            else:
                self.record("blackboard", "degraded", r.get("reason", "unknown"))
        except Exception as e:  # noqa: BLE001 — keep booting
            self.record("blackboard", "degraded",
                        f"render error: {e.__class__.__name__}")

    def run(self) -> int:
        state = self.preflight()
        self.tooling()
        print()
        if not state.get("nebula-mcp"):
            self.record("lease", "degraded", "skipped: nebula-mcp down")
            self.record("inbox", "degraded", "skipped: nebula-mcp down")
        else:
            self.lease()
            self.inbox()
        self.digest_preview()
        self.connection_record()
        self.attest_scan()
        self.attest_record()
        self.clock_in()
        self.sdk_drift_step()
        self.calendar_step()
        self.consolidate_step()
        self.blackboard_step()
        self.blackboard_advance_only = getattr(self, "blackboard_advance_only", False)
        if self.blackboard_advance_only:
            self.blackboard_advance_step()
        self.forums()
        self.forum_hygiene_step()
        self.procedures()
        return self.report()


def discover_peer(
    url: str,
    audience: str,
    origin_instance: str,
    revisions: str = "1.0",
    as_json: bool = False,
) -> int:
    """Opt-in read-only NC-04 peer discovery (--discover-peer).

    Queries GET <url>/api/correspondence/discovery, prints advertised visiting-role
    opportunities and required doctrine digests, and exits cleanly WITHOUT issuing
    leases, mutating pointers, or writing any local state.
    """
    base = url.rstrip("/")
    query = f"audience={_url_quote(audience, safe='')}&revisions={_url_quote(revisions, safe=',')}"
    endpoint = f"{base}/api/correspondence/discovery?{query}"
    req = urllib.request.Request(
        endpoint,
        method="GET",
        headers={
            "Accept": "application/json",
            "x-correspondence-origin": origin_instance,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        print(
            f"ERROR: peer discovery refused (HTTP {exc.code}) from {endpoint}: {body or exc.reason}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(f"ERROR: peer discovery failed for {endpoint}: {exc}", file=sys.stderr)
        return 1

    peer_id = data.get("peerInstanceId", origin_instance)
    policy_ver = data.get("policyVersion", "unknown")
    negotiated_rev = data.get("negotiatedRevision", revisions)
    contracts = data.get("contracts") or []
    opportunities = data.get("opportunities") or []

    print(
        f"== peer discovery (read-only, NC-04) ==\n"
        f"  endpoint: {base}\n"
        f"  origin: {peer_id} | audience: {data.get('audience', audience)} | "
        f"policy: {policy_ver} | revision: {negotiated_rev}\n"
        f"  contracts: {len(contracts)} | visiting opportunities: {len(opportunities)}"
    )
    if not opportunities:
        print("  opportunities: (none advertised)")
    else:
        for opp in opportunities:
            print(
                f"  - [{opp.get('opportunityId', '?')}] "
                f"role={opp.get('role', '?')} scope={opp.get('scope', '?')} "
                f"channel={opp.get('channel', '?')} "
                f"ttl<={opp.get('maxTtlSeconds', '?')}s budget<={opp.get('maxBudgetUnits', '?')} "
                f"class={opp.get('classification', '?')} state={opp.get('verificationState', '?')}\n"
                f"      requiredDoctrineDigest={opp.get('requiredDoctrineDigest', '')}"
            )
    if as_json:
        print(json.dumps(data, indent=2))
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="freebuff-boot.py",
        description="Freebuff-conformance boot shim: lease, clock-in, inbox, forums, procedures.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Usage:")[0],
    )
    ap.add_argument("--role", "-r", default=None, help="role name (e.g. engineer, DBA; required unless --discover-peer is set)")
    ap.add_argument("--model", default=os.environ.get("NEXUS_AGENT_MODEL", "freebuff/agent"),
                    help="model ID recorded on the lease and clock-in")
    ap.add_argument("--channel", default=DEFAULT_CHANNEL, help=f"lease channel (default {DEFAULT_CHANNEL})")
    ap.add_argument("--scope", default=os.environ.get("NEXUS_ROLE_SCOPE", DEFAULT_SCOPE),
                    help=f"isolation scope for concurrent sessions of the same role (default {DEFAULT_SCOPE}, env NEXUS_ROLE_SCOPE)")
    ap.add_argument("--session-id", default=os.environ.get("FREEBUFF_SESSION_ID"),
                    help="explicit session ID for timeclock & lease correlation (env FREEBUFF_SESSION_ID; auto-generated <role>:<scope>:<pid> when --scope != default)")
    ap.add_argument("--ttl", type=int, default=DEFAULT_TTL, help=f"lease ttl seconds (default {DEFAULT_TTL})")
    ap.add_argument("--budget", type=int, default=DEFAULT_BUDGET, help=f"lease budget units (default {DEFAULT_BUDGET})")
    ap.add_argument("--lease", choices=("auto", "skip"), default="auto",
                    help="auto = renew ACTIVE lease or issue new; skip = leave leases alone")
    ap.add_argument("--update-pointer", action="store_true",
                    help="advance the inbox pointer to the newest record after listing")
    ap.add_argument("--limit", type=int, default=50, help="max inbox records to list (default 50)")
    ap.add_argument("--dry-run", action="store_true",
                    help="pre-flight and plan only — perform NO mutations (no lease, no clock-in, no pointer write)")
    ap.add_argument("--strict", action="store_true",
                    help="exit 1 if any step is degraded/failed (default: degraded is reported, exit 0)")
    ap.add_argument("--json", action="store_true", help="append a machine-readable JSON report")
    ap.add_argument("--digest", action="store_true",
                    help="print the role continuity digest preview (v0, read-only) after "
                         "the lease step — adoption-gated continuity, thread 65fe85a8")
    ap.add_argument("--conn-record", action="store_true",
                    help="record the session affordance census (nebula.agent_connections, "
                         "V169): MCP tools, procedure cards, inbox, handoff, keychains "
                         "— inert until V169 is applied")
    ap.add_argument("--calendar", action="store_true", default=True,
                    help=argparse.SUPPRESS)  # default-on since PR #336; kept for back-compat
    ap.add_argument("--no-calendar", action="store_false", dest="calendar",
                    help="skip the session CalendarEvent (default-on): no kind=occurred "
                         "session-start event is appended to the local JSONL calendar")
    ap.add_argument("--consolidate", action="store_true", default=True,
                    help=argparse.SUPPRESS)  # default-on since the consolidate-wiring PR; kept for symmetry
    ap.add_argument("--no-consolidate", action="store_false", dest="consolidate",
                    help="skip the consolidation step (default-on, dormant until V184 "
                         "applies): no fold-back attempt at boot")
    ap.add_argument("--blackboard", action="store_true", default=True,
                    help="print the per-role coordination blackboard digest at "
                         "session start (V192 companion, thread 88385a46): To Do "
                         "policy buckets + inbox fold across the role's checkpoint "
                         "boundary, Redis-cached. DEFAULT-ON since the V192 rollout")
    ap.add_argument("--no-blackboard", action="store_false", dest="blackboard",
                    help="skip the blackboard digest (default-on): no render at boot")
    ap.add_argument("--blackboard-advance", action="store_true",
                    help="with --blackboard: also advance the role's inbox/todo "
                         "checkpoints to now() after a successful render (the "
                         "deliberate 'seen everything up to T' act — explicit, "
                         "never automatic)")
    ap.add_argument("--blackboard-advance-only", action="store_true",
                    help="END-OF-TURN session-protocol step: advance the role's "
                         "inbox/todo checkpoints without the full boot (no digest, "
                         "no lease, no clock-in). Run after the R17 inbox review; "
                         "mutates only coordination_checkpoints")
    ap.add_argument("--no-hygiene", action="store_false", dest="forum_hygiene",
                    help="skip the weekly forum-hygiene sweep (default-on, "
                         "weekly-gated, report-only staleness audit of the "
                         "issue forums)")
    ap.add_argument("--hygiene-force", action="store_true",
                    help="run the forum-hygiene sweep now, ignoring the "
                         "7-day gate (state stamp still updates)")
    ap.add_argument("--hygiene-state-dir", default=None,
                    help="directory for the sweep's weekly-gate state file "
                         "(default ~/.local/state/nexus)")
    ap.add_argument("--no-attest-scan", action="store_true",
                    help="skip the default read-only attest-scan (open V179 chains)")
    ap.add_argument("--attest", metavar="CITES_ID",
                    help="record an attestation citing the given verification_request "
                         "row (explicit, gated: G1/G2/G3 enforced client-side and "
                         "server-side; requires --evidence)")
    ap.add_argument("--evidence", metavar="REF[,REF...]",
                    help="comma-separated evidence refs for --attest (citable runs, "
                         "artifacts, txids — never bare claims)")
    ap.add_argument("--attest-session", metavar="SID",
                    help="optional session_id to stamp on the --attest row")
    ap.add_argument("--nexus-core-url", default=os.environ.get("NEXUS_CORE_URL"),
                    help="single-endpoint Gestalt JVM nexus-core base URL (env NEXUS_CORE_URL; "
                         "uses direct REST without MCP/TS services)")
    ap.add_argument("--discover-peer", metavar="URL", default=None,
                    help="opt-in read-only NC-04 peer discovery: query GET <URL>/api/correspondence/discovery, "
                         "print advertised visiting opportunities and required doctrine digests, and exit "
                         "without issuing leases, mutating pointers, or writing local state")
    ap.add_argument("--peer-audience", default=os.environ.get("NEXUS_PEER_AUDIENCE", "nexus-local"),
                    help="target audience for --discover-peer (default env NEXUS_PEER_AUDIENCE or nexus-local)")
    ap.add_argument("--origin-instance", default=os.environ.get("NEXUS_INSTANCE_ID", "nexus-local"),
                    help="caller origin instance ID sent in x-correspondence-origin for --discover-peer "
                         "(default env NEXUS_INSTANCE_ID or nexus-local)")
    args = ap.parse_args(argv)

    if args.discover_peer:
        return discover_peer(
            url=args.discover_peer,
            audience=args.peer_audience,
            origin_instance=args.origin_instance,
            as_json=args.json,
        )

    if not args.role:
        ap.error("the following arguments are required: --role/-r")

    if not args.nexus_core_url and McpClient is None:
        print(f"ERROR: nebula-mcp-client library not importable: {_MCP_IMPORT_ERROR}", file=sys.stderr)
        return 1
    if args.limit < 1 or args.ttl < 1 or args.budget < 1:
        print("ERROR: --limit/--ttl/--budget must be >= 1", file=sys.stderr)
        return 2

    boot = Boot(role=args.role, model=args.model, channel=args.channel, ttl=args.ttl,
                budget=args.budget, lease_policy=args.lease, update_pointer=args.update_pointer,
        limit=args.limit, dry_run=args.dry_run, strict=args.strict,
        want_digest=args.digest, want_conn=args.conn_record,
        want_attest_scan=not args.no_attest_scan,
        want_calendar=args.calendar,
        want_consolidate=args.consolidate,
        want_blackboard=args.blackboard,
        blackboard_advance=args.blackboard_advance,
        blackboard_advance_only=args.blackboard_advance_only,
        want_forum_hygiene=args.forum_hygiene,
        hygiene_force=args.hygiene_force,
        hygiene_state_dir=args.hygiene_state_dir,
        scope=args.scope,
        session_id=args.session_id,
        nexus_core_url=args.nexus_core_url)

    if args.attest:
        if not args.evidence:
            print("ERROR: --attest requires --evidence REF[,REF...] (G2: an "
                  "attestation without citable evidence is fabrication)", file=sys.stderr)
            return 2
        boot.attest_cmd = (args.attest,
                           [e.strip() for e in args.evidence.split(",") if e.strip()],
                           args.attest_session)
    if args.blackboard_advance_only:
        # End-of-turn protocol step: advance checkpoints, print the report, exit.
        # Deliberately NOT the full boot — no lease issue/renew, no clock-in, no
        # inbox pull. The lease state is still READ (never written) so a session
        # that reached the end of its turn without ever taking a lease sees that
        # as a degraded step instead of a clean report.
        boot.steps = []
        boot.lease_precheck()
        boot.blackboard_advance_step()
        return boot.report()

    code = boot.run()
    if args.json:
        print(json.dumps({"role": args.role, "model": args.model, "channel": args.channel,
                          "scope": boot.scope, "session_id": boot.session_id,
                          "dry_run": args.dry_run, "steps": boot.steps}, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
