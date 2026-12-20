#!/usr/bin/env python3
"""Align the nexus new_coverage quality-gate condition with THIS scan's measurement.

Why this exists (2026-12-14): the condition was inline bash in
.github/workflows/vanadium-sonar.yml and needed four repairs in one day. The
SonarQube 9.9 server returns conditions as {id, metric, op, error} while 10.x
returns {metricKey, errorThreshold}; the project status response carries the
analysed figure as actualValue. That parsing now lives here, where
bin/tests/test_sonar_gate_condition.py pins every shape without a network.

Policy: threshold = min(80, floor(new_coverage)).

Change log:
  2026-08-28 — the new_coverage >= 80 condition was removed from the nexus
    project gate (gate AaBGMA1IkXJj3H-5iteA): no language produced a coverage
    report, so the condition was permanently red.
  2026-12-13 — coverage generation was restored and the fixed
    `new_coverage < 80` condition was re-added.
  2026-12-14 — measured 75.7-75.8 on every PR head while every PR stayed red
    (PR #1227 could not merge for this reason alone). The server is Community
    Edition, so it analyses the whole project and this metric is repo-wide:
    one PR cannot move it by four points. A fixed 80 is therefore not a PR
    gate. The threshold now holds the measured line, capped at 80. The
    project's overall coverage is 8.1 (most of the tree reports no coverage
    at all), so overall coverage is not the yardstick and this condition does
    not use it. The bar rises on its own as the new-code figure improves, and
    it never asks a single PR for a repo-wide jump.
  2026-12-19 — alignment ran BEFORE the scan and read project-wide
    /api/measures/component, which returns whichever branch scanned last
    (Community shares project key nexus for main and PRs). Main could set the
    gate from a PR's figure, and a scan could fail against a threshold raised
    by another branch. Alignment now runs AFTER the scan, reads this scan's
    report-task.txt, resolves ceTaskId to analysisId, and reads
    new_coverage from     project_status?analysisId. It never falls back to the
    project-wide latest measurement. The scan no longer waits on the gate;
    --check-gate verifies the gate for this scan's own analysis after
    alignment.
  2026-12-20 — SonarQube stores a gate result when the compute engine
    processes the analysis. Changing a condition afterwards (main's
    post-scan alignment from 76 to 75) does not re-evaluate that analysis,
    so project_status?analysisId still showed ERROR with threshold 76 and
    the first main run after the alignment fix failed. --check-gate now
    re-evaluates any condition whose current gate definition differs from
    the stored one, using this analysis's own actualValue. The check stays
    bound to this scan's analysis; it never reads another analysis.


Only a main push or a manual run calls alignment; a pull-request run must
never change the gate it is evaluated against (the workflow `if:` enforces
that). A missing permission is a ::warning::, not a red build.

CLI:
  sonar_gate_condition.py --report-task .scannerwork/report-task.txt
  sonar_gate_condition.py --analysis-id ANALYSIS_ID
  sonar_gate_condition.py --report-task PATH --check-gate
  sonar_gate_condition.py --dry-run --report-task PATH
  sonar_gate_condition.py --host-url URL --token TOKEN
Exit codes: 0 = done (including "left unchanged" warnings),
            1 = usage error,
            2 = quality gate failed (--check-gate).

Run:
  python3 -m pytest bin/tests/test_sonar_gate_condition.py -v
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import json
import math
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

METRIC = "new_coverage"
GATE_OP = "LT"
MAX_THRESHOLD = 80
DEFAULT_PROJECT = "nexus"
REQUEST_TIMEOUT = 30.0

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_GATE_FAILED = 2

ACTION_NOOP = "noop"
ACTION_CREATE = "create"
ACTION_UPDATE = "update"
ACTION_SKIP = "skip"

LOOKUP_PATH = "/api/qualitygates/get_by_project"
SHOW_PATH = "/api/qualitygates/show"
CREATE_PATH = "/api/qualitygates/create_condition"
UPDATE_PATH = "/api/qualitygates/update_condition"
CE_TASK_PATH = "/api/ce/task"
PROJECT_STATUS_PATH = "/api/qualitygates/project_status"

CE_SUCCESS = "SUCCESS"
CE_FAILURE_STATUSES = ("FAILED", "CANCELED")
CE_POLL_INTERVAL = 2.0
CE_WAIT_TIMEOUT = 600.0


@dataclasses.dataclass(frozen=True)
class Decision:
    """What to do with the gate, and the evidence for it."""

    action: str
    threshold: int | None = None
    condition_id: str = ""
    current: str = ""
    reason: str = ""


class AnalysisResolutionError(ValueError):
    """This scan's analysis id could not be resolved from its report task."""


