#!/usr/bin/env python3
"""Read-only verifier for the ratified WorkRequest disposition ledger.

The Planner ratified a 46-row amendment on 2026-11-12
(record 97b650f0-5398-428d-91ea-67c122f3164b) and the Architect approved the
surface and this verifier's contract (record 64e1aa2b-1af1-49d0-a1ab-8b997ba8be87).

What this verifies
------------------
1. The ratified artifact is internally coherent: unique rows, every MERGE
   carries a canonical target, every non-MERGE target is null, every target
   exists with a PROMOTE verdict, and any summary block the artifact declares
   (`total`, `counts`, `business_status_counts`, `plan_status_counts`) matches
   the counts its own rows give.
2. The artifact still matches the live table: all of its ids exist, business
   statuses and plan mappings are unchanged, and no unrecorded `plan_id`
   backfill has happened (it is deferred to the admin-gated apply step).
3. The live queue is still correctly described: plan 8261650 projects through
   `6217db7f` at `LIVE_QUEUE_EXPECTED_STATUS`, and pending plan 8261668 is
   reported as the known gap (it has no WorkRequest).

Expected counts are read from the artifact, never repeated in code
-----------------------------------------------------------------
The ratified artifact is the authority for how many rows carry each verdict,
business status and plan status. `expected_counts()` derives all three from the
artifact's rows, so ratifying an amendment is an artifact change, not a
matching edit to this guard. A summary block inside the artifact is checked
against its rows, so editing a row without its summary still fails.

Row classification
------------------
Every live row gets exactly one outcome: in the ratified ledger, pinned
out-of-window, dispositioned out-of-window, or unclassified. Pinned rows are
identity-pinned by `(id, legacy_id)` with a NULL `plan_id` and carry their
reason, so a pinned row is reported with its scope instead of as an anonymous
"known extra". Dispositioned rows left that pin set on 2026-12-11, when the
#8261674 W-B2 pair and the #8261675 W-B3 draft were linked or superseded against
plans whose `resolution.implementation_plan` parents now exist; their expected
state is asserted instead of "must stay untouched".

A pin states WHERE a row sits, never what to do with it. `66b9d2e0` postdates
the ledger's 2026-11-12 ratification, so the 46-row snapshot could not have
covered it: out of window by construction, and still undispositioned. A
disposition is the opposite: the row is named with the state it now holds. The
ratified 46-row ledger is not amended by either class. Unclassified rows fail
closed and are named.

What this must never do
-----------------------
No INSERT/UPDATE/DELETE, no DDL, no `business_status` or `plan_id` mutation,
no backfill, and no write to the artifact. The database session is opened
read-only; the only statements are SELECTs.

Exit codes
----------
0  verified (warnings are reported but do not fail unless --strict)
1  verification failure
2  usage or database/tool error

Usage
-----
    python3 bin/verify-workrequest-disposition.py
    python3 bin/verify-workrequest-disposition.py --json
    python3 bin/verify-workrequest-disposition.py --strict
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
DEFAULT_LEDGER = REPO / "docs" / "workrequest-disposition-amendment.json"

ARTIFACT = "work_request_disposition_ledger"
VERSION = 2
SUPERSEDES = "39443dee-5787-4dc7-a450-1bedc218a08e"

# The live queue row is the one ledger row whose plan may still be pending.
# Only its identity and the status it must project live in code; every
# distribution comes from the artifact (see `expected_counts`).
LIVE_QUEUE_PLAN = "8261650"
LIVE_QUEUE_ROW_ID = "6217db7f-577d-4a6d-9708-61167279aa2e"
LIVE_QUEUE_EXPECTED_STATUS = "pending"

# The verdict vocabulary. The distribution is not pinned here: the artifact's
# rows decide it and its own summary block is checked against them.
VERDICTS = frozenset({"COMPILE", "KEEP-COMPLETED", "MERGE", "PROMOTE", "RETIRE"})

# Optional summary blocks an artifact may declare. Each one, when present, must
# equal what its rows give.
SUMMARY_KEYS = ("total", "counts", "business_status_counts", "plan_status_counts")

# Rows present in resolution.work_request but deliberately outside this 46-row
# ledger, and still undispositioned. A pinned row must keep this legacy_id and a
# NULL plan_id; any mutation is a failure, and any other unknown row is
# unclassified and fails closed.
#
#   66b9d2e0            the 2026-11-14 wr-8261673 draft. The ledger was
#                       ratified 2026-11-12, so its 46-row snapshot could not
#                       have covered a row created two days later: out of
#                       window by construction, not missed. Giving it a
#                       verdict needs a Planner-ratified v3 amendment, so the
#                       pin is its owner record -- residual 5 of
#                       docs/lilac/ac13-bookkeeping-window-8261650.md. Left
#                       unclassified, it was this guard's only red.
PINNED_OUT_OF_WINDOW_ROWS = {
    "66b9d2e0-dfd2-4589-9d7f-55192825a9d8": "wr-8261673-1794650830-98004713",
}

# Why each pin exists. Keyed identically to the identities above so a pinned row
# is never reported anonymously; the pairing is asserted by
# test_pins_and_reasons_are_paired rather than left to review.
PINNED_ROW_REASONS = {
    "66b9d2e0-dfd2-4589-9d7f-55192825a9d8": (
        "postdates the 2026-11-12 ratification; undispositioned, owned by a "
        "Planner ledger v3 (residual 5)"
    ),
}

# Out-of-window rows that HAVE been dispositioned. These were the two #8261674
# W-B2 rows (pinned exactly as ac13_verify_8261650.py pins them) plus the
# #8261675 W-B3 draft, closed on 2026-12-11 once both plans were completed and
# their implementation_plan parents existed: 6bfebc75 is the plan's approved
# work request, the two drafts are superseded (context.cancellation.class).
# Unlike a pin, the expected state here is asserted, so a silent mutation of a
# dispositioned row still fails. The ratified ledger stays 46 rows.
DISPOSITIONED_OUT_OF_WINDOW_ROWS = {
    "6bfebc75-f9e2-4118-a86e-dae9c3ff5a32": {
        "legacy_id": "vision.work_requests:wr-8261674-1794937465-wb2ticketclass",
        "business_status": "APPROVED",
        "plan_id": "8261674",
        "reason": "#8261674 W-B2, linked to its plan",
    },
    "51d3e506-1bd8-40b5-b77f-4dca2df4dc7f": {
        "legacy_id": "wr-8261674-1794954783-7b623473",
        "business_status": "CANCELLED",
        "plan_id": "8261674",
        "reason": "#8261674 W-B2 draft, superseded by 6bfebc75",
    },
    "5a022778-0ef6-4ada-9f7a-bfd7797b6659": {
        "legacy_id": "wr-8261675-1795070266-c6cb71f6",
        "business_status": "CANCELLED",
        "plan_id": "8261675",
        "reason": "#8261675 W-B3 draft, superseded by the completed plan",
    },
}

ROW_LEDGER = "in_ledger"
ROW_PINNED_OUT_OF_WINDOW = "pinned_out_of_window"
ROW_DISPOSITIONED_OUT_OF_WINDOW = "dispositioned_out_of_window"
ROW_UNCLASSIFIED = "unclassified"
UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# Read-only by construction. Do not add a mutating statement here.
SQL_LIVE = """
SELECT w.id::text,
       w.business_status,
       COALESCE(w.legacy_id, ''),
       COALESCE(substring(w.legacy_id from 'wr-([0-9]+)'), ''),
       COALESCE(p.status, ''),
       COALESCE(w.plan_id::text, '')
  FROM resolution.work_request w
  LEFT JOIN nebula.implementation_plans p
    ON p.plan_number = substring(w.legacy_id from 'wr-([0-9]+)')
 ORDER BY w.id
