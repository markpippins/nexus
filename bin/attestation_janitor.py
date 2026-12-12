#!/usr/bin/env python3
"""Attestation auto-merge janitor — land attested PRs without waiting on a human.

One cycle:
  1. Discover open PRs authored by the configured account (`gh api user`,
     override with JANITOR_AUTHOR).
  2. Prefilter candidates via the indexed attestation lookup
     (GET {NEBULA_BASE}/api/attestations?pr=N, same NEBULA_BASE convention as
     bin/merge_pr.py): rows -> attested. A 200 with ZERO rows is NOT yet a
     definitive absence: the index only sees canonical/legacy attestation
     shapes, so the prefilter probes tester mentions (the gate's
     ATT_SHAPE_UNSEEN input) and skips only when that probe is empty too
     (Decision 8 fix A — an empty index proves "no canonical rows", not "no
     tester approval"; defect 5c798810). Unreachable/404/ambiguous ->
     evaluate anyway (fail-safe; the gate's own scan fallback still decides).
  3. Run bin/merge_pr.py <N> --record-refusals in CHECK-ONLY mode (the flag
     only lets the gate record a refusal on the refused row and retire a
     refused row under an accepted successor; it never changes the verdict.
     Duplicate live attestations for the accepted head are retired under the
     accepted row on every accepted gate, flag or no flag — that is residue
     from a retry, not a verdict).
     Only if every gate passes: close the `to:tester` request rows that asked
     for this attestation (the Decision 24 supersede convention —
     archive-before-mutation — applied by bin/supersede-record.sh, plus a
     `supersedes:<req8>` back-link on the answering attestation). A request
     is left open when no live attestation services it: a withdrawn
     (retired/superseded) attestation is never a successor. The request
     shapes recognised are those in use — type:request,
     type:approval-request, type:verification-request and
     type:attestation-request — and a row counts as still asking unless it
     carries status:superseded/retired/done (so an untagged row is included;
     most of the backlog is untagged). Check-only cycles run the tool with
     --dry-run.
     A row only closes if its ask refers to the head being gated: a
     head:<sha> tag must match (prefix, >=7 hex), and a row without one must
     be no older than REQUEST_MAX_AGE_DAYS. An ask for a head that has since
     moved on stays open — otherwise a later head's attestation would
     retroactively "service" a request it never answered. Then:
     if --apply, merge via bin/merge_pr.py <N> --merge (the gate re-runs all
     checks at merge time), then post a change-log entry. If the sole failing
     gate is "pr open & ready" (draft state), promote with `gh pr ready` once
     and re-run the gate — a draft is never merged, and never promoted unless
     the attestation/CI gates already pass. If the sole failing gate is
     "ci green" with the empty-rollup marker ("no CI checks reported") while
     the attestation gate passes, the PR is REPAIRABLE: a close->reopen
     cycle at the UNCHANGED head re-fires the pull_request event against the
     current base (the Structure-stack recovery, 2026-09-24). Repairs are
     --apply only, rate-limited (60m cooldown, 3 lifetime attempts per PR),
     verified head-unchanged immediately before mutation, and change-logged
     per attempt. If three close/reopen attempts still leave the rollup
     empty, the janitor ESCALATES to the workflow_dispatch fallback: it
     dispatches the light gate workflows against the PR's head branch
     (the #535/#536 manual recovery), once per PR, head-verified,
     --apply only, change-logged. If instead the sole failing gate is
     `ci green` with code CI_PENDING — the CIR-5 signature: a check stuck
     IN_PROGRESS in the rollup while its Actions run already completed at
     this exact head (#673 manual `gh run rerun` precedent) — the janitor
     probes the PR's runs and RERUNS the completed-but-unfinalized run:
     cooldown 30m, 3 lifetime attempts per (PR, head), head-verified,
     --apply only, change-logged. Genuinely running runs are never touched,
     and a probe finding nothing stale leaves CI_PENDING on its ordinary
     silent-transient path.

Safety rails (all non-negotiable):
  - --merge is passed to the gate only after an immediately-preceding
    check-only run of the SAME gate exited 0 for the SAME head.
  - Default mode is check-only: without --apply nothing merges, promotes,
    repairs, reruns, posts, or changes any verdict. The gate's two
    attestation-bookkeeping writes ARE check-only by design: tagging a
    refusal onto the refused row and retiring a refused row under an accepted
    successor (--record-refusals), plus retiring duplicate same-head
    attestations under the accepted row (always), touch only attestation
    records — never a branch, a PR, a workflow run, or the gate outcome.
  - Per-cycle merge cap (default 3) bounds blast radius.
  - PRs already recorded as merged in the state file are skipped (idempotent
    across timer ticks).
  - Empty-CI-rollup repair (close/reopen) only ever fires when the PR is
    attested, the ONLY failing gate is the empty-rollup CI marker, and the
    head is unchanged at mutation time. Genuine CI failures are never
    repaired; a moved head aborts the repair and alerts; exhausting the
    attempt cap is surfaced once and then left for a human.
  - Stale-check-run repair (rerun) only ever fires when the PR is attested,
    the only failing gate is CI_PENDING, the probe found a run that already
    completed but never finalized its check-run at the unchanged head, and
    --apply is set. A genuinely running run is never rerun; cooldown (30m)
    and a 3-attempt lifetime cap per (PR, head) bound it like the other
    rungs; exhausting the cap is surfaced once and left for a human.
  - The janitor never edits branches, never forces anything, never bypasses
    a gate: a BYPASS line in the gate report is treated as failure.
  - Request close-out never targets a withdrawn attestation and never
    re-closes an already-superseded request row; --no-request-close turns it
    off entirely. It also refuses rows whose head tag does not match the
    gated head, and untagged rows older than REQUEST_MAX_AGE_DAYS (14d), so a
    stale ask cannot be closed by an unrelated later attestation.

Change-log audit trail — every ACTION is logged to the Assembly change-log
forum via bin/post-change-log.sh, individually:
  - merged    : gated squash-merge issued (with head + gate evidence)
  - promoted  : attested draft raised to ready (substantive gates already passed)
  - repair    : empty-rollup close/reopen attempted (head verified unchanged)
  - repair-blocked: repair impossible — head moved or attempts exhausted
                    (human attention requested)
  - refused   : an ATTESTED PR the gate refused (anomaly — surfaced loudly).
                Classified by structured gate-failure codes (bin/gate_codes.py,
                spec 86017db0) and deduplicated on (kind, PR, codes, head): a
                repeat refusal at the same head posts ONCE, not once per tick.
                A refusal carrying ATT_TIMESTAMP_MISSING routes as a SERVER
                DEFECT finding deduplicated ACROSS PRs and heads (one post per
                episode): one record-endpoint serialization regression blocks
                many PRs at once, and the action required is operator-side,
                not the tester-side re-attestation the staleness codes route to.
  - bypass    : gate report contained BYPASS; merge refused
  - cap-hold  : attested+gated PR deferred by the per-cycle cap
Routine "not attested yet" skips are NOT change-logged (a 15-minute timer
over N open PRs would flood the forum); they are recorded in the state
file's per-run summary instead.

Deployment: systemd user units bin/attestation-janitor.{service,timer}
(in-repo source-of-truth doctrine, same as nexus-todo-lifecycle / sdk-drift-stamp).

Dual-runnable tests: python3 bin/tests/test_attestation_janitor.py
(or pytest bin/tests/test_attestation_janitor.py).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Union

# Sibling module (bin/gate_codes.py); shim keeps the import working when this
# file is loaded by path in tests (importlib) rather than run as a script.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gate_codes

BIN_DIR = Path(__file__).resolve().parent
MERGE_PR = BIN_DIR / "merge_pr.py"
POST_CHANGE_LOG = BIN_DIR / "post-change-log.sh"
DEFAULT_NEBULA_BASE = os.environ.get("NEBULA_BASE", "http://localhost:3101")
DEFAULT_STATE = os.path.expanduser("~/.cache/attestation-janitor.json")

PROMOTABLE_FAIL = "pr open & ready"

# Empty-rollup repair: the fail-closed marker merge_pr.py emits when the
# PR's check-rollup is EMPTY (no runs ever fired against the current base).
# Distinguishable from a genuine CI failure (non-empty rollup, real detail).
EMPTY_CI_MARKER = "no CI checks reported"
REPAIR_COOLDOWN_S = 60 * 60   # min spacing between repair attempts per PR
REPAIR_MAX_ATTEMPTS = 3       # lifetime close/reopen attempts per PR

# Stale-check-run repair (CIR-5 class, third rung): the statusCheckRollup can
# show a check stuck IN_PROGRESS while the underlying Actions run has already
# COMPLETED at the exact PR head — GitHub failed to finalize the check-run
# row (#673 needed a manual `gh run rerun 36642067144`; #683 self-resolved).
# The gate refuses CI_PENDING, which routes as a silent transient, so without
# this rung nothing converges until a human notices. The rerun is safe
# precisely because the run already proved itself at the pinned head — the
# check-run row is a stale projection; genuinely running runs are untouched.
STALE_CHECKRUN_COOLDOWN_S = 30 * 60   # min spacing per (PR, head)
STALE_CHECKRUN_MAX_ATTEMPTS = 3       # lifetime reruns per (PR, head)

# Dispatch-fallback ladder (second rung): after REPAIR_MAX_ATTEMPTS
# close/reopen cycles leave the rollup empty, dispatch these light gate
# workflows against the head branch. They carry both pull_request and
# workflow_dispatch triggers and no required inputs, so a dispatch run
# populates the rollup exactly like the event the PR never fired.
# Override with JANITOR_DISPATCH_WORKFLOWS (comma-separated) if the gate
# set changes. Deliberately excludes the heavy e2e/image/wr-conf suites:
# the gate needs a non-empty all-green rollup, not the full matrix.
DISPATCH_WORKFLOWS = [
    s.strip()
    for s in os.environ.get(
        "JANITOR_DISPATCH_WORKFLOWS",
        "wf-lint.yml,sdk-drift-guard.yml,seed-guard.yml,apidocs.yml",
    ).split(",")
    if s.strip()
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gh_json(*args: str, runner: Optional[Callable] = None) -> Any:
    run = runner or subprocess.run
    proc = run(["gh", *args], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {proc.stderr.strip()[:200]}")
    return json.loads(proc.stdout)


def discover_open_prs(
    authors: Union[str, Iterable[str]], runner: Callable
) -> List[Dict[str, Any]]:
    """Open PRs authored by any of `authors`, oldest first (stable order).

    A single string keeps the historical signature. Multiple authors are
    queried one `gh pr list` per author (the API has no OR filter over
    authors) and deduplicated by PR number — the vendor path adds
    `app/dependabot` alongside the operator's own account, and a PR must
    never be gated twice in one cycle.
    """
    if isinstance(authors, str):
        authors = [authors]
    by_number: Dict[int, Dict[str, Any]] = {}
    for author in authors:
        prs = gh_json(
            "pr", "list", "--state", "open", "--author", author,
            "--json", "number,isDraft,headRefOid,title", "--limit", "200",
            runner=runner,
        )
        for pr in prs or []:
            by_number.setdefault(pr["number"], pr)
    return sorted(by_number.values(), key=lambda p: p["number"])


def _urlopen_json(url: str, timeout: int = 8) -> Any:
    """GET `url`, return parsed JSON; raise on non-200 / unreachable / bad JSON."""
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"unexpected status {resp.status} for {url}")
        return json.loads(resp.read().decode("utf-8"))


def attestation_prefilter(
    pr_number: int,
    base_url: str,
    http_get: Optional[Callable[[str], Any]] = None,
) -> Optional[bool]:
    """True=attested, False=proven unattested, None=unknown (evaluate anyway).

    Uses the same endpoint the gate's indexed path uses. Rows -> attested.
    On an EMPTY result, a definitive absence is NOT claimed until the same
    tester-mentions probe the gate uses (GET /api/agent-records?role=tester
    &tag=pr:N — the ATT_SHAPE_UNSEEN input) also comes back empty (Decision 8
    fix A, triage a61218dd, defect 5c798810): a legacy-shape attestation
    (report + type:approval + status:attested) is invisible to the indexed
    shape filter, so an empty index proves "no canonical rows", not "no
    tester approval". Mentions present -> None (the gate runs and emits
    ATT_SHAPE_UNSEEN through the adjudication routing). Probe unusable
    (endpoint down, bad shape) -> None (fail-safe: the gate + its scan
    fallback remain the authority).
    """
    fetch = http_get or _urlopen_json
    url = f"{base_url.rstrip('/')}/api/attestations?pr={pr_number}"
    mentions_url = (
        f"{base_url.rstrip('/')}/api/agent-records"
        f"?role=tester&tag=pr:{pr_number}&limit=3"
    )
    try:
        data = fetch(url)
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return None
        if data["items"]:
            return True
        # Empty index: probe tester mentions before claiming a definitive
        # absence. Any doubt here means UNKNOWN, never a skip — the pre-#608
        # "definitive empty" call is exactly what hid #565/#568.
        mentions = fetch(mentions_url)
        if (
            isinstance(mentions, dict)
            and isinstance(mentions.get("items"), list)
            and not mentions["items"]
        ):
            return False
        return None
    except Exception:
        # Fail-safe: a lookup error (either call) is never a definitive skip.
        return None


def run_gate(pr_number: int, runner: Callable) -> "subprocess.CompletedProcess":
    return runner(
        [sys.executable, str(MERGE_PR), str(pr_number), "--record-refusals"],
        capture_output=True, text=True, timeout=180,
    )


def gate_failed_only_on_draft(proc: "subprocess.CompletedProcess", is_draft: bool) -> bool:
    """True when the only [FAIL] line is the draft-state gate."""
    if proc.returncode != 1 or not is_draft:
        return False
    fails = [ln for ln in proc.stdout.splitlines() if "[FAIL]" in ln]
    return bool(fails) and all(PROMOTABLE_FAIL in ln for ln in fails)


def _gate_fail_lines(proc: "subprocess.CompletedProcess") -> List[str]:
    return [ln.split("[FAIL]", 1)[1].strip() for ln in proc.stdout.splitlines() if "[FAIL]" in ln]


def _refusal_codes(proc: "subprocess.CompletedProcess") -> List[str]:
    """Structured gate-failure codes (gate_codes, spec 86017db0) from the
    gate report. Empty for reports predating code emission -- callers fall
    back to the generic path."""
    return gate_codes.extract_codes(proc.stdout)


def _gate_pass_lines(proc: "subprocess.CompletedProcess") -> List[str]:
    return [ln.split("[PASS]", 1)[1].strip() for ln in proc.stdout.splitlines() if "[PASS]" in ln]


def _sole_fail_is_empty_ci(proc: "subprocess.CompletedProcess") -> bool:
    """Sole failing gate is `ci green` with the empty-rollup marker."""
    fails = _gate_fail_lines(proc)
    return (
        len(fails) == 1
        and fails[0].startswith("ci green")
        and EMPTY_CI_MARKER in fails[0]
    )


def _attestation_gate_passes(proc: "subprocess.CompletedProcess") -> bool:
    return any(ln.startswith("tester attestation") for ln in _gate_pass_lines(proc))


def _sole_fail_is_pending_ci(proc: "subprocess.CompletedProcess") -> bool:
    """Sole failing gate is `ci green` with structured code CI_PENDING."""
    fails = _gate_fail_lines(proc)
    return (
        len(fails) == 1
        and fails[0].startswith("ci green")
        and f"({gate_codes.CI_PENDING})" in fails[0]
    )


SUPERSEDE_TOOL = BIN_DIR / "supersede-record.sh"
REQUEST_INBOX_TAG = "to:tester"

# Request shapes actually in use (2026-11-22 census of to:tester rows):
#   type:request             the original shape (11 open)
#   type:approval-request    tester's older ask (#623/#628 family, #674)
#   type:verification-request  "Tester verification requested: PR #N" (#1035)
#   type:attestation-request  "Attestation requested" (#550, #668, #848, #855)
# A close-out keyed on `type:request` alone could never close the last two,
# which is the majority of the still-asking backlog.
REQUEST_TYPE_TAGS = frozenset({
    "type:request",
    "type:approval-request",
    "type:verification-request",
    "type:attestation-request",
})

# A request stops asking when it is superseded, retired, or explicitly done.
# Everything else — status:open, status:claimed, status:in_progress, a
# non-terminal marker like status:action-needed, or (very often) NO status tag
# at all — still asks. The no-status case is not an edge: 40 of the 67
# request-shaped rows carry no status tag, including the #1035
# type:verification-request row, so requiring status:open would leave the
# exact row this widening exists for permanently open.
REQUEST_CLOSED_STATUS_TAGS = frozenset({
    "status:superseded",
    "status:retired",
    "status:done",
})

# A request only services the gate that answered THAT ask. Rows that pin a
# head (`head:<sha>`, which the tester's verification-request shape does)
# must match the gated head; rows without one can only be bounded by age.
# Without a bound, an old ask would be closed because a LATER head passed —
# recording a service that never happened. #1035's row names head 99b4b4e2
# from weeks ago while the PR has moved on; the old code would have closed it
# the moment anything attested the current head.
REQUEST_MAX_AGE_DAYS = 14  # mirrors record_hygiene_sweep's staleness horizon
MIN_HEAD_PREFIX = 7
HEAD_TAG = "head:"


def _head_shas(record: Dict[str, Any]) -> List[str]:
    """Every `head:<sha>` tag on the row, lowercased."""
    tags = (str(t).strip().lower() for t in record.get("tags") or [])
    return [t[len(HEAD_TAG):] for t in tags
            if t.startswith(HEAD_TAG) and len(t) > len(HEAD_TAG)]


def _head_matches(tag_sha: str, head: str) -> bool:
    """Prefix match either direction, never on fewer than 7 hex chars."""
    a, b = (tag_sha or "").strip().lower(), (head or "").strip().lower()
    if min(len(a), len(b)) < MIN_HEAD_PREFIX:
        return False
    return a.startswith(b) or b.startswith(a)


def request_bounds(record: Dict[str, Any], head: str, now_ms: float) -> "tuple[bool, str]":
    """(may_close, reason) — does this ask refer to the head being gated?

    A head-tagged row must match `head`. Untagged rows fall back to age; a row
    with neither a usable head tag nor a usable createdAt is refused
    (fail-closed): its freshness cannot be established at all.
    """
    shas = _head_shas(record)
    if shas:
        return (True, "head-match") if any(_head_matches(s, head) for s in shas) else (False, "head-mismatch")
    created = _merge_pr()._created_ms_of(record)
    if created is None:
        return False, "undated"
    if now_ms - created > REQUEST_MAX_AGE_DAYS * 86400 * 1000:
        return False, "stale-age"
    return True, "age-ok"

_merge_pr_module: Any = None


def _merge_pr() -> Any:
    """Load bin/merge_pr.py by path (once) to reuse its attestation
    predicates. The close-out must agree with the gate on what counts as an
    attestation and on what a withdrawal means; re-deriving either here is
    how the two drifted apart before."""
    global _merge_pr_module
    if _merge_pr_module is None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("merge_pr_for_janitor", MERGE_PR)
        mod = importlib.util.module_from_spec(spec)
        # Register before executing: merge_pr.py defines @dataclass rows and
        # dataclasses resolves string annotations via sys.modules[cls.__module__],
        # which is None for a module loaded by path that was never registered.
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        _merge_pr_module = mod
    return _merge_pr_module


def _http_json_request(url: str, payload: Dict[str, Any], method: str, timeout: int = 15) -> Any:
    """JSON request that MUTATES (PATCH). Kept separate from _urlopen_json so
    read-only callers cannot accidentally acquire write behaviour."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def _records_by_tag(
    base_url: str,
    tag: str,
    http_get: Optional[Callable[[str], Any]] = None,
    limit: int = 200,
) -> List[Dict[str, Any]]:
    """Rows carrying `tag` (nebula-srv filters this server-side)."""
    fetch = http_get or _urlopen_json
    url = f"{base_url.rstrip('/')}/api/agent-records?tag={tag}&limit={limit}"
    data = fetch(url)
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise RuntimeError(f"unexpected agent-records payload for tag {tag!r}")
    return [r for r in data["items"] if isinstance(r, dict)]