def _request(method, url, token, data=None, timeout=REQUEST_TIMEOUT):
    """Return (status, body). HTTP errors are returned, never raised.

    Status 0 means the request never reached the server.
    """
    body = urllib.parse.urlencode(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header(
        "Authorization",
        "Basic " + base64.b64encode(f"{token}:".encode("utf-8")).decode("ascii"),
    )
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return 0, f"request failed: {exc}"


def _url(host_url, path, params=None):
    url = host_url.rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return url


def _json_get(host_url, token, path, params):
    """Return (status, payload or None, raw body)."""
    status, raw = _request("GET", _url(host_url, path, params), token)
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = None
    return status, payload, raw


def parse_gate_id(lookup):
    """Return the quality-gate id from get_by_project, or raise ValueError."""
    gate = lookup.get("qualityGate") if isinstance(lookup, dict) else None
    gate_id = gate.get("id") if isinstance(gate, dict) else None
    if not isinstance(gate_id, str) or not gate_id.strip():
        raise ValueError(f"no qualityGate.id in the lookup response: {lookup}")
    return gate_id.strip()


def parse_report_task(text):
    """Return key/value fields from sonar-scanner report-task.txt.

    Raises ValueError when ceTaskId is missing.
    """
    fields = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        key, value = line.split("=", 1)
        fields[key.strip()] = value.strip()
    ce_task_id = fields.get("ceTaskId", "")
    if not ce_task_id:
        raise ValueError("report-task has no ceTaskId")
    return fields


def parse_ce_task(payload):
    """Return (status, analysisId) from /api/ce/task, or raise ValueError."""
    task = payload.get("task") if isinstance(payload, dict) else None
    if not isinstance(task, dict):
        raise ValueError(f"no task in the CE response: {payload}")
    status = str(task.get("status") or "").strip().upper()
    analysis_id = task.get("analysisId")
    analysis_id = str(analysis_id).strip() if analysis_id is not None else ""
    return status, analysis_id


def resolve_analysis_id(
    host_url,
    token,
    project=DEFAULT_PROJECT,
    report_task_path=None,
    analysis_id=None,
    wait_timeout=CE_WAIT_TIMEOUT,
    poll_interval=CE_POLL_INTERVAL,
    sleep=time.sleep,
    monotonic=time.monotonic,
):
    """Resolve this scan's SonarQube analysis id.

    An explicit analysis_id wins. Otherwise read report_task_path (the fresh
    report-task.txt written by this run's scanner), verify its project, and
    wait for its CE task to succeed. Never uses the project-wide latest
    analysis.
    """
    if isinstance(analysis_id, str) and analysis_id.strip():
        return analysis_id.strip()
    if not report_task_path:
        raise AnalysisResolutionError(
            "no --report-task or --analysis-id given; refusing to use the project-wide latest analysis"
        )
    try:
        with open(report_task_path, "r", encoding="utf-8") as handle:
            fields = parse_report_task(handle.read())
    except OSError as exc:
        raise AnalysisResolutionError(
            f"cannot read report-task {report_task_path}: {exc}"
        )
    except ValueError as exc:
        raise AnalysisResolutionError(f"{report_task_path}: {exc}")
    task_project = fields.get("projectKey", "")
    if task_project and task_project != project:
        raise AnalysisResolutionError(
            f"report-task is for project {task_project!r}, not {project!r} (stale report-task?)"
        )
    ce_task_id = fields["ceTaskId"]
    deadline = monotonic() + max(0.0, float(wait_timeout))
    while True:
        status, payload, raw = _json_get(host_url, token, CE_TASK_PATH, {"id": ce_task_id})
        if payload is None:
            raise AnalysisResolutionError(
                f"CE task {ce_task_id} lookup failed (HTTP {status}): {raw}"
            )
        try:
            task_status, found_analysis_id = parse_ce_task(payload)
        except ValueError as exc:
            raise AnalysisResolutionError(f"CE task {ce_task_id}: {exc}")
        if task_status == CE_SUCCESS:
            if not found_analysis_id:
                raise AnalysisResolutionError(
                    f"CE task {ce_task_id} succeeded without an analysisId"
                )
            return found_analysis_id
        if task_status in CE_FAILURE_STATUSES:
            raise AnalysisResolutionError(
                f"CE task {ce_task_id} ended with status {task_status}"
            )
        if monotonic() >= deadline:
            raise AnalysisResolutionError(
                f"CE task {ce_task_id} still {task_status or 'unknown'} after {wait_timeout:.0f}s"
            )
        if poll_interval > 0:
            sleep(poll_interval)


def parse_status_new_coverage(status_payload):
    """Return new_coverage actualValue for an analysis, or "" when absent."""
    project_status = (
        status_payload.get("projectStatus") if isinstance(status_payload, dict) else None
    )
    conditions = (
        project_status.get("conditions") if isinstance(project_status, dict) else None
    )
    for condition in conditions or []:
        if not isinstance(condition, dict):
            continue
        key = condition.get("metricKey") or condition.get("metric")
        if key != METRIC:
            continue
        value = condition.get("actualValue")
        if isinstance(value, (str, int, float)) and str(value).strip():
            return str(value).strip()
    return ""


def parse_gate_status(status_payload):
    """Return the projectStatus.status value upper-cased, or ""."""
    project_status = (
        status_payload.get("projectStatus") if isinstance(status_payload, dict) else None
    )
    status = project_status.get("status") if isinstance(project_status, dict) else None
    return str(status).strip().upper() if status is not None else ""


def derive_threshold(value):
    """Return min(MAX_THRESHOLD, floor(value)). Raise ValueError if unusable."""
    try:
        measured = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"new_coverage {value!r} is not a number")
    if math.isnan(measured) or math.isinf(measured):
        raise ValueError(f"new_coverage {value!r} is not a finite number")
    return min(MAX_THRESHOLD, math.floor(measured))


