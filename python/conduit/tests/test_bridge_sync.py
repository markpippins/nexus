"""Hermetic tests for the conduit bridge delta mapping."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# bridge.sync creates a module-level Syncer (reads the DSN only; no connection).
os.environ.setdefault("CONDUIT_PG_DSN", "postgres://unused")

from bridge.sync import _conduit_receipt_to_kernel_receipt, _parse_string_list


def test_parse_string_list_handles_legacy_shapes():
    assert _parse_string_list(None) == []
    assert _parse_string_list("") == []
    assert _parse_string_list("8261645") == ["8261645"]
    assert _parse_string_list("8261667,8261668") == ["8261667", "8261668"]
    assert _parse_string_list('["0001", "0002"]') == ["0001", "0002"]
    assert _parse_string_list('"single"') == ["single"]
    assert _parse_string_list("not-json,plain") == ["not-json", "plain"]
    assert _parse_string_list(77) == ["77"]


def test_receipt_mapping_normalizes_scalar_plan_fields():
    receipt = {
        "id": "rec-1",
        "plan_id": "8261652",
        "type": "PLAN_CREATE",
        "agent_role": "engineer",
        "metadata_json": "null",
    }
    mapped = _conduit_receipt_to_kernel_receipt(
        receipt,
        {"dependencies": "8261645", "files_affected": "a/b,c/d"},
    )
    assert mapped["dependencies"] == ["8261645"]
    assert mapped["files_affected"] == ["a/b", "c/d"]
    assert mapped["metadata"] == {"receipt_type": "PLAN_CREATE"}
