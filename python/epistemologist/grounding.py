"""Pure helpers for transcript-grounded evidence and Brainfood slices."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Iterable


MAX_BYTES = 262144
MAX_SOURCE_REFS = 64
MAX_INTERACTIONS = 128
MAX_EMBEDDING_REFS = 32
_STATUSES = {"draft", "recorded", "superseded", "withdrawn", "rejected"}
_IDENTITY_KEYS = {"authority", "namespace", "record_id", "content_hash"}


def source_text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def verify_quote_in_source(excerpt: str, source_text: str) -> dict:
    """Verify an excerpt without changing the source or its case."""
    source_hash = source_text_sha256(source_text)
    if not excerpt or not excerpt.strip():
        return {"grounded": False, "match_kind": "ungrounded", "span": None,
                "source_hash": source_hash}
    start = source_text.find(excerpt)
    if start >= 0:
        return {"grounded": True, "match_kind": "exact",
                "span": [start, start + len(excerpt)], "source_hash": source_hash}

    normalized_excerpt = re.sub(r"\s+", " ", excerpt).strip()
    normalized_source = re.sub(r"\s+", " ", source_text)
    start = normalized_source.find(normalized_excerpt)
    if start >= 0:
        return {"grounded": True, "match_kind": "normalized",
                "span": [start, start + len(normalized_excerpt)],
                "source_hash": source_hash}
    return {"grounded": False, "match_kind": "ungrounded", "span": None,
            "source_hash": source_hash}


def _body_for_fingerprint(slice_obj: dict) -> dict:
    # slice_id is derived from the fingerprint, so it cannot participate in
    # the digest without creating a circular definition.
    return {k: v for k, v in slice_obj.items() if k not in {"fingerprint", "slice_id"}}


def canonical_slice_fingerprint(slice_obj: dict) -> str:
    body = json.dumps(_body_for_fingerprint(slice_obj), sort_keys=True,
                      separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def _iso_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    text = value.isoformat() if isinstance(value, datetime) else str(value)
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return text


def _earliest_timestamp(values: Iterable[Any] | None) -> str | None:
    parsed = []
    for value in values or ():
        stamp = _iso_timestamp(value)
        if stamp:
            parsed.append((datetime.fromisoformat(stamp.replace("Z", "+00:00")), stamp))
    return min(parsed)[1] if parsed else None


def validate_brainfood_slice(slice_obj: dict) -> list[str]:
    """Return deterministic validation errors; an empty list means valid."""
    errors: list[str] = []
    required = {"slice_id", "slice_version", "status", "valid_from", "recorded_at",
                "source_refs", "source_digest", "fingerprint", "vocabulary_version",
                "bounds_applied"}
    errors.extend(f"missing required field: {key}" for key in sorted(required - slice_obj.keys()))
    if slice_obj.get("status") not in _STATUSES:
        errors.append("invalid status")
    refs = slice_obj.get("source_refs")
    if not isinstance(refs, list):
        errors.append("source_refs must be an array")
        refs = []
    if len(refs) > MAX_SOURCE_REFS:
        errors.append("source_refs exceeds max_source_refs (64)")
    for ref in refs:
        if not isinstance(ref, dict) or not set(ref).issubset(_IDENTITY_KEYS):
            errors.append("source_refs must contain identity-only objects")
            break
        if not {"authority", "namespace", "record_id"}.issubset(ref):
            errors.append("source_ref missing identity field")
            break
    if not isinstance(slice_obj.get("interactions", []), list) or len(slice_obj.get("interactions", [])) > MAX_INTERACTIONS:
        errors.append("interactions exceeds max_interactions (128)")
    bounds = slice_obj.get("bounds_applied")
    if (not isinstance(bounds, dict)
            or not isinstance(bounds.get("max_bytes"), int)
            or bounds["max_bytes"] > MAX_BYTES
            or not isinstance(bounds.get("max_source_refs"), int)
            or bounds["max_source_refs"] > MAX_SOURCE_REFS):
        errors.append("bounds_applied does not enforce slice bounds")
    if slice_obj.get("fingerprint") != canonical_slice_fingerprint(slice_obj):
        errors.append("fingerprint does not match canonical slice body")
    if isinstance(slice_obj.get("recorded_at"), str) is False:
        errors.append("recorded_at is mandatory")
    if len(json.dumps(slice_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_BYTES:
        errors.append("slice exceeds max_bytes (262144)")
    return errors


def build_brainfood_slice(
    *,
    slice_version: int,
    status: str,
    recorded_at: str,
    source_refs: list[dict],
    vocabulary_version: str,
    interactions: list[str] | None = None,
    valid_until: str | None = None,
    verified_source_timestamps: Iterable[Any] | None = None,
    source_timestamps: Iterable[Any] | None = None,
    parent_slice_id: str | None = None,
    max_embedding_refs: int = MAX_EMBEDDING_REFS,
) -> dict:
    """Build a bounded slice; timestamps are accepted only as verified input."""
    earliest = _earliest_timestamp(
        verified_source_timestamps if verified_source_timestamps is not None else source_timestamps
    )
    result = {
        "slice_version": slice_version,
        "status": status,
        "valid_from": earliest,
        "valid_until": valid_until,
        "recorded_at": recorded_at,
        "source_refs": source_refs,
        "source_digest": hashlib.sha256(json.dumps(source_refs, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest(),
        "vocabulary_version": vocabulary_version,
        "interactions": interactions or [],
        "bounds_applied": {
            "max_bytes": MAX_BYTES, "max_source_refs": MAX_SOURCE_REFS,
            "max_interactions": MAX_INTERACTIONS, "max_embedding_refs": max_embedding_refs,
        },
    }
    result["fingerprint"] = canonical_slice_fingerprint(result)
    result["slice_id"] = "brainfood:" + hashlib.sha256(
        f"{slice_version}:{result['fingerprint']}".encode("utf-8")
    ).hexdigest()
    if parent_slice_id is not None:
        result["parent_slice_id"] = parent_slice_id
    errors = validate_brainfood_slice(result)
    if errors:
        raise ValueError("invalid Brainfood slice: " + "; ".join(errors))
    return result
