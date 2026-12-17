#!/usr/bin/env python3
"""Regression guard: execution-read payload parity for work-requests.

Compares the work-request LIST and DETAIL payloads for id, title, description
and business status after field-name normalization, and reports matched /
mismatched / unreadable counts. Fails closed on any mismatch or unreadable
endpoint so a future change that drops or renames any of the four compared
fields is caught before merge.

Hermetic: no database, no network, no psycopg2. The comparison logic is
exercised against synthetic list/detail payloads shaped like the vision
work-request surface (id, title, description, business_status).
"""

from __future__ import annotations

import pytest

COMPARE_FIELDS = ("id", "title", "description", "business_status")


def normalize(payload):
    """Map a payload to the four compared fields, accepting camelCase businessStatus."""
    return {
        "id": payload.get("id"),
        "title": payload.get("title"),
        "description": payload.get("description"),
        "business_status": payload.get(
            "business_status", payload.get("businessStatus")
        ),
    }


def compare_list_vs_detail(list_payloads, fetch_detail):
    """Compare each list item against its detail payload.

    Returns (counts, findings). counts has keys matched, mismatched, unreadable.
    A non-None detail that differs on any compared field is a mismatch; a detail
    that raises or is None is unreadable.
    """
    matched = mismatched = unreadable = 0
    findings = []
    for item in list_payloads:
        request_id = item.get("id")
        try:
            detail = fetch_detail(request_id)
        except Exception as exc:  # unreadable endpoint
            unreadable += 1
            findings.append({
                "request_id": request_id,
                "class": "unreadable",
                "error": str(exc),
            })
            continue
        if detail is None:
            unreadable += 1
            findings.append({
                "request_id": request_id,
                "class": "unreadable",
                "error": "detail endpoint returned no payload",
            })
            continue
        left = normalize(item)
        right = normalize(detail)
        drifts = [f for f in COMPARE_FIELDS if left.get(f) != right.get(f)]
        if drifts:
            mismatched += 1
            findings.append({
                "request_id": request_id,
                "class": "mismatch",
                "fields": drifts,
                "list": left,
                "detail": right,
            })
        else:
            matched += 1
    counts = {"matched": matched, "mismatched": mismatched, "unreadable": unreadable}
    return counts, findings


def assert_parity(counts, findings):
    """Assert the parity guard is clean; raises AssertionError otherwise."""
    total = counts["matched"] + counts["mismatched"] + counts["unreadable"]
    assert counts["mismatched"] == 0, (
        f"{counts['mismatched']} payload mismatch(es): {findings}"
    )
    assert counts["unreadable"] == 0, (
        f"{counts['unreadable']} unreadable endpoint(s): {findings}"
    )
    assert total > 0, "no payloads were compared"
    return counts


def _list_item(request_id, title="Payroll run", description="Monthly payroll",
               business_status="DISPATCHED"):
    return {
        "id": request_id,
        "title": title,
        "description": description,
        "business_status": business_status,
    }


def _detail(request_id, **overrides):
    base = {
        "id": request_id,
        "title": "Payroll run",
        "description": "Monthly payroll",
        "business_status": "DISPATCHED",
    }
    base.update(overrides)
    return base


# ── clean parity ──────────────────────────────────────────────────────────

def test_clean_list_and_detail_are_fully_paritous():
    items = [_list_item("wr-1"), _list_item("wr-2")]

    def fetch(request_id):
        return _detail(request_id)

    counts, findings = compare_list_vs_detail(items, fetch)
    assert counts == {"matched": 2, "mismatched": 0, "unreadable": 0}
    assert_parity(counts, findings)


# ── field-name normalization ──────────────────────────────────────────────

def test_business_status_camel_case_alias_is_normalized():
    items = [_list_item("wr-1")]

    def fetch(request_id):
        return {"id": "wr-1", "title": "Payroll run", "description": "Monthly payroll",
                "businessStatus": "DISPATCHED"}

    counts, _ = compare_list_vs_detail(items, fetch)
    assert counts == {"matched": 1, "mismatched": 0, "unreadable": 0}


# ── dropped / renamed field -> mismatch -> fail closed ────────────────────

def test_dropped_description_is_a_mismatch():
    items = [_list_item("wr-1")]

    def fetch(request_id):
        return {"id": "wr-1", "title": "Payroll run", "business_status": "DISPATCHED"}

    counts, findings = compare_list_vs_detail(items, fetch)
    assert counts == {"matched": 0, "mismatched": 1, "unreadable": 0}
    assert findings[0]["class"] == "mismatch"
    assert "description" in findings[0]["fields"]
    with pytest.raises(AssertionError):
        assert_parity(counts, findings)


def test_renamed_business_status_is_a_mismatch():
    items = [_list_item("wr-1")]

    def fetch(request_id):
        return {"id": "wr-1", "title": "Payroll run", "description": "Monthly payroll",
                "execution_state": "DISPATCHED"}

    counts, findings = compare_list_vs_detail(items, fetch)
    assert counts == {"matched": 0, "mismatched": 1, "unreadable": 0}
    assert "business_status" in findings[0]["fields"]
    with pytest.raises(AssertionError):
        assert_parity(counts, findings)


def test_changed_value_is_a_mismatch():
    items = [_list_item("wr-1")]

    def fetch(request_id):
        return _detail("wr-1", business_status="CANCELLED")

    counts, _ = compare_list_vs_detail(items, fetch)
    assert counts == {"matched": 0, "mismatched": 1, "unreadable": 0}


# ── unreadable endpoint -> fail closed ────────────────────────────────────

def test_detail_endpoint_raising_is_unreadable():
    items = [_list_item("wr-1")]

    def fetch(request_id):
        raise ConnectionError("detail endpoint down")

    counts, findings = compare_list_vs_detail(items, fetch)
    assert counts == {"matched": 0, "mismatched": 0, "unreadable": 1}
    assert findings[0]["class"] == "unreadable"
    assert "detail endpoint down" in findings[0]["error"]
    with pytest.raises(AssertionError):
        assert_parity(counts, findings)


def test_none_detail_is_unreadable():
    items = [_list_item("wr-1")]

    def fetch(request_id):
        return None

    counts, findings = compare_list_vs_detail(items, fetch)
    assert counts == {"matched": 0, "mismatched": 0, "unreadable": 1}
    assert findings[0]["class"] == "unreadable"
    with pytest.raises(AssertionError):
        assert_parity(counts, findings)


# ── mixed window: counts split, not ratioed ───────────────────────────────

def test_mixed_window_counts_split_not_ratioed():
    items = [_list_item("wr-1"), _list_item("wr-2"), _list_item("wr-3")]

    def fetch(request_id):
        if request_id == "wr-2":
            raise RuntimeError("connection reset")
        if request_id == "wr-3":
            return _detail("wr-3", title="Something else")
        return _detail(request_id)

    counts, findings = compare_list_vs_detail(items, fetch)
    assert counts == {"matched": 1, "mismatched": 1, "unreadable": 1}
    assert sum(counts.values()) == len(items)
    classes = {f["class"] for f in findings}
    assert classes == {"mismatch", "unreadable"}
    with pytest.raises(AssertionError):
        assert_parity(counts, findings)


def test_empty_list_is_not_a_pass():
    counts, findings = compare_list_vs_detail([], lambda rid: _detail(rid))
    assert counts == {"matched": 0, "mismatched": 0, "unreadable": 0}
    with pytest.raises(AssertionError):
        assert_parity(counts, findings)