def open_request_rows(records: Iterable[Dict[str, Any]], pr_number: int) -> List[Dict[str, Any]]:
    """`to:tester` request rows for this PR that are still asking.

    Requires a request type (REQUEST_TYPE_TAGS), to:tester, a PR mention, and
    NO closed status. A row already superseded/retired/done is never re-closed.
    """
    mentions = _merge_pr().attestation_mentions_pr
    out = []
    for rec in records:
        tags = {str(t or "").lower() for t in (rec.get("tags") or [])}
        if not (tags & REQUEST_TYPE_TAGS):
            continue
        if tags & REQUEST_CLOSED_STATUS_TAGS:
            continue
        if REQUEST_INBOX_TAG not in tags:
            continue
        if not mentions(rec, pr_number):
            continue
        out.append(rec)
    return out


def select_servicing_attestation(
    attestations: Iterable[Dict[str, Any]],
) -> "tuple[Optional[Dict[str, Any]], str]":
    """Pick the attestation that serviced the request, or explain why none did.

    Only attestation-SHAPED, non-withdrawn rows qualify. The newest such row
    wins (the last to land is the authoritative servicing); every other one is
    reported to the caller so the pointer reason can name it.

    A request whose only attestation-shaped rows are withdrawn returns
    (None, "only-withdrawn") — a retirement or supersession is not a service, and a
    pointer must never name a tombstone.
    """
    mp = _merge_pr()
    shaped = [r for r in attestations if mp.is_attestation_record(r)]
    live = [r for r in shaped if not mp.is_withdrawn(r)]
    if not live:
        return None, ("only-withdrawn" if shaped else "no-attestation")
    live.sort(key=lambda r: _parse_float(r.get("createdAt")))
    return live[-1], "serviced"


