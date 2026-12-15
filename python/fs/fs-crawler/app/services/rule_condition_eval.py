"""Pure condition evaluation for the fs-crawler rules engine.

The rules engine itself imports motor, structlog and the pydantic models, so it
cannot be imported without the full web stack. The actual decision logic —
"compare this value with this operator" and "pull this target out of the file
metadata" — is plain dict/string work, so it lives here with stdlib imports
only. ``RulesEngine`` keeps thin wrappers, and the guard suite can test this
module with no database, no motor and no pydantic.

Keys are the string values of ``ComparisonOperator`` / ``ConditionTarget`` in
``models.rules_models``. Callers pass ``enum_member.value``.
"""

from __future__ import annotations

import operator as _operator
import re
from typing import Any, Callable, Dict, Optional

# ── Comparison operators ────────────────────────────────────────────────────

_COMPARATORS: Dict[str, Callable[[Any, Any], bool]] = {
    "equals": _operator.eq,
    "not_equals": _operator.ne,
    "greater_than": _operator.gt,
    "less_than": _operator.lt,
    "greater_equal": _operator.ge,
    "less_equal": _operator.le,
    # The text operators stringify both sides, exactly like the previous
    # inline implementation did (so an int 320 expected value still matches
    # "320" inside a codec string).
    "contains": lambda actual, expected: str(expected) in str(actual),
    "not_contains": lambda actual, expected: str(expected) not in str(actual),
    "starts_with": lambda actual, expected: str(actual).startswith(str(expected)),
    "ends_with": lambda actual, expected: str(actual).endswith(str(expected)),
    # Membership keeps the previous semantics: the expected value must be a
    # container, and a TypeError for a non-container propagates to the caller.
    "in_list": lambda actual, expected: actual in expected,
    "not_in_list": lambda actual, expected: actual not in expected,
    "regex_match": lambda actual, expected: bool(re.search(str(expected), str(actual))),
}


def compare(operator: str, actual: Any, expected: Any) -> bool:
    """Apply one comparison operator. Unknown operators are not a match.

    Type errors (for example ``in_list`` against a non-container) are left to
    propagate: the rules engine catches them, logs, and treats them as False.
    """
    comparator = _COMPARATORS.get(operator)
    if comparator is None:
        return False
    return comparator(actual, expected)


def fold_case(actual: Any, expected: Any, case_sensitive: bool) -> tuple:
    """Lowercase both sides only when both are strings and case matters not."""
    if isinstance(actual, str) and isinstance(expected, str) and not case_sensitive:
        return actual.lower(), expected.lower()
    return actual, expected


# ── Target extraction ───────────────────────────────────────────────────────

# Targets read straight off the file metadata document.
_FILE_FIELDS: Dict[str, str] = {
    "file_path": "absolute_path",
    "file_name": "filename",
    "file_size": "file_size",
    "file_extension": "file_extension",
    "quality_score": "quality_score",
    "path_type": "path_type",
}

# Audio targets live under the nested "metadata" document.
_METADATA_FIELDS = frozenset(
    {
        "bitrate",
        "sample_rate",
        "codec",
        "duration",
        "title",
        "artist",
        "album",
        "genre",
        "year",
    }
)


def extract_value(
    target: str,
    file_metadata: Dict[str, Any],
    duplicate_group: Optional[Dict[str, Any]] = None,
) -> Any:
    """Return the value a condition targets, or None when it is absent."""
    if target in _FILE_FIELDS:
        return file_metadata.get(_FILE_FIELDS[target])

    if target in _METADATA_FIELDS:
        metadata = file_metadata.get("metadata") or {}
        return metadata.get(target)

    if target == "duplicate_count":
        if duplicate_group:
            return duplicate_group.get("file_count", 1)
        return 1

    if target == "is_best_quality":
        return file_metadata.get("is_best_quality", False)

    if target == "quality_rank":
        return _quality_rank(file_metadata, duplicate_group)

    return None


def _quality_rank(
    file_metadata: Dict[str, Any], duplicate_group: Optional[Dict[str, Any]]
) -> int:
    """1-based position of this file in its duplicate group by quality score."""
    if not duplicate_group:
        return 1

    files = duplicate_group.get("files", [])
    ordered = sorted(files, key=lambda entry: entry.get("quality_score", 0), reverse=True)
    file_id = str(file_metadata.get("_id"))
    for index, candidate in enumerate(ordered):
        if candidate.get("file_id") == file_id:
            return index + 1
    return 1
