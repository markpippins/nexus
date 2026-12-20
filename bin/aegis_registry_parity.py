#!/usr/bin/env python3
"""Compare Aegis registry reads across TypeScript, Moleculer and JVM.

Run from Titanium with python3 bin/aegis_registry_parity.py. Override the
three service origins for drills. Each pass reads the complete list once per
tier. A second, reverse pass brackets the comparison. Stable matching rows
establish observed read parity only, never shared database or write authority.
Exit 0 for matching samples, 1 for differences, 2 for inconclusive evidence.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ROUTES = {
    "typescript": "/api/registries",
    "moleculer": "/api/registries",
    "jvm": "/api/aegis/registries",
}
MAX_BYTES = 8 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    """A redirect might make two supposedly distinct services compare equal."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def read_json(url, timeout):
    req = Request(url, headers={"Accept": "application/json", "Cache-Control": "no-cache"})
    with build_opener(NoRedirect()).open(req, timeout=timeout) as response:
        if response.status != 200:
            raise ValueError("unexpected status")
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized response")
    return json.loads(raw, object_pairs_hook=unique_fields)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def index_rows(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError("expected items array")
    rows = {}
    for row in payload["items"]:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), str) and row[key].strip()
            for key in ("id", "name", "version", "updated_at")
        ):
            raise ValueError("missing registry identity or revision")
        if row["id"] in rows:
            raise ValueError("duplicate registry id")
        rows[row["id"]] = row
    if not rows:
        raise ValueError("no registry evidence")
    return rows


def sample(url, timeout, fetch):
    evidence = {"observed_at": datetime.now(timezone.utc).isoformat()}
    try:
        payload = fetch(url, timeout)
        rows = index_rows(payload)
        revisions = {key: [row["version"], row["updated_at"]] for key, row in rows.items()}
        evidence.update(count=len(rows), revisions_sha256=fingerprint(revisions),
                        response_sha256=fingerprint(payload))
        return evidence, payload
    except HTTPError as exc:
        evidence["error"] = f"http_{exc.code}"
        exc.close()
    except (OSError, HTTPException, ValueError, RecursionError) as exc:
        # Do not include raw responses, exception text or TLA+ source in reports.
        evidence["error"] = type(exc).__name__
    return evidence, None


def changed_keys(first, second):
    return sorted(key for key in first.keys() | second.keys()
                  if key not in first or key not in second
                  or canonical(first[key]) != canonical(second[key]))


def compare(baseline, target):
    left, right = index_rows(baseline), index_rows(target)
    differences = {}
    skew = []
    for key in sorted(left.keys() & right.keys()):
        fields = changed_keys(left[key], right[key])
        if fields:
            differences[key] = fields
            if {"version", "updated_at"}.intersection(fields):
                skew.append(key)
    return {
        "missing": sorted(left.keys() - right.keys()),
        "extra": sorted(right.keys() - left.keys()),
        "revision_skew": skew,
        "changed_fields": differences,
        "order_changed": left.keys() == right.keys() and list(left) != list(right),
        "envelope_fields": [k for k in changed_keys(baseline, target) if k != "items"],
    }


def check(origins, timeout=5, fetch=read_json):
    urls = {tier: origins[tier].rstrip("/") + path for tier, path in ROUTES.items()}
    sources = {tier: {"url": url, "samples": []} for tier, url in urls.items()}
    report = {"schema_version": 1, "tool": "aegis-registry-parity",
              "sources": sources, "baseline": "typescript", "comparisons": {}}
    first = {}
    for order in (list(urls), reversed(urls)):
        for tier in order:
            evidence, payload = sample(urls[tier], timeout, fetch)
            sources[tier]["samples"].append(evidence)
            first.setdefault(tier, payload)

    if any("error" in s for source in sources.values() for s in source["samples"]):
        report["status"] = "incomplete"
    elif any(source["samples"][0]["response_sha256"] != source["samples"][1]["response_sha256"]
             for source in sources.values()):
        report["status"] = "unstable"
    else:
        diffs = report["comparisons"]
        for tier in ("moleculer", "jvm"):
            diffs[tier] = compare(first["typescript"], first[tier])
        if any(d["revision_skew"] or d["missing"] or d["extra"] for d in diffs.values()):
            report["status"] = "different_snapshots"
        elif any(any(d.values()) for d in diffs.values()):
            report["status"] = "different_responses"
        else:
            report["status"] = "match"
    return report


def origin(value):
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment):
        raise argparse.ArgumentTypeError("expected an HTTP(S) origin without credentials")
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    default_port = 443 if parsed.scheme == "https" else 80
    port = f":{parsed.port}" if parsed.port is not None and parsed.port != default_port else ""
    return f"{parsed.scheme}://{host}{port}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--typescript", type=origin, default="http://localhost:3116")
    parser.add_argument("--moleculer", type=origin,
                        default=f"http://{os.getenv('NEXUS_DEUTERIUM_HOST', 'deuterium')}:4116")
    parser.add_argument("--jvm", type=origin,
                        default=f"http://{os.getenv('NEXUS_THALLIUM_HOST', 'thallium')}:8092")
    parser.add_argument("--timeout", type=float, default=5)
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout must be finite and positive")
    origins = {tier: getattr(args, tier) for tier in ROUTES}
    if len(set(origins.values())) != len(origins):
        parser.error("supply three distinct origins")
    report = check(origins, args.timeout)
    print(json.dumps(report, sort_keys=True))
    return {"match": 0, "different_responses": 1}.get(report["status"], 2)


if __name__ == "__main__":
    sys.exit(main())
