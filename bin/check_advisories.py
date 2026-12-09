#!/usr/bin/env python3
"""check_advisories.py — turn dependency-advisory triage into a standing check.

Why this exists: on 2026-12-09 `GHSA-jgj7-c8vj-w563` (jasypt-spring-boot,
CVE-2026-9370) was triaged by hand, judged not applicable, and written into a
census artifact and an agent record (record `9720e9bb`, census `f74d5903`).
That judgment was correct and re-checkable, but nothing made it recur: the next
advisory against the same dependency would have needed the whole performance
again, and a judgment made once could quietly stop being true. This tool makes
the closure a row in `docs/security/advisory-allowlist.json` (a data entry,
with an owner and a re-review date) and the discovery part a nightly job.

## What goes unseen if this job dies

A new advisory against a shipped dependency, found by whoever happens to build
next, or by nobody. The allowlist also stops being re-checked on its review
dates, so a closure that was true today keeps being cited as if it still were.
The scheduled home is `.github/workflows/advisory-scan.yml`, which states the
same failure in its header comment.

## What it covers — declared, not implied

* **Maven (always).** Every `<dependency>` declared in `jvm/**/pom.xml` with a
  literal version, including `dependencyManagement`. A version inherited from a
  parent BOM or written as `${property}` cannot be resolved without a build, so
  those are counted as "unresolved" in the output instead of being silently
  dropped — coverage you can see is the point.
* **npm (default; `--no-npm` disables).** Every package pinned by every
  *tracked* `package-lock.json` — tree-wide, dev dependencies included. Tracked,
  not globbed: `angular/*/package-lock.json` is gitignored (the opt-in list in
  `.gitignore` decides which services ship a lock), so a glob would scan what a
  developer happened to install here and CI would scan a different, often
  empty, set. The inventory is the repository, not the working copy; the count
  of `package.json` files with no committed lock is printed so the gap is
  visible.

A component set is only believable if it is non-empty and if the answer says
something. Both are enforced (see the vacuous-pass guards below).

## Allowlist and baseline

`docs/security/advisory-allowlist.json` holds decisions: an `id`, an optional
`package`/`ecosystem` narrowing, a `reason`, an `owner`, and a `review_by`
date. `docs/security/advisory-baseline-npm.json` holds the npm tree as it stood
when npm coverage was enabled: for each advisory, the exact `package@version`
pairs it was found on, why the fix is deferred, and a re-review date. The
baseline is version-exact on purpose — a *new* package or version picking up an
old advisory is a new finding, not the baseline.

Three ways either file can go red:

  * a finding matches no entry                     → NEW
  * a matching entry's `review_by` has passed      → EXPIRED
  * an entry in a scanned ecosystem matched nothing → STALE

STALE is a ratchet, not noise: a waiver whose advisory disappeared is a claim
that is no longer true, and the repo's manifest guards already fail on exactly
that shape (`bin/tests-ci-manifest.json`).

## Vacuous-pass guards (the part that makes green mean something)

  1. No components discovered at all          → exit 2, never "clean".
  2. OSV answered a different number of queries than it was asked → exit 2.
  3. A canary query must still return its known advisory. A wrong endpoint, a
     changed response shape, or an ecosystem name typo otherwise looks exactly
     like "no vulnerabilities". `--no-canary` is for offline report runs.

## Usage

    python3 bin/check_advisories.py                 # Maven + npm, live OSV
    python3 bin/check_advisories.py --no-npm        # Maven only
    python3 bin/check_advisories.py --report r.json # offline, reproducible
    python3 bin/check_advisories.py --json          # machine-readable

Exit codes:
    0  every advisory is allowlisted (or none was found)
    1  a new advisory, an expired waiver, or a stale waiver
    2  tool error: nothing scanned, unreadable input, OSV failure, or a
       canary that did not answer (the vacuous-pass direction)
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

REPO = Path(__file__).resolve().parents[1]
ALLOWLIST = REPO / "docs" / "security" / "advisory-allowlist.json"
BASELINE = REPO / "docs" / "security" / "advisory-baseline-npm.json"
OSV_BATCH = "https://api.osv.dev/v1/querybatch"
BATCH_LIMIT = 1000  # OSV rejects a batch larger than this (HTTP 400).

# A query whose answer is known and immutable: the advisory's affected range
# ends at 4.0.4, so 3.0.5 stays affected. It is excluded from triage.
CANARY: Dict[str, str] = {
    "ecosystem": "Maven",
    "name": "com.github.ulisesbocchio:jasypt-spring-boot-starter",
    "version": "3.0.5",
    "expect": "GHSA-jgj7-c8vj-w563",
}

OK, NEW, EXPIRED, STALE = "OK", "NEW", "EXPIRED", "STALE"


# ── discovery ────────────────────────────────────────────────────────────────


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(node: ET.Element, name: str) -> Optional[str]:
    for child in node:
        if _localname(child.tag) == name:
            return (child.text or "").strip() or None
    return None


def load_pom_components(root: Path) -> Tuple[List[Dict[str, str]], List[str], int]:
    """(components, manifests, unresolved) from every pom under jvm/."""
    components: List[Dict[str, str]] = []
    manifests: List[str] = []
    unresolved = 0
    for pom in sorted(root.glob("jvm/**/pom.xml")):
        try:
            tree = ET.parse(pom)
        except (ET.ParseError, OSError):
            continue
        manifests.append(str(pom.relative_to(root)))
        for dep in tree.getroot().iter():
            if _localname(dep.tag) != "dependency":
                continue
            group = _child_text(dep, "groupId")
            artifact = _child_text(dep, "artifactId")
            version = _child_text(dep, "version")
            if not (group and artifact):
                continue
            if not version or "$" in version:
                unresolved += 1
                continue
            components.append({
                "ecosystem": "Maven",
                "name": f"{group}:{artifact}",
                "version": version,
                "source": str(pom.relative_to(root)),
            })
    return components, manifests, unresolved


def _tracked(root: Path, pattern: str) -> List[Path]:
    """Paths git knows about. The inventory must be the repository, not the disk."""
    try:
        ran = subprocess.run(
            ["git", "-C", str(root), "ls-files", pattern],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ScanError(f"cannot list tracked {pattern} (git): {exc}")
    if ran.returncode != 0:
        raise ScanError(
            f"cannot list tracked {pattern} (git rc={ran.returncode}): "
            f"{ran.stderr.strip()[:200]}")
    return [root / line for line in ran.stdout.splitlines() if line.strip()]


def npm_inventory(root: Path) -> Tuple[List[Path], int]:
    """(tracked lockfiles, package.json manifests with no committed lock)."""
    lockfiles = _tracked(root, "*package-lock.json")
    manifests = _tracked(root, "*package.json")
    locked_dirs = {path.parent for path in lockfiles}
    uncovered = sum(1 for m in manifests if m.parent not in locked_dirs)
    return lockfiles, uncovered


def load_npm_components(root: Path, lockfiles: Optional[List[Path]] = None
                        ) -> Tuple[List[Dict[str, str]], List[str], int]:
    """(components, manifests, unresolved) from every tracked npm lockfile.

    Tree-wide: every package the lockfiles pin, dev included.

    Each file is checked against its own contents. A lockfile whose `packages`
    map is absent, empty, or has an entry that cannot be read is a truncated
    inventory and raises — "fewer packages" would otherwise look exactly like
    "fewer vulnerabilities".
    """
    files = lockfiles if lockfiles is not None else npm_inventory(root)[0]
    if not files:
        raise ScanError(
            "no tracked package-lock.json files — npm coverage would be empty "
            "(vacuous-pass guard 1)")
    components: List[Dict[str, str]] = []
    manifests: List[str] = []
    unresolved = 0
    for path in files:
        try:
            rel = str(path.relative_to(root))
        except ValueError:
            rel = str(path)
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ScanError(f"cannot read lockfile {rel}: {exc}")
        locked = doc.get("packages")
        if not isinstance(locked, dict):
            raise ScanError(
                f"{rel}: no `packages` map (lockfileVersion "
                f"{doc.get('lockfileVersion')!r}) — a lockfile this tool cannot "
                f"read must not shrink coverage")
        pinned = [(k, v) for k, v in locked.items() if "node_modules/" in k]
        if not pinned:
            raise ScanError(
                f"{rel}: `packages` has no node_modules entries — truncated inventory")
        manifests.append(rel)
        for key, entry in pinned:
            version = entry.get("version") if isinstance(entry, dict) else None
            if not version:
                unresolved += 1
                continue
            components.append({
                "ecosystem": "npm",
                "name": key.split("node_modules/")[-1],
                "version": str(version),
                "source": rel,
            })
    if not components:
        raise ScanError(
            "the tracked lockfiles pinned no readable versions — empty inventory, "
            "not a clean result (vacuous-pass guard 1)")
    return components, manifests, unresolved


def dedupe(components: Iterable[Dict[str, str]]) -> List[Dict[str, str]]:
    seen: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    for c in components:
        key = (c["ecosystem"], c["name"], c["version"])
        seen.setdefault(key, c)
    return [seen[k] for k in sorted(seen)]


# ── transport ────────────────────────────────────────────────────────────────


class ScanError(RuntimeError):
    """A failure that must read as 'the scan did not happen', never as clean."""


def _post(query: List[Dict[str, Any]], timeout: int, attempts: int = 3) -> List[Dict[str, Any]]:
    body = json.dumps({"queries": query}).encode("utf-8")
    last: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(
                OSV_BATCH, data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            results = payload.get("results")
            if not isinstance(results, list):
                raise ScanError("OSV response has no `results` list")
            return results
        except (urllib.error.URLError, OSError, json.JSONDecodeError, ScanError) as exc:
            last = exc
            if attempt + 1 < attempts:
                time.sleep(1 + attempt)
    raise ScanError(f"OSV query failed after {attempts} attempts: {last}")


def query_osv(components: List[Dict[str, str]], timeout: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for start in range(0, len(components), BATCH_LIMIT):
        chunk = components[start:start + BATCH_LIMIT]
        query = [{"package": {"name": c["name"], "ecosystem": c["ecosystem"]},
                  "version": c["version"]} for c in chunk]
        results = _post(query, timeout)
        if len(results) != len(chunk):
            # The vacuous-pass direction: fewer answers than questions must
            # never be read as "the unanswered ones are clean".
            raise ScanError(
                f"OSV answered {len(results)} of {len(chunk)} queries in one batch")
        out.extend(results)
    return out


def check_canary(timeout: int) -> None:
    query = [{"package": {"name": CANARY["name"], "ecosystem": CANARY["ecosystem"]},
              "version": CANARY["version"]}]
    results = _post(query, timeout)
    if len(results) != 1:
        raise ScanError(f"canary: OSV answered {len(results)} of 1 query")
    ids = {v.get("id") for v in results[0].get("vulns") or []}
    if CANARY["expect"] not in ids:
        raise ScanError(
            "canary did not return " + CANARY["expect"] + " — the scan cannot "
            "tell 'no vulnerabilities' from 'the query path is broken'. "
            "Answers: " + (", ".join(sorted(i for i in ids if i)) or "none"))


# ── allowlist ────────────────────────────────────────────────────────────────


REQUIRED_ENTRY = ("id", "reason", "owner", "review_by")


def load_entries(path: Path, source: str = "allowlist") -> List[Dict[str, Any]]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScanError(f"cannot read {source} {path}: {exc}")
    entries = doc.get("entries")
    if not isinstance(entries, list):
        raise ScanError(f"{path}: top-level `entries` must be a list")
    for i, entry in enumerate(entries):
        missing = [k for k in REQUIRED_ENTRY if not entry.get(k)]
        if missing:
            raise ScanError(f"{path}: entry {i} is missing {', '.join(missing)}")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(entry["review_by"])):
            raise ScanError(f"{path}: entry {i} review_by must be YYYY-MM-DD")
        if "match" in entry and not isinstance(entry["match"], list):
            raise ScanError(f"{path}: entry {i} `match` must be a list of name@version")
        entry["_source"] = source
    return entries


def load_allowlist(path: Path) -> List[Dict[str, Any]]:
    """One decision file (the historical single-file entry point)."""
    return load_entries(path)


def entry_matches(entry: Dict[str, Any], finding: Dict[str, str]) -> bool:
    """`match` is version-exact; `package` (without it) covers every version."""
    if entry["id"] != finding["id"]:
        return False
    if entry.get("ecosystem") and entry["ecosystem"] != finding["ecosystem"]:
        return False
    exact = entry.get("match")
    if exact is not None:
        return f"{finding['package']}@{finding['version']}" in exact
    if entry.get("package") and entry["package"] != finding["package"]:
        return False
    return True


# ── evaluation ───────────────────────────────────────────────────────────────


def findings_from(components: List[Dict[str, str]],
                  results: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    found: List[Dict[str, str]] = []
    for component, result in zip(components, results):
        for vuln in (result or {}).get("vulns") or []:
            vid = vuln.get("id")
            if not vid:
                continue
            found.append({
                "id": vid,
                "ecosystem": component["ecosystem"],
                "package": component["name"],
                "version": component["version"],
                "source": component.get("source", ""),
            })
    return found


def _short(text: str, limit: int = 110) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def evaluate(findings: List[Dict[str, str]], entries: List[Dict[str, Any]],
             scanned_ecosystems: set, today: date) -> Tuple[List[Dict[str, str]], int]:
    """(rows, exit code). Deterministic: same inputs, same rows and order."""
    rows: List[Dict[str, str]] = []
    used = set()
    for f in sorted(findings, key=lambda f: (f["id"], f["package"], f["version"])):
        match = next((e for e in entries if entry_matches(e, f)), None)
        row = dict(f)
        if match is None:
            row["status"] = NEW
            row["detail"] = "no allowlist entry — triage it, then fix or allowlist"
        elif str(match["review_by"]) < today.isoformat():
            row["status"] = EXPIRED
            row["detail"] = (f"waiver expired {match['review_by']} — re-review "
                             f"(owner {match['owner']}, record {match.get('record', '-')})")
            used.add(id(match))
        else:
            row["status"] = OK
            row["reason"] = match["reason"]
            row["via"] = match.get("_source", "allowlist")
            record = f", record {match['record']}" if match.get("record") else ""
            row["detail"] = (f"{row['via']} to {match['review_by']}: "
                             f"{_short(match['reason'])} "
                             f"(owner {match['owner']}{record})")
            used.add(id(match))
        rows.append(row)

    for entry in entries:
        if entry.get("ecosystem") and entry["ecosystem"] not in scanned_ecosystems:
            continue  # not exercised by this run's coverage; not stale either.
        if id(entry) in used:
            continue
        if not any(entry_matches(entry, f) for f in findings):
            rows.append({
                "id": entry["id"],
                "ecosystem": entry.get("ecosystem", "-"),
                "package": entry.get("package", "-"),
                "version": "-",
                "source": "-",
                "status": STALE,
                "detail": ("waiver matched nothing in this run — delete it or say "
                           "why it still applies"),
            })

    failed = any(r["status"] != OK for r in rows)
    return rows, (1 if failed else 0)


def render(summary: Dict[str, Any], rows: List[Dict[str, str]]) -> str:
    lines = [
        "advisory scan: " + summary["coverage"],
        f"waivers: {summary['allowlist']} + {summary['baseline']} "
        f"({summary['entries']} entries, {summary['exercised']} exercised)",
    ]
    for row in rows:
        lines.append(
            f"  {row['status']:7} {row['id']}  {row['ecosystem']}/{row['package']}"
            f"@{row['version']}  [{row['source']}]  {row['detail']}")
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in (OK, NEW, EXPIRED, STALE)}
    if summary["exit"] == 0:
        lines.append(
            f"result: PASS — {counts[OK]} advisories, all allowlisted; "
            f"0 new, 0 expired, 0 stale")
    else:
        lines.append(
            f"result: FAIL — {counts[NEW]} new, {counts[EXPIRED]} expired, "
            f"{counts[STALE]} stale waiver(s); {counts[OK]} allowlisted")
    return "\n".join(lines)


# ── main ─────────────────────────────────────────────────────────────────────


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Scan declared dependencies for advisories and apply the allowlist.")
    ap.add_argument("--root", default=str(REPO), help="repository root (default: this checkout)")
    ap.add_argument("--npm", action=argparse.BooleanOptionalAction, default=True,
                    help="scan the tracked npm lockfiles too (default: on; "
                         "--no-npm for a Maven-only run)")
    ap.add_argument("--allowlist", default=str(ALLOWLIST))
    ap.add_argument("--baseline", default=str(BASELINE),
                    help="npm baseline waivers (default: docs/security/advisory-baseline-npm.json)")
    ap.add_argument("--report", help="offline report JSON {components, results} instead of OSV")
    ap.add_argument("--timeout", type=int, default=60, help="per-request seconds")
    ap.add_argument("--no-canary", action="store_true",
                    help="skip the known-advisory canary (offline report runs only)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    try:
        if args.report:
            try:
                payload = json.loads(Path(args.report).read_text(encoding="utf-8"))
                components = payload["components"]
                results = payload["results"]
            except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
                raise ScanError(f"cannot read report {args.report}: {exc}")
            if len(components) != len(results):
                raise ScanError(
                    f"report has {len(components)} components but {len(results)} results")
            if not components:
                raise ScanError(
                    "report contains no components — a scan with an empty input "
                    "is not a clean result (vacuous-pass guard 1)")
            manifests: List[str] = ["(offline report)"]
            unresolved = 0
            coverage = (f"{len(components)} components from an offline report "
                        f"{args.report}")
        else:
            pom_components, manifests, unresolved = load_pom_components(root)
            components = list(pom_components)
            uncovered = 0
            if args.npm:
                lockfiles, uncovered = npm_inventory(root)
                npm_components, npm_manifests, npm_unresolved = load_npm_components(
                    root, lockfiles)
                components.extend(npm_components)
                unresolved += npm_unresolved
                manifests = manifests + npm_manifests
            components = dedupe(components)
            if not components:
                raise ScanError(
                    "no components discovered — a scan with an empty input is not "
                    "a clean result (vacuous-pass guard 1)")
            if not args.no_canary:
                check_canary(args.timeout)
            results = query_osv(components, args.timeout)
            per_ecosystem = ", ".join(
                f"{sum(1 for c in components if c['ecosystem'] == eco)} {eco}"
                for eco in sorted({c["ecosystem"] for c in components}))
            coverage = (f"{len(components)} components from {len(manifests)} manifests "
                        f"({per_ecosystem}; {unresolved} unresolved versions not scanned; "
                        f"{uncovered} package.json manifests have no committed lockfile)")
            if not args.no_canary:
                coverage += f"; canary {CANARY['expect']} ok"

        entries = load_entries(Path(args.allowlist), "allowlist")
        baseline_path = Path(args.baseline)
        if baseline_path.exists():
            baseline_entries = load_entries(baseline_path, "baseline")
            entries = entries + baseline_entries
        elif any(c["ecosystem"] == "npm" for c in components):
            raise ScanError(
                f"npm components are in scope but the baseline file is missing "
                f"({baseline_path}) — without it the whole baseline reads as new")
        found = findings_from(components, results)
        scanned = {c["ecosystem"] for c in components}
        rows, code = evaluate(found, entries, scanned, date.today())
        exercised = len({id(e) for r in rows if r["status"] == OK
                         for e in entries if entry_matches(e, r)})
        summary = {
            "coverage": coverage,
            "allowlist": str(Path(args.allowlist)),
            "baseline": str(baseline_path),
            "entries": len(entries),
            "exercised": exercised,
            "components": len(components),
            "manifests": len(manifests),
            "unresolved": unresolved,
            "advisories": len(found),
            "exit": code,
        }
        if args.json:
            print(json.dumps({"summary": summary, "rows": rows}, indent=2))
        else:
            print(render(summary, rows))
        return code
    except ScanError as exc:
        print(f"advisory-scan: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