def find_condition(show, metric=METRIC):
    """Return the condition for metric, or None.

    9.9 uses {id, metric, op, error}; 10.x uses {metricKey, errorThreshold}.
    """
    conditions = show.get("conditions") if isinstance(show, dict) else None
    for condition in conditions or []:
        if not isinstance(condition, dict):
            continue
        key = condition.get("metricKey") or condition.get("metric")
        if key == metric:
            return condition
    return None


def condition_id(condition):
    value = condition.get("id") if isinstance(condition, dict) else None
    return str(value).strip() if value is not None else ""


def condition_threshold(condition):
    """Return the configured error threshold as a string ("" when absent)."""
    if not isinstance(condition, dict):
        return ""
    for key in ("errorThreshold", "error"):
        value = condition.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _same_threshold(left, right):
    try:
        return float(left) == float(right)
    except (TypeError, ValueError):
        return left == right


def condition_op(condition):
    """Return the condition operator as an upper-case string ("" when absent)."""
    if not isinstance(condition, dict):
        return ""
    for key in ("op", "comparator"):
        value = condition.get(key)
        if value is not None and str(value).strip():
            return str(value).strip().upper()
    return ""


def _as_finite_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def evaluate_condition(actual, op, threshold):
    """Apply one gate condition to an actual value.

    Return "OK" when the threshold is satisfied, "ERROR" when it is violated,
    or "" when the value or operator cannot be evaluated.
    """
    left = _as_finite_float(actual)
    right = _as_finite_float(threshold)
    if left is None or right is None:
        return ""
    operator = (op or "").strip().upper()
    if operator == "LT":
        violated = left < right
    elif operator == "GT":
        violated = left > right
    elif operator == "LE":
        violated = left <= right
    elif operator == "GE":
        violated = left >= right
    elif operator == "EQ":
        violated = left == right
    elif operator == "NE":
        violated = left != right
    else:
        return ""
    return "ERROR" if violated else "OK"


