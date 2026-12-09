#!/usr/bin/env python3
"""Concurrent same-name registration guard for the service registry.

Why this exists
---------------
`ExternalServiceRegistrationService.registerExternalService` reads a service by
name and inserts it when absent. Two *first* registrations of the same new name
both pass the read, both insert, and the slower one trips
`UNIQUE (services.name)` -> HTTP 500 / 400. PR #1172 fixed that with a
PostgreSQL transaction-scoped advisory lock on the name before the read.

JUnit cannot reproduce that interleaving: the module's unit tests run one
thread against mocked repositories. This script is the behavioural guard. It
starts nothing itself — it points at one or more *running* registry instances
and fires the same registration at the same fresh name from several threads at
once, split across the instances, so the race is real both across threads AND
across JVMs.

It fails when the lock stops serializing:

  * any register call answers non-200 (the loser got the unique violation), or
  * the callers disagree about `serviceId` (two rows were created), or
  * the optional `--psql-dsn` row count shows more than one row.

Usage
-----
    # two instances, one database (the cross-JVM case)
    bin/service-registry-registration-race-guard.py \\
        --url http://localhost:8185 --url http://localhost:8186 \\
        --clients 8 --rounds 3

    # optional row-count assertion (psql must be on PATH)
    bin/service-registry-registration-race-guard.py \\
        --url http://localhost:8185 --url http://localhost:8186 \\
        --psql-dsn "postgresql://user:pass@localhost:5432/registry_race_guard"

Exit codes: 0 all rounds passed, 1 a round failed or an instance never became
ready, 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_CLIENTS = 8
DEFAULT_ROUNDS = 3
DEFAULT_PREFIX = "registry-race-guard"
READY_TIMEOUT_S = 120.0
REQUEST_TIMEOUT_S = 30.0


def _http(method: str, url: str, payload: Optional[Dict[str, Any]] = None) -> Tuple[int, str]:
    """One HTTP call. Returns (status, body). Never raises for HTTP errors."""
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        return 0, f"connection error: {e.reason}"


def wait_ready(urls: List[str], timeout_s: float = READY_TIMEOUT_S) -> List[str]:
    """Block until every base URL answers /actuator/health 200. Returns failures."""
    pending = {u.rstrip("/") for u in urls}
    deadline = time.time() + timeout_s
    failures: List[str] = []
    while pending and time.time() < deadline:
        for base in list(pending):
            status, _ = _http("GET", f"{base}/actuator/health")
            if status == 200:
                print(f"ready: {base}")
                pending.discard(base)
        if pending:
            time.sleep(1.0)
    for base in sorted(pending):
        failures.append(f"{base} did not answer /actuator/health 200 within {timeout_s:.0f}s")
    return failures


def registration_payload(name: str) -> Dict[str, Any]:
    # `framework` is required: Service.framework is non-null, and a payload
    # without it answers 400 'not-null property references a null or transient
    # value' — a real 400, not the race this guard looks for. The name is the
    # seeded lookup row, so the concurrent writers never race on framework
    # creation (that would muddy the measurement).
    return {
        "serviceName": name,
        "version": "0.0.0-race-guard",
        "framework": "Spring Boot",
        "endpoint": "http://127.0.0.1:5999",
        "port": 5999,
        "operations": ["race-guard"],
        "metadata": {"startedBy": "service-registry-registration-race-guard"},
    }


def fire_round(urls: List[str], name: str, clients: int) -> List[Dict[str, Any]]:
    """Send `clients` registrations of `name` at the same instant, split across urls."""
    barrier = threading.Barrier(clients)
    results: List[Dict[str, Any]] = [{} for _ in range(clients)]
    lock = threading.Lock()

    def worker(index: int) -> None:
        base = urls[index % len(urls)].rstrip("/")
        payload = registration_payload(name)
        try:
            barrier.wait(timeout=30)
        except threading.BrokenBarrierError:
            with lock:
                results[index] = {"url": base, "status": 0, "body": "barrier broken"}
            return
        started = time.time()
        status, body = _http("POST", f"{base}/api/v1/registry/register", payload)
        with lock:
            results[index] = {
                "url": base,
                "status": status,
                "body": body,
                "ms": round((time.time() - started) * 1000, 1),
            }

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(clients)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=REQUEST_TIMEOUT_S + 15)
    return results


def parse_service_id(body: str) -> Optional[Any]:
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        return None
    if isinstance(parsed, dict):
        # The controller answers `serviceId`; tolerate the nested shape too.
        if "serviceId" in parsed:
            return parsed["serviceId"]
        for value in parsed.values():
            if isinstance(value, dict) and "serviceId" in value:
                return value["serviceId"]
    return None


def db_row_counts(dsn: str, name: str) -> Optional[Dict[str, int]]:
    """Inspect the rows for `name` via psql. Returns None when psql is unavailable.

    Two figures: how many `registry.services` rows carry the name (must be 1 —
    the unique constraint would otherwise have thrown), and how many config
    keys are duplicated. Duplication matters because `storeOperations` and
    `storeMetadata` are find-then-insert pairs keyed on
    (service_id, config_key): one row per key is correct, two rows for the same
    key means the concurrent callers wrote past each other.
    """
    quoted = name.replace("'", "''")
    sql = (
        "SELECT (SELECT count(*) FROM registry.services WHERE name = '{n}'),"
        " (SELECT count(*) FROM (SELECT c.config_key FROM registry.service_configs c"
        "  JOIN registry.services s ON s.id = c.service_id WHERE s.name = '{n}'"
        "  GROUP BY c.config_key HAVING count(*) > 1) dup)"
    ).format(n=quoted)
    try:
        out = subprocess.run(
            ["psql", dsn, "-tAc", sql],
            capture_output=True, text=True, timeout=30,
        )
    except (FileNotFoundError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        print(f"  note: psql row check skipped: {out.stderr.strip()[:200]}")
        return None
    parts = out.stdout.strip().split("|")
    if len(parts) != 2:
        return None
    try:
        return {"services": int(parts[0]), "duplicate_config_keys": int(parts[1])}
    except ValueError:
        return None


def check_round(urls: List[str], name: str, clients: int,
                psql_dsn: Optional[str]) -> List[str]:
    """Run one round. Returns a list of failure strings (empty = pass)."""
    problems: List[str] = []
    results = fire_round(urls, name, clients)

    bad = [r for r in results if r.get("status") != 200]
    if bad:
        problems.append(
            f"{len(bad)}/{clients} registrations did not return 200: "
            + ", ".join(f"{r['url']} -> {r['status']}" for r in bad)
        )
        for r in bad[:3]:
            problems.append(f"    body: {str(r.get('body'))[:300]}")

    ids = {parse_service_id(r.get("body", "")) for r in results if r.get("status") == 200}
    ids.discard(None)
    if len(ids) != 1:
        problems.append(
            f"callers did not agree on one serviceId: {sorted(str(i) for i in ids)}"
            if ids else "no caller returned a serviceId"
        )
    service_id = next(iter(ids)) if len(ids) == 1 else None

    # Cross-instance read: every instance must see the same status record.
    seen: Dict[str, str] = {}
    for base in urls:
        status, body = _http("GET", f"{base.rstrip('/')}/api/v1/status/{name}")
        if status != 200:
            problems.append(f"status read on {base} answered {status}, expected 200")
            continue
        try:
            seen[base] = str(json.loads(body).get("healthState", "?"))
        except (TypeError, ValueError):
            problems.append(f"status read on {base} returned non-JSON: {body[:120]}")
    if len(set(seen.values())) > 1:
        problems.append(f"instances disagree on state for {name}: {seen}")

    if psql_dsn:
        counts = db_row_counts(psql_dsn, name)
        if counts is not None:
            if counts["services"] != 1:
                problems.append(
                    f"database has {counts['services']} rows for {name}, expected 1")
            if counts["duplicate_config_keys"]:
                problems.append(
                    f"database has {counts['duplicate_config_keys']} config key(s) written "
                    f"twice for {name}")

    if not problems:
        states = ",".join(sorted(set(seen.values()))) or "n/a"
        print(
            f"  PASS {name}: {clients} simultaneous registrations across {len(urls)} "
            f"instance(s) -> all 200, serviceId={service_id}, state={states}"
        )
    return problems


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail if same-name registrations stop serializing across registry instances.")
    parser.add_argument("--url", action="append", default=[],
                        help="registry base URL; repeat for a second instance")
    parser.add_argument("--clients", type=int, default=DEFAULT_CLIENTS,
                        help=f"simultaneous registrations per round (default {DEFAULT_CLIENTS})")
    parser.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS,
                        help=f"rounds to run (default {DEFAULT_ROUNDS})")
    parser.add_argument("--prefix", default=DEFAULT_PREFIX,
                        help=f"service-name prefix (default {DEFAULT_PREFIX})")
    parser.add_argument("--psql-dsn", default=None,
                        help="optional libpq DSN; enables the DB row-count assertion")
    parser.add_argument("--ready-timeout", type=float, default=READY_TIMEOUT_S,
                        help=f"seconds to wait for each instance (default {READY_TIMEOUT_S:.0f})")
    args = parser.parse_args(argv)

    urls = [u.strip() for u in args.url if u.strip()]
    if not urls:
        parser.error("at least one --url is required")
    if args.clients < 2:
        parser.error("--clients must be >= 2, otherwise there is no race")
    if args.rounds < 1:
        parser.error("--rounds must be >= 1")

    print(f"race guard: {len(urls)} instance(s), {args.clients} clients, {args.rounds} round(s)")
    failures = wait_ready(urls, args.ready_timeout)
    if failures:
        for f in failures:
            print(f"  FAIL {f}")
        return 1

    stamp = time.strftime("%Y%m%d%H%M%S")
    problems: List[str] = []
    for round_index in range(args.rounds):
        name = f"{args.prefix}-{stamp}-{round_index}-{random.randrange(1000, 9999)}"
        round_problems = check_round(urls, name, args.clients, args.psql_dsn)
        if round_problems:
            for p in round_problems:
                print(f"  FAIL {p}")
            problems.extend(round_problems)
        if round_index < args.rounds - 1:
            time.sleep(0.5)

    if problems:
        print(f"race guard FAILED with {len(problems)} problem(s)")
        return 1
    print("race guard PASSED: same-name registrations serialize on every round")
    return 0


if __name__ == "__main__":
    sys.exit(main())