def close_serviced_requests(
    pr_number: int,
    base_url: str,
    apply: bool,
    *,
    http_get: Optional[Callable[[str], Any]] = None,
    http_patch: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
    runner: Optional[Callable] = None,
    out: Any = sys.stdout,
    head: str = "",
    now_ms: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Close the `to:tester` request rows this PR's passing gate serviced.

    Returns one outcome dict per request row considered. Never raises: a
    lookup or tool failure is reported and returned (the merge decision is
    independent of request bookkeeping), but the caller treats a "failed"
    outcome as a tool error.
    """
    runner = runner or subprocess.run
    mp = _merge_pr()
    outcomes: List[Dict[str, Any]] = []
    if now_ms is None:
        now_ms = time.time() * 1000
    # One lookup, keyed the same way the gate keys attestations: the PR's own
    # tags. Scanning the `to:tester` inbox instead would be both wider and
    # weaker — the endpoint pages, so an old request row falls outside the
    # newest window (that is how #674 was missed on the first live dry-run)
    # while every row it did return still needs PR matching by hand.
    try:
        rows: Dict[str, Dict[str, Any]] = {}
        for tag in (f"pr:{pr_number}", f"gate:{pr_number}"):
            for rec in _records_by_tag(base_url, tag, http_get):
                if rec.get("id"):
                    rows[str(rec["id"])] = rec
    except Exception as exc:  # lookup failure must not block a merge
        print(f"  #{pr_number}: close-out skipped — record lookup failed ({exc})", file=out)
        return [{"pr": pr_number, "outcome": "lookup-failed", "detail": str(exc)}]

    requests_ = open_request_rows(rows.values(), pr_number)
    if not requests_:
        return outcomes

    chosen, why = select_servicing_attestation(rows.values())
    for req in requests_:
        req_id = str(req.get("id") or "")
        if not req_id:
            continue
        if chosen is None:
            detail = (
                "only withdrawn attestation(s) — left open (a retirement is not a service)"
                if why == "only-withdrawn"
                else "no attestation record — left open"
            )
            print(f"  #{pr_number}: request {req_id[:8]} {detail}", file=out)
            outcomes.append({"pr": pr_number, "request": req_id, "outcome": "kept-open",
                             "reason": why})
            continue

        may_close, bound = request_bounds(req, head, now_ms)
        if not may_close:
            detail = {
                "head-mismatch": f"ask names a different head than {(head or '?')[:8]} — left open",
                "stale-age": f"older than {REQUEST_MAX_AGE_DAYS}d and carries no head tag — left open",
                "undated": "no usable head tag or createdAt — left open",
            }[bound]
            print(f"  #{pr_number}: request {req_id[:8]} {detail}", file=out)
            outcomes.append({"pr": pr_number, "request": req_id, "outcome": "kept-open",
                             "reason": bound})
            continue

        att_id = str(chosen.get("id"))
        others = [str(r.get("id"))[:8] for r in rows.values()
                  if r.get("id") != att_id
                  and mp.is_attestation_record(r) and not mp.is_withdrawn(r)]
        reason = f"serviced: PR #{pr_number} attested (gate pass){'' if not others else '; also ' + ', '.join(others)}"
        cmd = ["bash", str(SUPERSEDE_TOOL), "supersede", "--old", req_id,
               "--new", att_id, "--reason", reason]
        if not apply:
            cmd.append("--dry-run")
        proc = runner(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode != 0:
            print(
                f"  #{pr_number}: request {req_id[:8]} supersede FAILED "
                f"({(proc.stderr or proc.stdout).strip()[:160]}) — left as-is",
                file=out,
            )
            outcomes.append({"pr": pr_number, "request": req_id, "attestation": att_id,
                             "outcome": "failed"})
            continue
        if not apply:
            print(f"  #{pr_number}: request {req_id[:8]} would be superseded by {att_id[:8]} (check-only)", file=out)
            outcomes.append({"pr": pr_number, "request": req_id, "attestation": att_id,
                             "outcome": "planned"})
            continue

        # Back-link on the successor: `supersedes:<req8>`. The catalog's
        # terminal-successor exemption applies — a status:done attestation
        # keeps that status (two lifecycle statuses on one row would be
        # false), so only the provenance tag is added.
        backlink = f"supersedes:{req_id[:8]}"
        tags = list(chosen.get("tags") or [])
        if backlink not in tags:
            try:
                patch = http_patch or (
                    lambda url, body: _http_json_request(url, body, "PATCH")
                )
                patch(f"{base_url.rstrip('/')}/api/agent-records/{att_id}",
                      {"tags": tags + [backlink]})
            except Exception as exc:
                print(
                    f"  #{pr_number}: request {req_id[:8]} superseded, but back-link "
                    f"{backlink} on {att_id[:8]} FAILED ({exc})",
                    file=out,
                )
                outcomes.append({"pr": pr_number, "request": req_id, "attestation": att_id,
                                 "outcome": "failed"})
                continue
        print(f"  #{pr_number}: request {req_id[:8]} superseded by {att_id[:8]} ({backlink})", file=out)
        outcomes.append({"pr": pr_number, "request": req_id, "attestation": att_id,
                         "outcome": "superseded"})
    return outcomes


def find_stale_checkrun(
    num: int,
    head_full: str,
    runner: Callable,
    out: Any = sys.stdout,
) -> Optional[str]:
    """Return the run ID of a completed-but-unfinalized Actions run, if any.

    CIR-5 probe: `gh run list` for the repo, looking for a run whose status
    is COMPLETED but whose conclusion is not a terminal value — the workflow
    finished while its check-run row never finalized. Runs on other head
    SHAs are ignored (sha prefix match when both sides are known), and a
    genuinely running run (status != completed) is never a candidate.
    Returns None when nothing is stale or the probe itself fails (failing
    safe: the next cycle re-probes; CI_PENDING stays a silent transient).
    """
    terminal = {
        "success", "failure", "cancelled", "skipped", "neutral",
        "timed_out", "action_required", "startup_failure",
    }
    try:
        proc = runner(
            ["gh", "run", "list", "--limit", "20", "--json",
             "databaseId,status,conclusion,headSha"],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip()[:160] or f"exit={proc.returncode}")
        runs = json.loads(proc.stdout or "[]")
    except (RuntimeError, ValueError) as exc:
        print(f"  #{num}: stale-checkrun probe failed — {exc}; no repair this cycle", file=out)
        return None
    for run in runs if isinstance(runs, list) else []:
        if str(run.get("status") or "").lower() != "completed":
            continue
        conclusion = str(run.get("conclusion") or "").lower()
        if conclusion in terminal:
            continue
        sha = str(run.get("headSha") or "").lower()
        if sha and head_full and not head_full.lower().startswith(sha[:7]):
            continue
        return str(run.get("databaseId") or "")
    return None


def _parse_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _parse_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def repair_empty_rollup(
    num: int,
    head_full: str,
    rec: Dict[str, Any],
    now_s: float,
    apply: bool,
    runner: Callable,
    out: Any = sys.stdout,
) -> str:
    """Attempt the empty-rollup repair (close->reopen) for one PR.

    Rails, in order: head-unchanged verification (abort + alert on drift),
    lifetime attempt cap (exhaustion alerted once), cooldown (silent wait),
    --apply gate (check-only prints intent and mutates nothing). Returns one
    of: 'done', 'cooldown', 'capped', 'head-moved', 'failed', 'readonly'.
    Attempts are recorded only after a successful close+reopen cycle.
    """
    # 1. Head verification BEFORE anything else: the repair is only sound at
    #    the exact head the attestation pinned.
    try:
        current = gh_json("pr", "view", str(num), "--json", "headRefOid", runner=runner).get("headRefOid", "")
    except RuntimeError as exc:
        print(f"  #{num}: repair aborted — head lookup failed: {exc}", file=out)
        return "failed"
    if current != head_full:
        print(f"  #{num}: repair aborted — head moved since discovery ({head_full[:12]} -> {current[:12]})", file=out)
        if not rec.get("head_moved_at"):
            # Alert once per drift event, not on every tick.
            if not post_change_log(
                f"attestation-janitor: repair-blocked — PR #{num} head moved under an active attestation",
                f"bin/attestation_janitor.py at {_now_iso()}: empty-rollup repair for PR #{num} "
                f"aborted: discovery head {head_full[:12]} but live head is {current[:12]}. "
                "A new push invalidates any pinned attestation — human attention requested.",
            ):
                print(f"  #{num}: WARNING — change-log post failed (abort itself succeeded)", file=out)
            rec["head_moved_at"] = _now_iso()
        return "head-moved"

    attempts = _parse_int(rec.get("attempts"))
    if attempts >= REPAIR_MAX_ATTEMPTS:
        if not rec.get("exhausted_logged"):
            print(f"  #{num}: repair attempts exhausted ({attempts}/{REPAIR_MAX_ATTEMPTS}) — escalating to dispatch fallback", file=out)
            if post_change_log(
                f"attestation-janitor: PR #{num} close/reopen repairs exhausted — escalating to dispatch fallback",
                f"bin/attestation_janitor.py at {_now_iso()}: PR #{num} (head {head_full[:12]}) is "
                f"attested but its CI rollup is still empty after {attempts} close/reopen repairs "
                f"(cooldown {REPAIR_COOLDOWN_S // 60}m). The reopen events are not producing "
                "check runs — the workflow_dispatch fallback fires next (gate workflows "
                "against the head branch, as done manually for #535/#536).",
            ):
                rec["exhausted_logged"] = True
        return _dispatch_fallback(num, rec, apply, runner, out)

    last = _parse_float(rec.get("last_attempt"))
    if last and (now_s - last) < REPAIR_COOLDOWN_S:
        wait = int(REPAIR_COOLDOWN_S - (now_s - last))
        print(f"  #{num}: repair cooldown — next attempt eligible in ~{wait // 60}m", file=out)
        return "cooldown"

    if not apply:
        print(f"  #{num}: repairable (close/reopen at unchanged head {head_full[:12]}) — would fire under --apply", file=out)
        return "readonly"

    close = runner(["gh", "pr", "close", str(num)], capture_output=True, text=True, timeout=60)
    if close.returncode != 0:
        print(f"  #{num}: repair close FAILED: {close.stderr.strip()[:160]}", file=out)
        return "failed"
    reopen = runner(["gh", "pr", "reopen", str(num)], capture_output=True, text=True, timeout=60)
    if reopen.returncode != 0:
        print(f"  #{num}: repair reopen FAILED — PR IS CLOSED: {reopen.stderr.strip()[:160]} — human attention required", file=out)
        post_change_log(
            f"attestation-janitor: repair FAILED mid-cycle — PR #{num} closed but not reopened",
            f"bin/attestation_janitor.py at {_now_iso()}: the close/reopen repair for PR #{num} "
            f"completed the close but the reopen failed ({reopen.stderr.strip()[:200]}). "
            "The PR is left CLOSED at head " + head_full[:12] + " — human attention required.",
        )
        return "failed"

    rec["attempts"] = attempts + 1
    rec["last_attempt"] = now_s
    rec["last_attempt_iso"] = _now_iso()
    rec["last_head"] = head_full[:12]
    print(f"  #{num}: repair fired (close/reopen at unchanged head {head_full[:12]}, attempt {attempts + 1}/{REPAIR_MAX_ATTEMPTS}) — CI will re-run against the current base", file=out)
    if not post_change_log(
        f"attestation-janitor: empty-CI-rollup repair for PR #{num} (close/reopen)",
        f"bin/attestation_janitor.py at {_now_iso()}: PR #{num} is attested but its CI rollup "
        f"was EMPTY (no pull_request run ever fired against the current base; marker: '" + EMPTY_CI_MARKER + "'). "
        f"Repair fired: close->reopen at the UNCHANGED head {head_full[:12]} to re-fire the "
        f"pull_request event (head pin preserved; the gate re-runs before any merge). "
        f"Attempt {attempts + 1}/{REPAIR_MAX_ATTEMPTS}, cooldown {REPAIR_COOLDOWN_S // 60}m.",
    ):
        print(f"  #{num}: WARNING — change-log post failed (repair itself succeeded)", file=out)
    return "done"


def _dispatch_fallback(
    num: int,
    rec: Dict[str, Any],
    apply: bool,
    runner: Callable,
    out: Any = sys.stdout,
) -> str:
    """Second rung of the repair ladder: dispatch gate workflows at the branch.

    Fires once per PR (guard flag recorded only after every dispatch
    succeeded; a partial failure leaves the flag unset so the next tick
    retries). Check-only prints intent and mutates nothing. Returns
    'dispatched', 'waited', 'readonly', or 'failed'.
    """
    if rec.get("dispatch_attempted"):
        print(f"  #{num}: dispatch fallback already fired ({rec.get('dispatch_at_iso', '?')}) — waiting for CI", file=out)
        return "waited"
    if not apply:
        print(f"  #{num}: dispatch fallback pending ({len(DISPATCH_WORKFLOWS)} gate workflows) — would fire under --apply", file=out)
        return "readonly"

    try:
        branch = gh_json("pr", "view", str(num), "--json", "headRefName", runner=runner).get("headRefName", "")
    except RuntimeError as exc:
        print(f"  #{num}: dispatch fallback failed — branch lookup error: {exc}", file=out)
        return "failed"
    if not branch:
        print(f"  #{num}: dispatch fallback failed — empty head branch name (fork PR?)", file=out)
        return "failed"

    for wf in DISPATCH_WORKFLOWS:
        d = runner(["gh", "workflow", "run", wf, "--ref", branch],
                   capture_output=True, text=True, timeout=60)
        if d.returncode != 0:
            print(f"  #{num}: dispatch fallback FAILED on {wf}: {d.stderr.strip()[:160]} — will retry next tick", file=out)
            return "failed"

    rec["dispatch_attempted"] = True
    rec["dispatch_at"] = time.time()
    rec["dispatch_at_iso"] = _now_iso()
    rec["dispatch_workflows"] = list(DISPATCH_WORKFLOWS)
    rec["dispatch_branch"] = branch
    print(f"  #{num}: dispatch fallback fired — {len(DISPATCH_WORKFLOWS)} gate workflows dispatched against '{branch}'; rollup populates as they complete", file=out)
    if not post_change_log(
        f"attestation-janitor: dispatch fallback fired for PR #{num}",
        f"bin/attestation_janitor.py at {_now_iso()}: PR #{num} (head {branch}) remained "
        "empty-rollup after the close/reopen ladder, so the gate workflows were "
        f"dispatched against the head branch (manual-recovery precedent #535/#536): "
        f"{', '.join(DISPATCH_WORKFLOWS)}. The merge gate re-runs and decides on a "
        "later cycle once the rollup is populated.",
    ):
        print(f"  #{num}: WARNING — change-log post failed (dispatch itself succeeded)", file=out)
    return "dispatched"


def repair_stale_checkrun(
    num: int,
    head_full: str,
    rec: Dict[str, Any],
    now_s: float,
    apply: bool,
    runner: Callable,
    out: Any = sys.stdout,
) -> str:
    """Attempt the stale-check-run repair (rerun) for one PR.

    CIR-5 class: a check stuck IN_PROGRESS in the rollup while the underlying
    Actions run already completed at this exact head. Mirrors
    repair_empty_rollup's rails, in order: head-unchanged verification (abort
    + alert once on drift), probe for the stale run (none -> ordinary
    transient), lifetime attempt cap per (PR, head) (exhaustion alerted
    once), cooldown (silent wait), --apply gate (check-only prints intent and
    mutates nothing). The rerun targets only runs the probe proved completed;
    the gate re-runs on a later cycle and a repair never merges. Returns one
    of: 'done', 'cooldown', 'capped', 'head-moved', 'failed', 'readonly',
    'nothing-stale'.
    """
    # 1. Head verification BEFORE anything else: the repair is only sound at
    #    the exact head the attestation pinned.
    try:
        current = gh_json("pr", "view", str(num), "--json", "headRefOid", runner=runner).get("headRefOid", "")
    except RuntimeError as exc:
        print(f"  #{num}: stale-checkrun repair aborted — head lookup failed: {exc}", file=out)
        return "failed"
    if current != head_full:
        print(f"  #{num}: stale-checkrun repair aborted — head moved since discovery ({head_full[:12]} -> {current[:12]})", file=out)
        if not rec.get("head_moved_at"):
            if not post_change_log(
                f"attestation-janitor: repair-blocked — PR #{num} head moved during stale-checkrun repair",
                f"bin/attestation_janitor.py at {_now_iso()}: stale-checkrun (CIR-5) repair for "
                f"PR #{num} aborted: discovery head {head_full[:12]} but live head is "
                f"{current[:12]}. A new push invalidates any pinned attestation — human "
                "attention requested.",
            ):
                print(f"  #{num}: WARNING — change-log post failed (abort itself succeeded)", file=out)
            rec["head_moved_at"] = _now_iso()
        return "head-moved"

    # 2. Probe: is there actually a completed-but-unfinalized run at this
    #    head? No -> this is ordinary CI_PENDING; stay on the silent path.
    run_id = find_stale_checkrun(num, head_full, runner, out)
    if not run_id:
        print(f"  #{num}: no completed-but-unfinalized run at this head — ordinary CI_PENDING, retry next cycle", file=out)
        return "nothing-stale"

    attempts = _parse_int(rec.get("attempts"))
    if attempts >= STALE_CHECKRUN_MAX_ATTEMPTS:
        if not rec.get("exhausted_logged"):
            print(f"  #{num}: stale-checkrun attempts exhausted ({attempts}/{STALE_CHECKRUN_MAX_ATTEMPTS}) — escalating to a human", file=out)
            if post_change_log(
                f"attestation-janitor: PR #{num} stale-checkrun reruns exhausted",
                f"bin/attestation_janitor.py at {_now_iso()}: PR #{num} (head "
                f"{head_full[:12]}) kept refusing CI_PENDING after "
                f"{attempts} completed-run reruns (cooldown "
                f"{STALE_CHECKRUN_COOLDOWN_S // 60}m) — the check-run row is not "
                "finalizing even though the runs complete. Human attention requested.",
            ):
                rec["exhausted_logged"] = True
        return "capped"

    last = _parse_float(rec.get("last_attempt"))
    if last and (now_s - last) < STALE_CHECKRUN_COOLDOWN_S:
        wait = int(STALE_CHECKRUN_COOLDOWN_S - (now_s - last))
        print(f"  #{num}: stale-checkrun cooldown — next attempt eligible in ~{wait // 60}m", file=out)
        return "cooldown"

    if not apply:
        print(f"  #{num}: stale run {run_id} (completed, check-run unfinalized) — rerun would fire under --apply", file=out)
        return "readonly"

    r = runner(["gh", "run", "rerun", run_id], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        print(f"  #{num}: stale-checkrun rerun FAILED on run {run_id}: {r.stderr.strip()[:160]}", file=out)
        return "failed"

    rec["attempts"] = attempts + 1
    rec["last_attempt"] = now_s
    rec["last_attempt_iso"] = _now_iso()
    rec["last_head"] = head_full[:12]
    rec["last_run_id"] = run_id
    print(f"  #{num}: stale-checkrun repair fired — `gh run rerun {run_id}` (attempt {attempts + 1}/{STALE_CHECKRUN_MAX_ATTEMPTS}) — check-run re-finalizes as CI completes", file=out)
    if not post_change_log(
        f"attestation-janitor: CIR-5 stale-checkrun repair for PR #{num} (run rerun)",
        f"bin/attestation_janitor.py at {_now_iso()}: PR #{num} (head {head_full[:12]}) "
        f"refused CI_PENDING: a check sat IN_PROGRESS while its Actions run had already "
        f"completed at this exact head (CIR-5: unfinalized check-run row; manual "
        f"precedent `gh run rerun` on #673). Probe confirmed run {run_id} completed but "
        f"unfinalized; rerun fired (attempt {attempts + 1}/{STALE_CHECKRUN_MAX_ATTEMPTS}, "
        f"cooldown {STALE_CHECKRUN_COOLDOWN_S // 60}m). The gate re-runs on a later "
        "cycle; repair never merges.",
    ):
        print(f"  #{num}: WARNING — change-log post failed (repair itself succeeded)", file=out)
    return "done"


def load_state(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {"merged": {}, "runs": []}


def save_state(path: Path, state: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1) + "\n")


def post_change_log(title: str, body: str) -> bool:
    try:
        proc = subprocess.run(
            ["/usr/bin/env", "bash", str(POST_CHANGE_LOG), "--title", title, "--body", body],
            capture_output=True, text=True, timeout=60,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _dedup_key(kind: str, num: int, codes: List[str], head: str) -> str:
    """(kind, PR, code-set, head): a repeat of the same key is suppressed
    until the head or the failure codes change (spec 86017db0)."""
    return f"{kind}:{num}:{'+'.join(sorted(codes)) if codes else 'GENERIC'}:{head}"


def _server_defect_key(codes: List[str]) -> Optional[str]:
    """Cross-PR dedup key for server-defect code sets (None = not one).

    A refusal whose code set contains ATT_TIMESTAMP_MISSING is a record-
    endpoint serialization regression: one defect blocks MANY PRs at once
    and the responsible party is the operator, not any PR's tester. Keyed on
    the code set ONLY (no PR, no head) so the first affected PR posts the
    finding and every other PR/head during the same episode is folded into
    it — distinct from the re-attest-required staleness codes
    (ATT_STALE_HEAD / ATT_NO_CI_EVIDENCE), which stay per-(PR, codes, head)
    because each of those needs ITS PR's tester to act.
    """
    if gate_codes.ATT_TIMESTAMP_MISSING not in codes:
        return None
    return "SERVER-DEFECT:::" + "+".join(sorted(codes))


def _post_deduped(
    anomalies: Dict[str, Any], key: str, num: int, title: str, body: str,
    out: Any = sys.stdout,
) -> bool:
    """Change-log post with (kind, PR, codes, head) dedup. Returns False
    only when a post was attempted and failed (tool error); a suppressed
    repeat is success."""
    seen = anomalies.get(key)
    now_iso = _now_iso()
    if seen:
        prs = seen.setdefault("prs", [])
        cross_pr = num not in prs
        if cross_pr:
            prs.append(num)
        seen["count"] = _parse_int(seen.get("count"), 1) + 1
        seen["last"] = now_iso
        seen["last_s"] = time.time()
        if cross_pr:
            print(
                f"  #{num}: same refusal folded into the existing finding "
                f"first posted {seen.get('first')} (cross-PR dedup) — "
                "change-log post suppressed (dedup)",
                file=out,
            )
        else:
            print(
                f"  #{num}: same refusal as {seen.get('first')} "
                f"({seen['count']}x) — change-log post suppressed (dedup)",
                file=out,
            )
        return True
    if not post_change_log(title, body):
        return False
    anomalies[key] = {
        "first": now_iso, "last": now_iso,
        "last_s": time.time(), "count": 1, "title": title, "prs": [num],
    }
    return True


def _refusal_post_text(num: int, head: str, codes: List[str], fails: str):
    """Title + body for an attested-PR refusal, classified by code (spec
    86017db0 routing table). Unknown/absent codes keep the historical
    ANOMALY wording."""
    code_str = "+".join(codes) if codes else "GENERIC"
    if gate_codes.ATT_TIMESTAMP_MISSING in codes:
        title = (f"attestation-janitor: SERVER DEFECT — PR #{num} refused "
                 f"({code_str})")
        lead = ("The attestation row carries no usable createdAt — a record-endpoint "
                "serialization regression on the SERVER side (the epoch-0 family). "
                "This is operator action (DBA/endpoint fix), NOT a tester action and "
                "not head drift: re-attesting will not clear it. The gate retries "
                "every cycle; the finding is deduplicated ACROSS PRs so one defect "
                "episode posts once, not once per blocked PR.")
    elif gate_codes.PR_NO_CHANGES in codes:
        title = (f"attestation-janitor: BLOCKED (not an anomaly) — PR #{num} adds "
                 f"nothing ({gate_codes.PR_NO_CHANGES})")
        lead = ("The gate refused at 'head adds changes': every commit on the head is "
                "already in the base (same patch, another SHA), so a merge would "
                "carry nothing. Author action: open the PR from a branch that has "
                "new commits, and close this one — re-attesting cannot help.")
    elif codes == [gate_codes.MERGE_CONFLICT]:
        title = (f"attestation-janitor: BLOCKED (not an anomaly) — PR #{num} has a "
                 f"merge conflict ({gate_codes.MERGE_CONFLICT})")
        lead = ("The gate refused at 'pr open & ready' because the branch is CONFLICTING — "
                "this is author/branch action (rebase or update), not an anomaly.")
    elif codes == [gate_codes.ATT_STALE_HEAD]:
        title = f"attestation-janitor: RE-ATTESTATION REQUESTED — PR #{num} (ATT_STALE_HEAD)"
        lead = ("The newest attestation predates the head commit (a push after attestation "
                "invalidated it) — a fresh tester attestation against the current head "
                "unblocks the gate (or carry-forward, per the f7a09d5a ruling once it lands).")
    elif gate_codes.ATT_VERDICT_REJECTED in codes:
        # The gate now reads the verdict (record ebb0a911), so a refused PR
        # can land here WITH a fully cited CI run. Author action, not a
        # tester nag: the same head cannot be re-attested into an approval.
        title = (f"attestation-janitor: TESTER REJECTED — PR #{num} refused "
                 f"({code_str})")
        lead = ("The newest attestation DECLARES a rejecting verdict, so the gate "
                "treats the PR as refused no matter how much CI that row cites. "
                "This is AUTHOR action: address what the tester rejected and push, "
                "then request a fresh test — re-attesting the same head cannot "
                "clear a rejection.")
    elif gate_codes.ATT_VERDICT_MISSING in codes:
        # Policy v2: the row declares the v2 contract but never states a
        # verdict, so green CI + a fresh head were all it offered. Tester
        # action — the needed judgement simply has not happened yet — and
        # explicitly NOT a re-run: the head is fine, the verdict is absent.
        title = (f"attestation-janitor: VERDICT REQUIRED — PR #{num} refused "
                 f"({code_str})")
        lead = ("The attestation declares policy attestation/v2 but states no verdict. "
                "Under v2 the verdict is required: CI success and a fresh head prove "
                "the checks passed at this head, not that a tester judged the work. "
                "TESTER action: re-attest at the same head with an explicit "
                "'verdict: approved' (or rejected / hold) line.")
    elif gate_codes.ATT_VERDICT_INVALID in codes:
        title = (f"attestation-janitor: ADJUDICATION REQUESTED — PR #{num} refused "
                 f"({code_str})")
        lead = ("A verdict WAS declared under policy attestation/v2, but it is not in "
                "the readable vocabulary (approved / rejected / hold / approved_by_rule). "
                "The tester acted, so this is adjudication (did they mean a refusal, or "
                "a new state the vocabulary should learn?), not a request to re-attest.")
    elif gate_codes.ATT_VERDICT_HOLD in codes:
        title = (f"attestation-janitor: TESTER HELD — PR #{num} refused ({code_str})")
        lead = ("The tester's verdict is 'hold': judgement happened and approval was "
                "withheld, without a specific defect asserted. AUTHOR action — ask what "
                "blocks, or wait for the tester's re-verdict; do not merge and do not "
                "read the hold as a rejection with a fix list.")
    elif gate_codes.ATT_VENDOR_RULE_UNVERIFIED in codes:
        title = (f"attestation-janitor: RULE APPROVAL UNPROVEN — PR #{num} refused "
                 f"({code_str})")
        lead = ("An attestation claims 'approved by rule', but the vendor rule's own "
                "conditions do not hold at this head (tag, dependency-bot author, "
                "manifest/lockfile-only diff, no semver-major, recorded rule id). Vendor "
                "automation is a different authority from a tester's judgement; OPERATOR/"
                "AUTHOR action — a mislabelled or out-of-scope bump needs a real tester "
                "attestation.")
    elif gate_codes.ATT_POLICY_UNSUPPORTED in codes:
        title = (f"attestation-janitor: UNSUPPORTED CONTRACT — PR #{num} refused "
                 f"({code_str})")
        lead = ("The attestation declares a policy version this gate does not implement. "
                "OPERATOR action: upgrade the gate. Do NOT ask the tester to re-attest "
                "under an older contract — that would rewrite the evidence's meaning.")
    elif gate_codes.ATT_CI_COVERAGE in codes:
        # The row declares v2 but its CI citation does not cover the head it
        # claims to have read. Tester action like ATT_NO_CI_EVIDENCE, and
        # deliberately not the generic ANOMALY wording: nothing drifted and
        # nothing is broken — the row simply cites less head than it claims.
        title = (f"attestation-janitor: ROLLUP COVERAGE — PR #{num} refused "
                 f"({code_str})")
        lead = ("The attestation declares policy attestation/v2 but states no rollup "
                "count, or states one that does not match the head's check count. The "
                "CI-run rule proves the runs a row CITES passed; it cannot show that "
                "the row read the whole head, and one green run at a 76-check head is "
                "precisely the approval this code refuses. TESTER action: re-attest at "
                "the same head stating the rollup it inspected ('Rollup at <head>: "
                "N checks, all success').")
    elif gate_codes.ATT_CI_WRONG_ID in codes:
        # The evidence is real but of the wrong kind: the row cites a workflow
        # JOB id from a /job/<id> URL. The runs API 404s on it, which is why
        # this used to read as "no evidence". Tester action, like
        # ATT_NO_CI_EVIDENCE - re-attest citing the run the job belongs to.
        title = (f"attestation-janitor: WRONG ID KIND — PR #{num} refused "
                 f"({code_str})")
        lead = ("The attestation cites a workflow JOB id (the number in a /job/<id> "
                "URL) where the gate needs a workflow RUN id; the runs API 404s on "
                "a job id. TESTER action: re-attest at the same head citing run ids "
                "from `gh run list --commit <head>`, each proved with "
                "`gh api .../actions/runs/<id>`.")
    elif gate_codes.ATT_NO_CI_EVIDENCE in codes:
        # Routing-table alignment (gate_codes spec d7989f31 family): this code
        # is documented as queue-a-re-attestation but previously fell through
        # to the generic ANOMALY wording. Distinct from ATT_TIMESTAMP_MISSING:
        # here a fresh tester attestation DOES fix it.
        title = f"attestation-janitor: RE-ATTESTATION REQUESTED — PR #{num} (ATT_NO_CI_EVIDENCE)"
        lead = ("The attestation carries no machine-verifiable CI run reference (or a cited "
                "run is genuinely absent) — the tester re-attests with real CI run IDs; the "
                "gate verifies each run's conclusion and head SHA against GitHub.")
    elif codes == [gate_codes.ATT_SHAPE_UNSEEN]:
        title = f"attestation-janitor: ADJUDICATION REQUESTED — PR #{num} (ATT_SHAPE_UNSEEN)"
        lead = ("Tester records mentioning this PR exist but none matches the recognized "
                "attestation shape — this may be a valid attestation the gate cannot see "
                "(spec 86017db0); tester/analyst adjudication requested, not a silent miss.")
    elif codes == [gate_codes.CI_FAIL]:
        title = f"attestation-janitor: CI FAILURE — attested PR #{num} refused (CI_FAIL)"
        lead = ("Completed CI checks failed — never repaired automatically; human attention "
                "requested.")
    else:
        title = f"attestation-janitor: ANOMALY — attested PR #{num} refused by gate"
        lead = ("Human attention requested — possible head drift (attestation predates "
                "current head), CI regression, or stale row.")
    body = (
        f"bin/attestation_janitor.py at {_now_iso()}: PR #{num} (head {head}) has an "
        f"attestation row but the merge gate refused [{code_str}]: {fails[:400]}. {lead} "
        "Repeat refusals with the same (codes, head) are suppressed (dedup per spec "
        "86017db0); a new post appears when the head or the failure codes change."
    )
    return title, body


def run_cycle(
    *,
    apply: bool,
    cap: int,
    author: str,
    base_url: str,
    state_path: Path,
    only_pr: Optional[int] = None,
    extra_authors: Sequence[str] = (),
    runner: Optional[Callable] = None,
    out: Any = sys.stdout,
    close_requests: bool = True,
    close_out_get: Optional[Callable[[str], Any]] = None,
    close_out_patch: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
) -> int:
    """One janitor cycle. Returns process exit code (0 = no tool errors)."""
    runner = runner or subprocess.run
    state = load_state(state_path)
    merged_book = state.setdefault("merged", {})
    repairs = state.setdefault("repairs", {})
    stale_checkrun_repairs = state.setdefault("stale_checkrun_repairs", {})
    anomalies = state.setdefault("anomaly_dedup", {})
    now_s = time.time()
    # Dedup memory ages out at LOAD: a key unseen for 14 days may re-alert.
    # (Pruning at load, not at save, so a stale key is gone before the
    # post/suppress decision — a seen key refreshes its own window.)
    for k in [k for k, v in anomalies.items()
              if _parse_float(v.get("last_s")) < now_s - 14 * 86400]:
        del anomalies[k]
    merged_count = 0
    held: List[int] = []
    tool_error = False

    authors = [author, *extra_authors]
    try:
        prs = discover_open_prs(authors, runner)
    except RuntimeError as exc:
        print(f"janitor: discovery failed: {exc}", file=out)
        return 1
    if only_pr is not None:
        prs = [p for p in prs if p["number"] == only_pr]
    print(
        f"janitor: {len(prs)} open PR(s) authored by {', '.join(authors)} "
        f"(apply={apply}, cap={cap})",
        file=out,
    )

    for pr in prs:
        num = pr["number"]
        head = pr.get("headRefOid", "")[:12]
        if str(num) in merged_book:
            print(f"  #<>{num}: already merged by a previous cycle (state) — skip", file=out)
            continue
        pre = attestation_prefilter(num, base_url)
        if pre is False:
            print(
                f"  #{num}: no attestation rows and no tester mentions "
                "(indexed lookup, definitive) — skip",
                file=out,
            )
            continue
        if pre is None:
            print(
                f"  #{num}: attestation unknown (endpoint down, or tester "
                "records exist that the index cannot see) — evaluating via "
                "gate (fail-safe)",
                file=out,
            )

        proc = run_gate(num, runner)
        if gate_failed_only_on_draft(proc, pr.get("isDraft", False)):
            if apply:
                print(f"  #{num}: all substantive gates pass; promoting draft via gh pr ready", file=out)
                r = runner(["gh", "pr", "ready", str(num)], capture_output=True, text=True, timeout=60)
                if r.returncode != 0:
                    print(f"  #{num}: gh pr ready FAILED: {r.stderr.strip()[:160]} — held", file=out)
                    tool_error = True
                    held.append(num)
                    continue
                if not post_change_log(
                    f"attestation-janitor: promoted draft PR #{num} to ready",
                    f"Auto-promotion by bin/attestation_janitor.py at {_now_iso()}. PR #{num} "
                    f"(head {head}) is attested with CI green; the only failing gate was "
                    "draft state. Raised via `gh pr ready` and immediately re-gated before "
                    "any merge decision.",
                ):
                    print(f"  #{num}: WARNING — change-log post failed (promotion itself succeeded)", file=out)
                    tool_error = True
            else:
                print(f"  #{num}: substantive gates pass; draft would be promoted under --apply (no action taken)", file=out)
            proc = run_gate(num, runner)

        if proc.returncode != 0:
            fails = "; ".join(ln.strip() for ln in proc.stdout.splitlines() if "[FAIL]" in ln) or f"exit={proc.returncode}"
            print(f"  #{num}: gate refuses — {fails[:220]}", file=out)
            if pre is True and _sole_fail_is_empty_ci(proc) and _attestation_gate_passes(proc):
                # Known-repairable anomaly: attested PR, CI rollup EMPTY (no
                # pull_request run ever fired against the current base).
                # Nothing is rerunnable — close/reopen re-fires the event at
                # the unchanged head (Structure-stack recovery). The gate
                # decides again on the next cycle; repair never merges.
                outcome = repair_empty_rollup(
                    num, pr.get("headRefOid", ""),
                    repairs.setdefault(str(num), {"attempts": 0}),
                    now_s, apply, runner, out,
                )
                if outcome in ("head-moved", "failed"):
                    # note: the dispatch fallback's 'failed' lands here too
                    # (it is a tool error), while 'waited'/'dispatched'/
                    # 'readonly' are expected outcomes.
                    tool_error = True
                held.append(num)
                continue
            if pre is True and _sole_fail_is_pending_ci(proc) and _attestation_gate_passes(proc):
                # CIR-5 repairable anomaly: attested PR, sole failing gate is
                # CI_PENDING — the rollup may be lying (check stuck
                # IN_PROGRESS while the run already completed). The repair
                # probe decides: a stale run gets rerun under the usual
                # rails; nothing stale stays an ordinary silent transient.
                outcome = repair_stale_checkrun(
                    num, pr.get("headRefOid", ""),
                    stale_checkrun_repairs.setdefault(f"{num}:{head}", {"attempts": 0}),
                    now_s, apply, runner, out,
                )
                if outcome in ("head-moved", "failed"):
                    tool_error = True
                held.append(num)
                continue
            if pre is True:
                # Attested yet refused: classify by structured gate-failure
                # codes and surface ONCE per (kind, PR, codes, head) instead
                # of once per 15-minute cycle (spec 86017db0).
                codes = [c for c in _refusal_codes(proc)
                         if c not in gate_codes.SILENT_CODES]
                if codes and all(c in gate_codes.TRANSIENT_CODES for c in codes):
                    print(f"  #{num}: transient refusal ({','.join(codes)}) — retry next cycle, no post", file=out)
                else:
                    # SERVER DEFECT (ATT_TIMESTAMP_MISSING) folds across PRs
                    # and heads: one record-endpoint regression blocks many
                    # PRs at once, so the episode is keyed on the code set
                    # alone. Everything else dedups per (REFUSAL, PR, codes,
                    # head) — each of those needs ITS PR's tester to act.
                    skey = _server_defect_key(codes)
                    title, body = _refusal_post_text(num, head, codes, fails)
                    key = skey if skey is not None else _dedup_key("REFUSAL", num, codes, head)
                    if not _post_deduped(anomalies, key, num, title, body, out):
                        tool_error = True
            held.append(num)
            continue
        if "BYPASS" in proc.stdout:
            print(f"  #{num}: gate report contains BYPASS — refusing to merge (bypasses are human decisions)", file=out)
            codes = [c for c in _refusal_codes(proc) if c == gate_codes.ATT_BYPASSED]
            if not _post_deduped(
                anomalies, _dedup_key("BYPASS", num, codes, head), num,
                f"attestation-janitor: BYPASS in gate report for PR #{num} — merge refused",
                f"bin/attestation_janitor.py at {_now_iso()}: PR #{num} (head {head}) passed "
                "the gates only via a BYPASS marker; the janitor never merges bypassed "
                "gates. Human decision required. Repeat BYPASS refusals at the same "
                "(codes, head) are suppressed (dedup per spec 86017db0).",
                out,
            ):
                tool_error = True
            held.append(num)
            continue

        # Gates pass: the ask these request rows carry is answered. Closing
        # them here (rather than leaving the queue to a human sweep) is the
        # mechanical form of the 2026-11-22 close-out convention.
        if close_requests:
            close_out = close_serviced_requests(
                num, base_url, apply,
                http_get=close_out_get, http_patch=close_out_patch,
                runner=runner, out=out,
                head=pr.get("headRefOid", ""),
            )
            if any(o.get("outcome") == "failed" for o in close_out):
                tool_error = True

        if not apply:
            print(f"  #{num}: ALL GATES PASS — check-only, no action (use --apply to merge)", file=out)
            continue
        if merged_count >= cap:
            print(f"  #{num}: attested+gated, but per-cycle cap {cap} reached — held for next cycle", file=out)
            if not post_change_log(
                f"attestation-janitor: PR #{num} held by per-cycle cap ({cap})",
                f"bin/attestation_janitor.py at {_now_iso()}: PR #{num} (head {head}) is "
                "attested and passes every gate but the per-cycle merge cap was already "
                "reached this cycle; it merges on the next tick.",
            ):
                tool_error = True
            held.append(num)
            continue

        print(f"  #{num}: ALL GATES PASS — merging via gate (--merge)", file=out)
        merge = runner(
            [sys.executable, str(MERGE_PR), str(num), "--merge"],
            capture_output=True, text=True, timeout=180,
        )
        if merge.returncode != 0:
            print(f"  #{num}: gated merge FAILED: {(merge.stdout + merge.stderr).strip()[:220]}", file=out)
            tool_error = True
            held.append(num)
            continue
        merged_count += 1
        merged_book[str(num)] = {"head": head, "merged_at": _now_iso()}
        print(f"  #{num}: squash-merge issued at head {head}", file=out)
        ok = post_change_log(
            f"attestation-janitor: merged PR #{num} through the merge gate",
            f"Auto-merge by bin/attestation_janitor.py at {_now_iso()}. "
            f"PR #{num} at head {head} passed all three gates of bin/merge_pr.py "
            "(open+ready, CI green, tester attestation postdating head) and was "
            "squash-merged via the gate itself. Action: merged.",
        )
        if not ok:
            print(f"  #{num}: WARNING — change-log post failed (merge itself succeeded)", file=out)
            tool_error = True

    state.setdefault("runs", []).append({
        "at": _now_iso(), "apply": apply, "open": len(prs),
        "merged": merged_count, "held": held,
    })
    # Keep the state file meaningful: entries exist only once something
    # happened (a fired attempt, an exhaustion alert, or a head-drift alert).
    for k in [k for k, r in repairs.items()
              if not r.get("attempts") and not r.get("exhausted_logged") and not r.get("head_moved_at")]:
        del repairs[k]
    if not repairs:
        state.pop("repairs", None)  # keep the state file free of empty ledgers
    for k in [k for k, r in stale_checkrun_repairs.items()
              if not r.get("attempts") and not r.get("exhausted_logged") and not r.get("head_moved_at")]:
        del stale_checkrun_repairs[k]
    if not stale_checkrun_repairs:
        state.pop("stale_checkrun_repairs", None)  # keep the state file free of empty ledgers
    if not anomalies:
        state.pop("anomaly_dedup", None)  # keep the state file free of empty ledgers
    state["runs"] = state["runs"][-50:]
    save_state(state_path, state)
    print(f"janitor: cycle complete — merged {merged_count}, held {len(held)}", file=out)
    return 1 if tool_error else 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Attestation auto-merge janitor (see module docstring).")
    ap.add_argument("--apply", action="store_true", help="perform gated merges (default: check-only)")
    ap.add_argument("--pr", type=int, default=None, help="restrict the cycle to one PR number")
    ap.add_argument("--cap", type=int, default=3, help="max merges per cycle (default 3)")
    ap.add_argument("--base-url", default=DEFAULT_NEBULA_BASE, help="nebula-srv base URL for attestation prefilter")
    ap.add_argument("--state", default=DEFAULT_STATE, help="state file path")
    ap.add_argument(
        "--no-request-close", action="store_true",
        help="do not supersede serviced to:tester request rows when a gate passes",
    )
    ap.add_argument("--author", default=os.environ.get("JANITOR_AUTHOR"), help="PR author filter (default: gh api user)")
    ap.add_argument(
        "--extra-author", action="append", default=None,
        help="additional PR author to include, repeatable (e.g. app/dependabot "
             "for vendor bumps attested by bin/vendor_attest.py)",
    )
    args = ap.parse_args(argv)

    author = args.author
    if not author:
        try:
            author = gh_json("api", "user").get("login")
        except (RuntimeError, ValueError, AttributeError):
            print("janitor: cannot resolve author (gh api user failed); set --author or JANITOR_AUTHOR", file=sys.stderr)
            return 1

    return run_cycle(
        apply=args.apply, cap=max(1, args.cap), author=author,
        base_url=args.base_url, state_path=Path(args.state), only_pr=args.pr,
        extra_authors=tuple(args.extra_author or ()),
        close_requests=not args.no_request_close,
    )


if __name__ == "__main__":
    sys.exit(main())
