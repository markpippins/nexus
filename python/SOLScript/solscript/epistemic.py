"""The open epistemic-standing framing vocabulary.

This module is deliberately an unpinned helper: callers opt into the frame
dimension instead of changing the interpreter's default vocabulary.
"""

from __future__ import annotations

from typing import Iterable, Optional
from uuid import UUID, uuid5

from .models import FrameDimension, FrameDimensionValue

EPISTEMIC_STANDING_DIMENSION_NAME = "epistemic_standing"
EPISTEMIC_STANDING_VALUES = (
    "asserted", "inferred", "contested", "speculative", "retracted",
)
_NAMESPACE = UUID("441868c9-966e-5eb6-82e1-85ed03d6bd81")
EPISTEMIC_STANDING_DIMENSION_ID = str(uuid5(_NAMESPACE, "dimension"))


def epistemic_standing_value_id(standing: str) -> str:
    """Return the stable id for one standing value."""
    if standing not in EPISTEMIC_STANDING_VALUES:
        raise ValueError(f"unknown epistemic standing: {standing!r}")
    return str(uuid5(_NAMESPACE, f"value:{standing}"))


def register_epistemic_standing_dimension(
    interp,
    *,
    required_semantic_type_ids: Iterable[str] = (),
) -> FrameDimension:
    """Register the dimension, values, and optional E8.4 type requirements.

    Registration is idempotent by deterministic ids and dimension name. An
    existing dimension with the same name is reused, which lets applications
    compose this helper with database-loaded vocabularies.
    """
    dimension = interp.get_frame_dimension_by_name(EPISTEMIC_STANDING_DIMENSION_NAME)
    if dimension is None:
        dimension = FrameDimension(
            id=EPISTEMIC_STANDING_DIMENSION_ID,
            name=EPISTEMIC_STANDING_DIMENSION_NAME,
            description="Open epistemic standing of a proposition.",
            value_kind="governed_reference",
        )
        interp.add_frame_dimension(dimension)

    for standing in EPISTEMIC_STANDING_VALUES:
        value_id = epistemic_standing_value_id(standing)
        if value_id not in interp.frame_dimension_values:
            interp.add_frame_dimension_value(FrameDimensionValue(
                id=value_id,
                dimension_id=dimension.id,
                value=standing,
                description=f"Epistemic standing: {standing}.",
            ))

    for semantic_type_id in required_semantic_type_ids:
        interp.register_semantic_type_required_dimension(
            str(semantic_type_id), dimension.id
        )
    return dimension


def project_standing_to_v158_assertion(standing: str) -> Optional[str]:
    """Project compatible standing values to the v158 assertion vocabulary."""
    mapping = {
        "asserted": "asserted",
        "inferred": "inferred",
        "speculative": "inferred",
        "contested": "disputed",
        "retracted": None,
    }
    if standing not in mapping:
        raise ValueError(f"unknown epistemic standing: {standing!r}")
    return mapping[standing]