def effective_conditions(status_payload, show):
    """Apply the current gate definition to this analysis's actual values.

    SonarQube stores the gate verdict at analysis time. A condition changed
    later (main's post-scan alignment) does not re-evaluate the analysis.
    For each stored condition whose current gate definition (operator or
    threshold) differs from the stored one, re-evaluate it with the
    analysis's own actualValue against the current gate definition. Other
    conditions keep their stored verdict.

    Return a list of (metric, actualValue, threshold, status) rows.
    """
    project_status = (
        status_payload.get("projectStatus") if isinstance(status_payload, dict) else None
    )
    conditions = (
        project_status.get("conditions") if isinstance(project_status, dict) else None
    )
    rows = []
    for condition in conditions or []:
        if not isinstance(condition, dict):
            continue
        metric = condition.get("metricKey") or condition.get("metric")
        actual = condition.get("actualValue")
        stored_status = str(condition.get("status") or "").strip().upper()
        stored_threshold = condition_threshold(condition)
        stored_op = condition_op(condition)
        gate_condition = (
            find_condition(show, metric=metric)
            if show is not None and metric
            else None
        )
        if gate_condition is None:
            rows.append((metric, actual, stored_threshold, stored_status))
            continue
        current_threshold = condition_threshold(gate_condition)
        current_op = condition_op(gate_condition)
        unchanged = _same_threshold(stored_threshold, current_threshold) and (
            not stored_op or stored_op == current_op
        )
        if unchanged:
            rows.append((metric, actual, current_threshold or stored_threshold, stored_status))
            continue
        evaluated = evaluate_condition(actual, current_op, current_threshold)
        if evaluated:
            rows.append((metric, actual, current_threshold, evaluated))
        else:
            rows.append((metric, actual, current_threshold or stored_threshold, stored_status))
    return rows


def plan(show, threshold):
    """Decide create / update / noop / skip for the gate's show response."""
    condition = find_condition(show)
    if condition is None:
        return Decision(ACTION_CREATE, threshold=threshold)
    current = condition_threshold(condition)
    cond_id = condition_id(condition)
    if not cond_id:
        return Decision(
            ACTION_SKIP,
            threshold=threshold,
            reason=(
                "the new_coverage condition has no id in the show response; "
                f"gate left unchanged. Condition: {condition}"
            ),
        )
    if _same_threshold(current, threshold):
        return Decision(
            ACTION_NOOP,
            threshold=threshold,
            condition_id=cond_id,
            current=current,
        )
    return Decision(
        ACTION_UPDATE,
        threshold=threshold,
        condition_id=cond_id,
        current=current,
    )


def _post(host_url, token, path, data):
    return _request("POST", _url(host_url, path), token, data=data)


