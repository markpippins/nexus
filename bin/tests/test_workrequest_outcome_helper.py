#!/usr/bin/env python3
"""Unit tests for bin/workrequest-outcome.py evidence-key mapping.

These tests are hermetic: they do not touch PostgreSQL or the live nebula-srv.
They pin the camelCase-to-snake_case evidence contract handed to the atomic
outcome/follow-up route, including the URL keys the follow-up context copies
into live_urls.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HELPER = Path(__file__).resolve().parents[1] / "workrequest-outcome.py"


def load_helper():
    spec = importlib.util.spec_from_file_location(
        "workrequest_outcome_under_test", HELPER
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_normalize_evidence_keys_maps_camel_case_and_aliases_recursively():
    helper = load_helper()
    evidence = {
        "listStatusCode": 200,
        "detailStatusCode": 200,
        "listUrl": "http://localhost:3101/api/work-requests?limit=100&offset=0",
        "detailUrl": "http://localhost:3101/api/work-requests/468aa85c",
        "fieldsCompared": ["id", "title", "description", "business_status"],
        "targetRequestId": "468aa85c",
        "matched": 4,
        "mismatched": 0,
        "unreadable": 0,
        "nested": [{"listStatusCode": 201, "detailUrl": "http://nested.test/detail"}],
    }

    normalized = helper.normalize_evidence_keys(evidence)

    assert normalized == {
        "list_status": 200,
        "detail_status": 200,
        "list_url": "http://localhost:3101/api/work-requests?limit=100&offset=0",
        "detail_url": "http://localhost:3101/api/work-requests/468aa85c",
        "compared_fields": ["id", "title", "description", "business_status"],
        "target_work_request_id": "468aa85c",
        "matched": 4,
        "mismatched": 0,
        "unreadable": 0,
        "nested": [{"list_status": 201, "detail_url": "http://nested.test/detail"}],
    }
    assert "listStatusCode" not in normalized
    assert "listUrl" not in normalized


def test_main_normalizes_evidence_and_posts_suggested_role(monkeypatch):
    helper = load_helper()
    captured = {}

    def fake_post(url, payload, timeout):
        captured.update(url=url, payload=payload, timeout=timeout)
        return 201, {"outcome_id": "outcome-1", "followup_id": "followup-1"}

    monkeypatch.setattr(helper, "_post_json", fake_post)
    rc = helper.main([
        "--request-id", "request-1",
        "--claim-id", "claim-1",
        "--outcome-type", "completed",
        "--summary", "Parity check completed.",
        "--job-id", "job-1",
        "--role", "devops",
        "--suggested-role", "builder",
        "--evidence-json", json.dumps({
            "listStatusCode": 200,
            "detailStatusCode": 200,
            "listUrl": "http://localhost:3101/api/work-requests?limit=100&offset=0",
            "detailUrl": "http://localhost:3101/api/work-requests/468aa85c",
            "matched": 4,
            "mismatched": 0,
            "unreadable": 0,
        }),
    ])

    assert rc == 0
    assert captured["url"].endswith("/api/work-requests/request-1/outcome")
    payload = captured["payload"]
    assert payload["suggested_role"] == "builder"
    assert payload["harness_job_id"] == "job-1"
    assert payload["evidence"] == {
        "list_status": 200,
        "detail_status": 200,
        "list_url": "http://localhost:3101/api/work-requests?limit=100&offset=0",
        "detail_url": "http://localhost:3101/api/work-requests/468aa85c",
        "matched": 4,
        "mismatched": 0,
        "unreadable": 0,
    }
    assert "listStatusCode" not in payload["evidence"]
