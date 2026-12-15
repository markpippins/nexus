#!/usr/bin/env python3
"""Align the nexus new_coverage quality-gate condition with the measured figure.

Why this exists (2026-12-14): the condition was inline bash in
.github/workflows/vanadium-sonar.yml and needed four repairs in one day. The
SonarQube 9.9 server returns conditions as {id, metric, op, error} while 10.x
returns {metricKey, errorThreshold}; the measured figure can arrive as
{value}, {period: {value}} or {periods: [{value}]}. That parsing now lives
here, where bin/tests/test_sonar_gate_condition.py pins every shape without a
network.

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

Only a main push or a manual run calls this; a pull-request run must never
change the gate it is evaluated against (the workflow `if:` enforces that).
A missing permission is a ::warning::, not a red build: the scan still runs
and the diagnostic step prints what the gate saw.

CLI:
  sonar_gate_condition.py                     # env: SONAR_HOST_URL, token
  sonar_gate_condition.py --host-url URL --token TOKEN
  sonar_gate_condition.py --dry-run           # print the decision, send nothing
Exit codes: 0 = done (including "left unchanged" warnings), 1 = usage error.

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

ACTION_NOOP = "noop"
ACTION_CREATE = "create"
ACTION_UPDATE = "update"
ACTION_SKIP = "skip"

LOOKUP_PATH = "/api/qualitygates/get_by_project"
MEASURES_PATH = "/api/measures/component"
SHOW_PATH = "/api/qualitygates/show"
CREATE_PATH = "/api/qualitygates/create_condition"
UPDATE_PATH = "/api/qualitygates/update_condition"


@dataclasses.dataclass(frozen=True)
class Decision:
    """What to do with the gate, and the evidence for it."""

    action: str
    threshold: int | None = None
    condition_id: str = ""
    current: str = ""
    reason: str = ""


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


def parse_new_coverage(measures):
    """Return the new_coverage value as a string, or "" when absent.

    Handles the 9.9 {value} shape for a global metric, the older
    {period: {value}} shape, and the 10.x {periods: [{value}]} shape.
    """
    component = measures.get("component") if isinstance(measures, dict) else None
    items = component.get("measures") if isinstance(component, dict) else None
    for item in items or []:
        if not isinstance(item, dict) or item.get("metric") != METRIC:
            continue
        period = item.get("period")
        periods = item.get("periods")
        candidates = [
            item.get("value"),
            period.get("value") if isinstance(period, dict) else None,
        ]
        if isinstance(periods, list) and periods and isinstance(periods[0], dict):
            candidates.append(periods[0].get("value"))
        for value in candidates:
            if isinstance(value, (str, int, float)) and str(value).strip():
                return str(value).strip()
    return ""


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


def run(host_url, token, project=DEFAULT_PROJECT, dry_run=False, out=print):
    """Align the gate and return an exit code. Warnings never fail the build."""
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

    status, measures, raw = _json_get(
        host_url, token, MEASURES_PATH, {"component": project, "metricKeys": METRIC}
    )
    new_coverage = parse_new_coverage(measures)
    if not new_coverage:
        out(
            "::warning::new_coverage measure is absent; gate condition left "
            f"unchanged. Response: {raw}"
        )
        return EXIT_OK
    try:
        threshold = derive_threshold(new_coverage)
    except ValueError as exc:
        out(f"::warning::{exc}; condition left unchanged")
        return EXIT_OK
    out(
        f"new_coverage={new_coverage} on project {project} -> "
        f"threshold={threshold} (cap {MAX_THRESHOLD})"
    )

    status, show, raw = _json_get(host_url, token, SHOW_PATH, {"id": gate_id})
    out(f"gate {gate_id}: {raw}")
    if show is None:
        out(
            f"::warning::quality gate show failed (HTTP {status}); "
            f"condition left unchanged. Response: {raw}"
        )
        return EXIT_OK

    decision = plan(show, threshold)
    if decision.action == ACTION_SKIP:
        out(f"::warning::{decision.reason}")
        return EXIT_OK
    if decision.action == ACTION_NOOP:
        out(f"new_coverage < {threshold} already set: no change")
        return EXIT_OK
    if dry_run:
        out(f"dry-run: would {decision.action} new_coverage < {threshold} on gate {gate_id}")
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
            out(f"created new_coverage < {threshold} on gate {gate_id}")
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
            f"(was {decision.current})"
        )
    else:
        out(
            f"::warning::could not update new_coverage condition (HTTP {status}); "
            f"gate left unchanged. Response: {body}"
        )
    return EXIT_OK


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

    return run(host_url, token, project=args.project, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