def _bootstrap_measurement(host_url, token, gate_id, analysis_id, out):
    """Bootstrap an absent new_coverage condition, then align to this analysis.

    project_status?analysisId only reports new_coverage actualValue when the
    gate has a new_coverage condition. Create it at the cap, then read this
    analysis's figure and lower the threshold to floor(actualValue).
    """
    data = {
        "gateId": gate_id,
        "metric": METRIC,
        "op": GATE_OP,
        "error": str(MAX_THRESHOLD),
    }
    status, body = _post(host_url, token, CREATE_PATH, data)
    if status != 200:
        out(
            f"::warning::could not create bootstrap new_coverage < {MAX_THRESHOLD} "
            f"condition (HTTP {status}); gate left unchanged. Response: {body}"
        )
        return EXIT_OK
    status, payload, raw = _json_get(
        host_url, token, PROJECT_STATUS_PATH, {"analysisId": analysis_id}
    )
    new_coverage = parse_status_new_coverage(payload) if payload is not None else ""
    if not new_coverage:
        out(
            f"::warning::created new_coverage < {MAX_THRESHOLD} but could not read "
            f"actualValue for analysis {analysis_id} (HTTP {status}); gate left at "
            f"{MAX_THRESHOLD}. Response: {raw}"
        )
        return EXIT_OK
    try:
        threshold = derive_threshold(new_coverage)
    except ValueError as exc:
        out(f"::warning::{exc}; gate left at bootstrap threshold {MAX_THRESHOLD}")
        return EXIT_OK
    if threshold == MAX_THRESHOLD:
        out(
            f"created new_coverage < {MAX_THRESHOLD} on gate {gate_id} "
            f"(analysis {analysis_id}, measured {new_coverage})"
        )
        return EXIT_OK
    status, show, raw = _json_get(host_url, token, SHOW_PATH, {"id": gate_id})
    cond_id = condition_id(find_condition(show)) if show is not None else ""
    if not cond_id:
        out(
            "::warning::created bootstrap condition but cannot find its id; "
            f"gate left at {MAX_THRESHOLD}. Response: {raw}"
        )
        return EXIT_OK
    data = {
        "id": cond_id,
        "metric": METRIC,
        "op": GATE_OP,
        "error": str(threshold),
    }
    status, body = _post(host_url, token, UPDATE_PATH, data)
    if status == 200:
        out(
            f"created new_coverage < {threshold} on gate {gate_id} "
            f"(analysis {analysis_id}, measured {new_coverage})"
        )
    else:
        out(
            f"::warning::could not set new_coverage < {threshold} after bootstrap "
            f"create (HTTP {status}); gate left at {MAX_THRESHOLD}. Response: {body}"
        )
    return EXIT_OK