"""
SQL_PENDING_WITHOUT_WR = """
SELECT p.plan_number
  FROM nebula.implementation_plans p
 WHERE p.status = 'pending'
   AND NOT EXISTS (
       SELECT 1
         FROM resolution.work_request w
        WHERE substring(w.legacy_id from 'wr-([0-9]+)') = p.plan_number
   )
 ORDER BY p.plan_number
"""


def load_ledger(path: str | os.PathLike[str]) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def expected_counts(doc: dict[str, Any]) -> dict[str, Any]:
    """The artifact's counts, derived from its own rows.

    Rows are the authority; no number is repeated in this module. The three
    distributions and the total move with the artifact, so a ratified
    amendment needs no matching edit here.
    """
    rows = [r for r in doc.get("rows") or [] if isinstance(r, dict)]
    return {
        "total": len(rows),
        "counts": dict(collections.Counter(r.get("verdict") for r in rows)),
        "business_status_counts": dict(
            collections.Counter(r.get("business_status") for r in rows)
        ),
        "plan_status_counts": dict(
            collections.Counter(r.get("plan_status") or "" for r in rows)
        ),
    }


def _is_uuid(value: Any) -> bool:
    return isinstance(value, str) and bool(UUID_RE.match(value))


def validate_artifact(doc: dict[str, Any]) -> list[str]:
    """Validate the ratified artifact without touching a database."""
    errors: list[str] = []

    if doc.get("artifact") != ARTIFACT:
        errors.append(f"artifact is {doc.get('artifact')!r}, expected {ARTIFACT!r}")
    if doc.get("version") != VERSION:
        errors.append(f"version is {doc.get('version')!r}, expected {VERSION}")
    if doc.get("status") != "ratified":
        errors.append(f"status is {doc.get('status')!r}, expected 'ratified'")
    if doc.get("supersedes") != SUPERSEDES:
        errors.append(
            f"supersedes is {doc.get('supersedes')!r}, expected {SUPERSEDES!r}"
        )

    ratified_by = doc.get("ratified_by") or {}
    for role in ("planner", "architect"):
        entry = ratified_by.get(role) or {}
        if not _is_uuid(entry.get("record_id")):
            errors.append(f"ratified_by.{role}.record_id is not a UUID")
    rules = doc.get("architecture_rules") or {}
    expected_rules = {
        "authority_model": "derived_read_model",
        "authoritative_surface": "nebula.implementation_plans",
        "apply_shape": "append_only_disposition_registry",
        "business_status_mutation": False,
        "merge_requires_target": True,
        "non_merge_target_must_be_null": True,
        "current_row_partial_unique_index": "WHERE supersedes_id IS NULL",
        "plan_id_backfill": "deferred_to_admin_gated_apply",
        "live_schema_data_application": "admin_gated_separate_step",
    }
    for key, want in expected_rules.items():
        if rules.get(key) != want:
            errors.append(f"architecture_rules.{key} is {rules.get(key)!r}, expected {want!r}")

    rows = doc.get("rows")
    if not isinstance(rows, list):
        return errors + ["rows is not a list"]

    # The artifact's own summary, checked against the rows it summarises. No
    # expected distribution is repeated in this module, so ratifying an
    # amendment never needs a matching code edit.
    derived = expected_counts(doc)
    for key in SUMMARY_KEYS:
        if key in doc and doc[key] != derived[key]:
            errors.append(f"{key} is {doc[key]!r}, rows give {derived[key]!r}")

    ids: list[str] = []
    by_id: dict[str, dict[str, Any]] = {}

    for index, row in enumerate(rows):
        label = f"row[{index}]"
        if not isinstance(row, dict):
            errors.append(f"{label} is not an object")
            continue
        rid = row.get("row_id")
        if not _is_uuid(rid):
            errors.append(f"{label}.row_id is not a UUID: {rid!r}")
            continue
        label = f"row {rid[:8]}"
        ids.append(rid)
        by_id[rid] = row

        verdict = row.get("verdict")
        if verdict not in VERDICTS:
            errors.append(f"{label}: unknown verdict {verdict!r}")

        status = row.get("business_status")
        if not isinstance(status, str) or not status:
            errors.append(f"{label}: business_status is empty")

        if not str(row.get("rationale") or "").strip():
            errors.append(f"{label}: rationale is empty")
        if not str(row.get("ledger_ref") or "").strip():
            errors.append(f"{label}: ledger_ref is empty")

        target = row.get("target")
        if verdict == "MERGE":
            if not _is_uuid(target):
                errors.append(f"{label}: MERGE requires a UUID target")
            elif target == rid:
                errors.append(f"{label}: MERGE target is itself")
        elif target is not None:
            errors.append(f"{label}: non-MERGE verdict {verdict!r} must have a null target")

    duplicates = sorted(rid for rid, n in collections.Counter(ids).items() if n > 1)
    if duplicates:
        errors.append(f"duplicate row ids: {', '.join(d[:8] for d in duplicates)}")

    if len(by_id) == len(rows):
        for rid, row in by_id.items():
            target = row.get("target")
            if row.get("verdict") != "MERGE":
                continue
            target_row = by_id.get(target) if isinstance(target, str) else None
            if target_row is None:
                errors.append(f"row {rid[:8]}: MERGE target {str(target)[:8]} is not in the ledger")
            elif target_row.get("verdict") != "PROMOTE":
                errors.append(
                    f"row {rid[:8]}: MERGE target {target[:8]} has verdict "
                    f"{target_row.get('verdict')!r}, expected PROMOTE"
                )

    live = by_id.get(LIVE_QUEUE_ROW_ID)
    if live is None:
        errors.append(f"the live queue row {LIVE_QUEUE_ROW_ID[:8]} is missing")
    elif (live.get("plan_number"), live.get("plan_status")) != (
        LIVE_QUEUE_PLAN,
        LIVE_QUEUE_EXPECTED_STATUS,
    ):
        errors.append(
            f"row {LIVE_QUEUE_ROW_ID[:8]} must project plan {LIVE_QUEUE_PLAN} "
            f"as {LIVE_QUEUE_EXPECTED_STATUS}"
        )

    return errors


def live_rows(conn) -> list[dict[str, Any]]:
    """Read the live projection. SELECT-only; the session is set read-only by main."""
    with conn.cursor() as cur:
        cur.execute(SQL_LIVE)
        rows = cur.fetchall()
    return [
        {
            "row_id": r[0],
            "business_status": r[1],
            "legacy_id": r[2],
            "plan_number": r[3],
            "plan_status": r[4],
            "plan_id": r[5],
        }
        for r in rows
    ]


def pending_plans_without_wr(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(SQL_PENDING_WITHOUT_WR)
        return [r[0] for r in cur.fetchall()]


def classify_row(row_id: str, ledger: dict[str, Any]) -> str:
    """One of ROW_LEDGER, ROW_PINNED_OUT_OF_WINDOW,
    ROW_DISPOSITIONED_OUT_OF_WINDOW, ROW_UNCLASSIFIED."""
    if row_id in ledger:
        return ROW_LEDGER
    if row_id in PINNED_OUT_OF_WINDOW_ROWS:
        return ROW_PINNED_OUT_OF_WINDOW
    if row_id in DISPOSITIONED_OUT_OF_WINDOW_ROWS:
        return ROW_DISPOSITIONED_OUT_OF_WINDOW
    return ROW_UNCLASSIFIED


def validate_live(
    doc: dict[str, Any],
    rows: list[dict[str, Any]],
    pending_without_wr: list[str],
) -> tuple[list[str], list[str]]:
    """Compare the artifact to a live read. Returns (errors, warnings)."""
    errors: list[str] = []
    warnings: list[str] = []
    expected = {r["row_id"]: r for r in doc.get("rows", [])}
    actual = {r["row_id"]: r for r in rows}
    derived = expected_counts(doc)

    pinned = sorted(rid for rid in actual if classify_row(rid, expected) == ROW_PINNED_OUT_OF_WINDOW)
    dispositioned = sorted(
        rid for rid in actual
        if classify_row(rid, expected) == ROW_DISPOSITIONED_OUT_OF_WINDOW
    )
    unclassified = sorted(
        rid for rid in actual if classify_row(rid, expected) == ROW_UNCLASSIFIED
    )

    # A duplicated id collapses in `actual`, so this count is what catches it.
    accounted = (
        len(expected.keys() & actual.keys())
        + len(pinned)
        + len(dispositioned)
        + len(unclassified)
    )
    if accounted != len(rows):
        errors.append(
            f"live row count is {len(rows)} but only {accounted} row(s) are accounted for"
        )

    missing = sorted(set(expected) - set(actual))
    if missing:
        errors.append(f"live table is missing {len(missing)} row(s): {', '.join(x[:8] for x in missing)}")
    if unclassified:
        errors.append(
            f"live table has {len(unclassified)} row(s) not classified by the ledger: "
            f"{', '.join(x[:8] for x in unclassified)}"
        )
    if pinned:
        details = "; ".join(
            f"{rid[:8]} ({PINNED_ROW_REASONS[rid]})" for rid in pinned
        )
        warnings.append(
            f"{len(pinned)} pinned out-of-window row(s) present and "
            f"identity-matched, none dispositioned: {details}"
        )
    for rid in pinned:
        want_legacy = PINNED_OUT_OF_WINDOW_ROWS[rid]
        if (actual[rid].get("legacy_id") or "") != want_legacy:
            errors.append(
                f"pinned out-of-window row {rid[:8]}: legacy_id is "
                f"{actual[rid].get('legacy_id')!r}, expected {want_legacy!r}"
            )
        if actual[rid].get("plan_id"):
            errors.append(
                f"pinned out-of-window row {rid[:8]} has plan_id "
                f"{actual[rid]['plan_id']!r}, expected NULL"
            )

    if dispositioned:
        details = "; ".join(
            f"{rid[:8]} ({DISPOSITIONED_OUT_OF_WINDOW_ROWS[rid]['reason']})"
            for rid in dispositioned
        )
        warnings.append(
            f"{len(dispositioned)} dispositioned out-of-window row(s) present "
            f"and matched: {details}"
        )
    for rid in dispositioned:
        want = DISPOSITIONED_OUT_OF_WINDOW_ROWS[rid]
        got = actual[rid]
        for field in ("legacy_id", "business_status", "plan_id"):
            if (got.get(field) or "") != (want[field] or ""):
                errors.append(
                    f"dispositioned out-of-window row {rid[:8]}: {field} is "
                    f"{got.get(field)!r}, expected {want[field]!r}"
                )

    statuses: collections.Counter[str] = collections.Counter()
    plan_statuses: collections.Counter[str] = collections.Counter()
    plan_ids: collections.Counter[str] = collections.Counter()
    for rid, row in actual.items():
        exp = expected.get(rid)
        if exp is None:
            continue
        statuses[row["business_status"]] += 1
        plan_statuses[row["plan_status"] or ""] += 1
        plan_ids[row["plan_id"] or ""] += 1
        if row["business_status"] != exp.get("business_status"):
            errors.append(
                f"row {rid[:8]}: business_status is {row['business_status']!r}, "
                f"artifact recorded {exp.get('business_status')!r}"
            )
        if (row["plan_number"] or "") != (exp.get("plan_number") or ""):
            errors.append(
                f"row {rid[:8]}: plan_number is {row['plan_number']!r}, "
                f"artifact recorded {exp.get('plan_number')!r}"
            )
        if (row["plan_status"] or "") != (exp.get("plan_status") or ""):
            errors.append(
                f"row {rid[:8]}: plan_status is {row['plan_status']!r}, "
                f"artifact recorded {exp.get('plan_status')!r}"
            )

    if not missing and dict(statuses) != derived["business_status_counts"]:
        errors.append(
            f"live business status counts are {dict(statuses)}, "
            f"the artifact's rows give {derived['business_status_counts']}"
        )
    if not missing and dict(plan_statuses) != derived["plan_status_counts"]:
        errors.append(
            f"live plan status counts are {dict(plan_statuses)}, "
            f"the artifact's rows give {derived['plan_status_counts']}"
        )

    backfilled = sum(n for value, n in plan_ids.items() if value)
    if backfilled:
        warnings.append(
            f"plan_id is populated on {backfilled}/{len(expected)} row(s); the ratified "
            "snapshot expects none and the backfill is a separate admin-gated step"
        )
    else:
        warnings.append(
            f"plan_id is still 0/{len(expected)}; the backfill remains deferred"
        )

    if pending_without_wr:
        warnings.append(
            "pending plan(s) with no WorkRequest: " + ", ".join(pending_without_wr)
            + " — this is why the table is a derived read model, not the queue"
        )
    else:
        errors.append("no pending plan without a WorkRequest; the recorded 8261668 gap disappeared")

    live = actual.get(LIVE_QUEUE_ROW_ID)
    if live is None or live.get("plan_status") != LIVE_QUEUE_EXPECTED_STATUS:
        errors.append(
            f"row {LIVE_QUEUE_ROW_ID[:8]} no longer projects a "
            f"{LIVE_QUEUE_EXPECTED_STATUS} plan"
        )

    return errors, warnings


def summarize(doc: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    verdicts = collections.Counter(r["verdict"] for r in doc.get("rows", []))
    statuses = collections.Counter(r.get("business_status") for r in rows)
    plans = collections.Counter(r.get("plan_status") or "" for r in rows)
    return {
        "artifact_status": doc.get("status"),
        "total": len(rows),
        "verdicts": dict(sorted(verdicts.items())),
        "business_status": dict(sorted(statuses.items())),
        "plan_status": dict(sorted(plans.items())),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ledger", default=str(DEFAULT_LEDGER), help="ratified JSON ledger")
    ap.add_argument(
        "--database-url",
        default=os.environ.get("NEXUS_PG_DSN", "postgresql://pguser:pgpass@localhost:5432/nexus"),
        help="Postgres DSN (read-only session; SELECT only)",
    )
    ap.add_argument("--json", action="store_true", help="machine-readable result")
    ap.add_argument("--strict", action="store_true", help="treat warnings as failures")
    args = ap.parse_args(argv)

    try:
        doc = load_ledger(args.ledger)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ledger error: {exc}", file=sys.stderr)
        return 2

    errors = validate_artifact(doc)
    warnings: list[str] = []

    try:
        import psycopg2  # local import: artifact-only checks work without the driver
    except Exception as exc:  # pragma: no cover - environment dependent
        print(f"database driver unavailable: {exc}", file=sys.stderr)
        return 2

    conn = None
    try:
        conn = psycopg2.connect(args.database_url)
        # Belt and braces: both the session default and the connection option.
        conn.set_session(readonly=True, autocommit=True)
        rows = live_rows(conn)
        gaps = pending_plans_without_wr(conn)
    except Exception as exc:
        print(f"database error: {exc}", file=sys.stderr)
        return 2
    finally:
        if conn is not None:
            conn.close()

    live_errors, live_warnings = validate_live(doc, rows, gaps)
    errors.extend(live_errors)
    warnings.extend(live_warnings)

    if args.strict:
        errors.extend(warnings)

    result = {
        "ok": not errors,
        "ledger": args.ledger,
        "summary": summarize(doc, rows),
        "errors": errors,
        "warnings": warnings,
    }
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        s = result["summary"]
        print(f"WorkRequest disposition verifier — {s['total']} rows; artifact {s['artifact_status']}")
        print(f"verdicts: {s['verdicts']}")
        print(f"business status: {s['business_status']}")
        print(f"plan status: {s['plan_status']}")
        for warning in warnings:
            print(f"WARN: {warning}")
        for error in errors:
            print(f"FAIL: {error}")
        print("OK: ratified artifact matches live state" if not errors else f"FAILED: {len(errors)} error(s)")
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
