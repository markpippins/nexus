#!/usr/bin/env python3
"""Pre-flight reachability gate for the vanadium-sonar workflow.

Why this exists (2026-09-15, DBA): the job runs on label [self-hosted, Linux]
since 2026-12-10 (it was [self-hosted, vanadium] before; pinning vanadium
left the required check queued with no runner whenever that box was down —
PR #1193). When the vanadium runner is offline (laptop away from the home
network), the titanium runner picks the job up, runs the coverage steps, and
then sonar-scanner would fail against the unreachable SonarQube server on
vanadium — a network condition masquerading as a code failure, red on every
PR and on main (observed on PRs #251/#252/#253/#254 and main's own push
runs).

Design decision (per DBA record f8b7f689): the workflow gains a pre-flight
first step. When the SonarQube server is unreachable, the step emits a
GitHub ::warning:: annotation, prints a one-line skip reason, and every
subsequent scan step is skipped via an `if:` on the captured output — the
job concludes green. When reachable, behavior is byte-identical to the
pre-preflight workflow: the scan runs and the quality gate still fails the
job for real code problems. Only server or network unreachability is
downgraded to green — never a red quality gate, never a missing or rejected
SONAR_TOKEN, and never another configuration failure.

Probe layers (all four must pass for "ready"):
  1. DNS:      socket.getaddrinfo on the host
  2. TCP:      connect to host:port with a short timeout
  3. HTTP:     GET {host_url}/api/system/status (SonarQube liveness and
               readiness endpoint; auth is not required for status). A 200
               is not enough: the body's "status" field must report UP. A
               200 that says STARTING (measured on vanadium at 12:24Z after
               a boot: {"version":"9.9.8.100196","status":"STARTING"}) is
               a server still coming up, which cannot accept a scan. A 200
               whose body is unreadable, not JSON, or has no "status" is
               also not-ready — the gate fails toward skipping.
  4. HTTP:     authenticated GET {host_url}/api/settings/values.protobuf
               using HTTP Basic auth with SONAR_TOKEN as username and an
               empty password. Require HTTP 200 and a non-empty body. This
               is the endpoint that returned HTTP 500 during the 2026-12-20
               SonarQube database outage while /api/system/status still said
               UP; probing it catches that server-side failure before the
               scan starts. A missing or blank token or 401/403 is a
               configuration/auth failure and fails the job; 5xx or network
               failures are server/network unreachability and may be skipped
               green.

Why readiness and not just reachability (2026-11-26): the actions runner is
started by systemd before SonarQube finishes booting, so after any reboot the
probe reaches a server that answers 200 but is still STARTING. Treating that
as ready hands the job a server that fails the scan — a boot race reported as
a code failure. Requiring UP makes the probe wait the boot out instead.

CLI:
  sonar_preflight.py               # reads SONAR_HOST_URL (required)
  sonar_preflight.py --host-url URL
Exit codes:
  0 = ready (run the scan)
  2 = server/network unreachable (skip green + warning)
  3 = configuration/auth failure or unexpected probe error (fail the job)
  1 = usage error / missing SONAR_HOST_URL (fail the job)
Only exit 2 allows the workflow to skip the scan and stay green. Missing or
rejected SONAR_TOKEN is a hard configuration/auth failure, never a green skip.

Run:
  python3 -m pytest bin/tests/test_sonar_preflight.py -v
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

#: TCP connect timeout (seconds). Tight by design: this probe runs on a
#: self-hosted box that is either on the lab LAN (sub-millisecond) or
#: nowhere near it (immediate refusal / fast timeout).
TCP_TIMEOUT = 3.0

#: HTTP status request timeout (seconds).
HTTP_TIMEOUT = 5.0

STATUS_PATH = "/api/system/status"
SETTINGS_PATH = "/api/settings/values.protobuf"

#: The only value of the status body's "status" field that means "ready to
#: scan". STARTING/DOWN/MAINTENANCE (and anything unrecognized) do not.
STATUS_UP = "UP"

EXIT_READY = 0
EXIT_USAGE = 1
EXIT_NOT_READY = 2
EXIT_CONFIG_ERROR = 3

#: Probe outcomes. OUTCOME_SKIP is the only non-ready outcome that the
#: workflow may turn into a green skip (server or network unreachability).
OUTCOME_READY = "ready"
OUTCOME_SKIP = "skip"
OUTCOME_FAIL = "fail"


class ProbeResult:
    """Result of a pre-flight probe.

    ``outcome`` distinguishes a green reachability skip from a hard
    configuration/auth failure. Iteration yields ``(ready, reason)`` for
    compatibility with callers that unpack the old two-item shape.
    """

    __slots__ = ("outcome", "reason")

    def __init__(self, outcome: str, reason: str):
        self.outcome = outcome
        self.reason = reason

    @property
    def ready(self) -> bool:
        return self.outcome == OUTCOME_READY

    def __iter__(self):
        yield self.ready
        yield self.reason


def _ready(reason: str) -> ProbeResult:
    return ProbeResult(OUTCOME_READY, reason)


def _skip(reason: str) -> ProbeResult:
    return ProbeResult(OUTCOME_SKIP, reason)


def _fail(reason: str) -> ProbeResult:
    return ProbeResult(OUTCOME_FAIL, reason)


def _split_host_port(host_url: str) -> tuple[str, int]:
    """Extract (host, port) from a SONAR_HOST_URL-style base URL.

    Raises ValueError on URLs without a scheme or host.
    """
    parts = urlsplit(host_url.strip())
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme in {host_url!r} (need http/https)")
    if not parts.hostname:
        raise ValueError(f"no hostname in {host_url!r}")
    port = parts.port
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.hostname, port


def _read_reported_status(resp) -> tuple[str | None, str]:
    """Return (reported status upper-cased, problem) from a 200 status body.

    The first element is None when the body carries no usable status, and
    ``problem`` then explains why for the reason line. Never raises: a body
    that cannot be read is a not-ready probe, not a crash.
    """
    try:
        raw = resp.read()
    except Exception as exc:  # noqa: BLE001 - probe must never crash the job
        return None, f"the status body could not be read: {exc!r}"
    if not raw:
        return None, "the status endpoint returned an empty body"
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        return None, f"the status body is not JSON: {exc}"
    if not isinstance(payload, dict):
        return None, "the status body is not a JSON object"
    status = payload.get("status")
    if not isinstance(status, str) or not status.strip():
        return None, "the status body has no 'status' field"
    return status.strip().upper(), ""


def _basic_auth_header(token: str) -> str:
    """Build the HTTP Basic header SonarQube accepts for a token.

    SonarQube treats the token as the username with an empty password.
    The caller must never log the returned header or the token.
    """
    return "Basic " + base64.b64encode(f"{token}:".encode("utf-8")).decode("ascii")


def _settings_url(host_url: str) -> str:
    return host_url.rstrip("/") + SETTINGS_PATH


def _missing_token_result(host_url: str) -> ProbeResult:
    settings_url = _settings_url(host_url)
    return _fail(
        f"SonarQube settings endpoint at {settings_url} cannot be authenticated: "
        "SONAR_TOKEN is not set (configuration/auth problem)"
    )


def probe_settings(host_url: str, token: str | None) -> ProbeResult:
    """Probe the authenticated settings endpoint used by a real scan.

    Returns a ProbeResult. Missing/rejected credentials are OUTCOME_FAIL
    (a hard configuration/auth failure). 5xx, network failures, empty or
    unreadable bodies are OUTCOME_SKIP (server/network unreachability).
    Never includes the token in the reason.
    """
    settings_url = _settings_url(host_url)
    if not token or not token.strip():
        return _missing_token_result(host_url)
    try:
        req = urllib.request.Request(
            settings_url,
            headers={"Authorization": _basic_auth_header(token)},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            if resp.status != 200:
                reason = (
                    f"SonarQube settings endpoint returned HTTP {resp.status} "
                    f"at {settings_url}"
                )
                if resp.status in (401, 403):
                    return _fail(
                        reason
                        + " — configuration/auth problem: verify SONAR_TOKEN"
                    )
                if 400 <= resp.status < 500:
                    return _fail(reason)
                return _skip(reason)
            try:
                body = resp.read()
            except Exception as exc:  # noqa: BLE001 - probe must never crash the job
                return _skip(
                    f"SonarQube settings endpoint body at {settings_url} "
                    f"could not be read: {exc!r}"
                )
            if not body:
                return _skip(
                    f"SonarQube settings endpoint returned an empty body at {settings_url}"
                )
            return _ready(f"settings endpoint OK at {settings_url}")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return _fail(
                f"SonarQube settings endpoint at {settings_url} rejected authentication "
                f"(HTTP {exc.code}) — configuration/auth problem: verify SONAR_TOKEN"
            )
        reason = (
            f"SonarQube settings endpoint answered HTTP {exc.code} at {settings_url}"
        )
        if 500 <= exc.code < 600:
            return _skip(reason)
        return _fail(reason)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return _skip(f"HTTP settings check failed for {settings_url}: {exc}")
    except Exception as exc:  # noqa: BLE001 - probe must never crash the job
        return _fail(f"unexpected pre-flight error checking {settings_url}: {exc!r}")


def probe_sonar(host_url: str, token: str | None = None) -> ProbeResult:
    """Return a ProbeResult for the SonarQube server at host_url.

    reason is always a human-readable one-liner suitable for the workflow
    annotation. Never raises: unexpected conditions are reported as
    OUTCOME_FAIL (not a green skip) with the exception text embedded.
    """
    try:
        host, port = _split_host_port(host_url)
    except (ValueError, AttributeError) as exc:
        return _fail(f"invalid SONAR_HOST_URL: {exc}")

    # A missing token is a configuration failure regardless of network state.
    # It must fail the job, never become a green unreachability skip.
    if not token or not token.strip():
        return _missing_token_result(host_url)

    # Layer 1: DNS
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        return _skip(f"DNS resolution failed for {host}: {exc}")
    except OSError as exc:
        return _skip(f"DNS lookup error for {host}: {exc}")

    # Layer 2: TCP
    try:
        with socket.create_connection((host, port), timeout=TCP_TIMEOUT):
            pass
    except OSError as exc:
        return _skip(f"TCP connect to {host}:{port} failed: {exc}")

    # Layer 3: HTTP readiness (SonarQube status endpoint; no auth needed)
    status_url = host_url.rstrip("/") + STATUS_PATH
    try:
        req = urllib.request.Request(status_url, method="GET")
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            if resp.status != 200:
                reason = (
                    f"SonarQube status endpoint returned HTTP {resp.status} "
                    f"at {status_url}"
                )
                if 500 <= resp.status < 600:
                    return _skip(reason)
                return _fail(reason)
            reported, problem = _read_reported_status(resp)
    except urllib.error.HTTPError as exc:
        # A 5xx means the server is answering but unavailable (server
        # unreachability -> green skip). Other status errors (e.g. a 404 from
        # a wrong SONAR_HOST_URL) are configuration/server-contract failures
        # and must not become a green skip.
        reason = f"SonarQube status endpoint answered HTTP {exc.code} at {status_url}"
        if 500 <= exc.code < 600:
            return _skip(reason)
        return _fail(reason)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return _skip(f"HTTP status check failed for {status_url}: {exc}")
    except Exception as exc:  # noqa: BLE001 - probe must never crash the job
        return _fail(f"unexpected pre-flight error: {exc!r}")

    if reported is None:
        return _skip(
            f"SonarQube answered at {status_url} but {problem} "
            f"— a 200 alone is not readiness"
        )
    if reported != STATUS_UP:
        return _skip(
            f"SonarQube at {host_url} reports status {reported}, not UP "
            f"(still starting, or not serving scans yet)"
        )

    # Layer 4: authenticated settings endpoint (catches DB/settings 500s and
    # bad credentials). Auth/config failures stay OUTCOME_FAIL; server/network
    # failures are OUTCOME_SKIP.
    settings_result = probe_settings(host_url, token)
    if not settings_result.ready:
        return settings_result
    return _ready(
        f"SonarQube reachable at {host_url} "
        f"(status UP; {settings_result.reason})"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pre-flight reachability probe for the vanadium-sonar workflow."
    )
    parser.add_argument(
        "--host-url",
        default=None,
        help="SonarQube base URL (falls back to SONAR_HOST_URL env)",
    )
    args = parser.parse_args(argv)

    host_url = args.host_url or os.environ.get("SONAR_HOST_URL")
    if not host_url:
        print(
            "SONAR_HOST_URL is not set — cannot probe (workflow contract broken)",
            file=sys.stderr,
        )
        return EXIT_USAGE

    token = os.environ.get("SONAR_TOKEN")
    result = probe_sonar(host_url, token)
    if isinstance(result, ProbeResult):
        outcome, reason = result.outcome, result.reason
    else:
        # Compatibility for callers/tests that still stub a bare (ready, reason)
        # tuple; a false result without classification is treated as a skip.
        ready, reason = result
        outcome = OUTCOME_READY if ready else OUTCOME_SKIP
    print(f"sonar-preflight: {reason}")
    if outcome == OUTCOME_READY:
        return EXIT_READY
    if outcome == OUTCOME_SKIP:
        # GitHub workflow-command warning annotation: shows on the PR, does
        # not fail the run. Only server/network unreachability gets here.
        print(f"::warning::sonar skipped — {reason}")
        return EXIT_NOT_READY
    # Configuration/auth failure or unexpected probe failure: red step. The
    # workflow must not convert this into ready=false / a green skip.
    print(f"::error::sonar pre-flight failed — {reason}")
    return EXIT_CONFIG_ERROR


if __name__ == "__main__":
    sys.exit(main())