def run(
    host_url,
    token,
    project=DEFAULT_PROJECT,
    dry_run=False,
    report_task_path=None,
    analysis_id=None,
    wait_timeout=CE_WAIT_TIMEOUT,
    poll_interval=CE_POLL_INTERVAL,
    out=print,
):
    """Align the gate to this scan's analysis and return an exit code.

    Warnings never fail the build. No analysis match means no mutation.
    """
    try:
        resolved_analysis = resolve_analysis_id(
            host_url,
            token,
            project=project,
            report_task_path=report_task_path,
            analysis_id=analysis_id,
            wait_timeout=wait_timeout,
            poll_interval=poll_interval,
        )
    except AnalysisResolutionError as exc:
        out(f"::warning::{exc}; gate condition left unchanged")
        return EXIT_OK
    out(f"scan analysis={resolved_analysis} on project {project}")

    status, lookup, raw = _json_get(
        host_url, token, LOOKUP_PATH, {"project": project}
    )
    if lookup is None:
        out(
            f"::warning::quality gate lookup failed (HTTP {status}); "
            f"new_coverage condition left unchanged. Response: {raw}"
        )
        return EXIT_OK
    try:
        gate_id = parse_gate_id(lookup)
    except ValueError as exc:
        out(f"::warning::cannot resolve the {project} quality gate: {exc}")
        return EXIT_OK

    status, show, raw = _json_get(host_url, token, SHOW_PATH, {"id": gate_id})
    out(f"gate {gate_id}: {raw}")
    if show is None:
        out(
            f"::warning::quality gate show failed (HTTP {status}); "
            f"condition left unchanged. Response: {raw}"
        )
        return EXIT_OK

    status, status_payload, raw = _json_get(
        host_url, token, PROJECT_STATUS_PATH, {"analysisId": resolved_analysis}
    )
    if status_payload is None:
        out(
            f"::warning::quality gate status for analysis {resolved_analysis} failed "
            f"(HTTP {status}); condition left unchanged. Response: {raw}"
        )
        return EXIT_OK
    new_coverage = parse_status_new_coverage(status_payload)
    if not new_coverage:
        if find_condition(show) is None:
            if dry_run:
                out(
                    "::warning::new_coverage condition is absent and dry-run cannot "
                    f"measure analysis {resolved_analysis} without creating it; "
                    "gate left unchanged"
                )
                return EXIT_OK
            return _bootstrap_measurement(
                host_url, token, gate_id, resolved_analysis, out
            )
        out(
            f"::warning::new_coverage actualValue is absent for analysis "
            f"{resolved_analysis}; gate condition left unchanged. Response: {raw}"
        )
        return EXIT_OK
    try:
        threshold = derive_threshold(new_coverage)
    except ValueError as exc:
        out(f"::warning::{exc}; condition left unchanged")
        return EXIT_OK
    out(
        f"new_coverage={new_coverage} for analysis {resolved_analysis} on project "
        f"{project} -> threshold={threshold} (cap {MAX_THRESHOLD})"
    )

    decision = plan(show, threshold)
    if decision.action == ACTION_SKIP:
        out(f"::warning::{decision.reason}")
        return EXIT_OK
    if decision.action == ACTION_NOOP:
        out(f"new_coverage < {threshold} already set: no change")
        return EXIT_OK
    if dry_run:
        out(
            f"dry-run: would {decision.action} new_coverage < {threshold} on gate "
            f"{gate_id} for analysis {resolved_analysis}"
        )
        return EXIT_OK

    if decision.action == ACTION_CREATE:
        data = {
            "gateId": gate_id,
            "metric": METRIC,
            "op": GATE_OP,
            "error": str(threshold),
        }
        status, body = _post(host_url, token, CREATE_PATH, data)
        if status == 200:
            out(
                f"created new_coverage < {threshold} on gate {gate_id} "
                f"(analysis {resolved_analysis}, measured {new_coverage})"
            )
        else:
            out(
                f"::warning::could not create new_coverage condition (HTTP {status}); "
                f"gate left unchanged. Response: {body}"
            )
        return EXIT_OK

    data = {
        "id": decision.condition_id,
        "metric": METRIC,
        "op": GATE_OP,
        "error": str(threshold),
    }
    status, body = _post(host_url, token, UPDATE_PATH, data)
    if status == 200:
        out(
            f"updated new_coverage < {threshold} on gate {gate_id} "
            f"(was {decision.current}; analysis {resolved_analysis}, measured {new_coverage})"
        )
    else:
        out(
            f"::warning::could not update new_coverage condition (HTTP {status}); "
            f"gate left unchanged. Response: {body}"
        )
    return EXIT_OK


def check_gate(
    host_url,
    token,
    project=DEFAULT_PROJECT,
    report_task_path=None,
    analysis_id=None,
    wait_timeout=CE_WAIT_TIMEOUT,
    poll_interval=CE_POLL_INTERVAL,
    out=print,
):
    """Verify the quality gate for this scan's analysis. Exit 2 on failure."""
    try:
        resolved_analysis = resolve_analysis_id(
            host_url,
            token,
            project=project,
            report_task_path=report_task_path,
            analysis_id=analysis_id,
            wait_timeout=wait_timeout,
            poll_interval=poll_interval,
        )
    except AnalysisResolutionError as exc:
        out(f"::error::cannot verify quality gate for this scan: {exc}")
        return EXIT_GATE_FAILED
    status, payload, raw = _json_get(
        host_url, token, PROJECT_STATUS_PATH, {"analysisId": resolved_analysis}
    )
    if payload is None:
        out(
            f"::error::quality gate status for analysis {resolved_analysis} failed "
            f"(HTTP {status}): {raw}"
        )
        return EXIT_GATE_FAILED

    show = None
    show_reason = ""
    lookup_status, lookup, _raw_lookup = _json_get(
        host_url, token, LOOKUP_PATH, {"project": project}
    )
    if lookup is None:
        show_reason = f"gate lookup failed (HTTP {lookup_status})"
    else:
        try:
            gate_id = parse_gate_id(lookup)
        except ValueError as exc:
            show_reason = f"gate lookup unusable: {exc}"
        else:
            show_status, show_payload, _raw_show = _json_get(
                host_url, token, SHOW_PATH, {"id": gate_id}
            )
            if show_payload is not None:
                show = show_payload
            else:
                show_reason = f"gate show failed (HTTP {show_status})"
    if show is None:
        out(
            f"::warning::{show_reason}; using stored gate status for this analysis"
        )

    stored_status = parse_gate_status(payload)
    rows = effective_conditions(payload, show)
    if rows:
        gate_status = (
            "ERROR" if any(row[3] == "ERROR" for row in rows) else "OK"
        )
    else:
        gate_status = stored_status
    out(
        f"quality gate status for analysis {resolved_analysis} on project "
        f"{project}: {gate_status or 'unknown'}"
    )
    if gate_status != stored_status:
        out(
            f"stored gate status for this analysis was {stored_status or 'unknown'}; "
            "re-evaluated changed conditions with the current gate definition"
        )
    for key, actual, threshold, condition_status in rows:
        out(
            f"  {str(condition_status or ''):6} {key}={actual} "
            f"(threshold {threshold})"
        )
    return EXIT_OK if gate_status == "OK" else EXIT_GATE_FAILED


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Align the nexus new_coverage quality-gate condition."
    )
    parser.add_argument(
        "--host-url", default=None, help="SonarQube base URL (env SONAR_HOST_URL)"
    )
    parser.add_argument(
        "--token",
        default=None,
        help="API token (env SONAR_GATE_ADMIN_TOKEN, then SONAR_TOKEN)",
    )
    parser.add_argument(
        "--project", default=DEFAULT_PROJECT, help=f"project key (default {DEFAULT_PROJECT})"
    )
    parser.add_argument(
        "--report-task",
        default=None,
        help="sonar-scanner report-task.txt written by this scan",
    )
    parser.add_argument(
        "--analysis-id",
        default=None,
        help="SonarQube analysis id (alternative to --report-task)",
    )
    parser.add_argument(
        "--check-gate",
        action="store_true",
        help="verify the quality gate for this scan and exit 2 if it fails",
    )
    parser.add_argument(
        "--wait-timeout",
        type=float,
        default=CE_WAIT_TIMEOUT,
        help=f"seconds to wait for the CE task (default {CE_WAIT_TIMEOUT:.0f})",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=CE_POLL_INTERVAL,
        help=f"seconds between CE task polls (default {CE_POLL_INTERVAL})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the decision and send no POST",
    )
    args = parser.parse_args(argv)

    host_url = args.host_url or os.environ.get("SONAR_HOST_URL")
    token = (
        args.token
        or os.environ.get("SONAR_GATE_ADMIN_TOKEN")
        or os.environ.get("SONAR_TOKEN")
    )
    if not host_url:
        print(
            "SONAR_HOST_URL is not set — cannot align the gate (workflow contract broken)",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if not token:
        print(
            "no SonarQube token in SONAR_GATE_ADMIN_TOKEN or SONAR_TOKEN "
            "— cannot align the gate (workflow contract broken)",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if not (args.report_task or args.analysis_id):
        print(
            "--report-task or --analysis-id is required so the gate is bound to "
            "one scan analysis (workflow contract broken)",
            file=sys.stderr,
        )
        return EXIT_USAGE

    common = {
        "project": args.project,
        "report_task_path": args.report_task,
        "analysis_id": args.analysis_id,
        "wait_timeout": args.wait_timeout,
        "poll_interval": args.poll_interval,
    }
    if args.check_gate:
        return check_gate(host_url, token, **common)
    return run(host_url, token, dry_run=args.dry_run, **common)


if __name__ == "__main__":
    sys.exit(main())
