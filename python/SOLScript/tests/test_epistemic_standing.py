from solscript import Disposition, Entity, Proposition, PropositionFrameValue, ResolutionInterpreter
from solscript.epistemic import (
    EPISTEMIC_STANDING_DIMENSION_NAME,
    EPISTEMIC_STANDING_VALUES,
    project_standing_to_v158_assertion,
    register_epistemic_standing_dimension,
)


def _fixture(required=True):
    interp = ResolutionInterpreter()
    entity = Entity(id="entity", concept_id="concept", attributes={})
    interp.add_entity(entity)
    semantic_type = "semantic-type"
    dim = register_epistemic_standing_dimension(
        interp, required_semantic_type_ids=(semantic_type,) if required else ()
    )
    prop = Proposition(
        id="proposition", title="standing", description=None,
        asset_concept_id="concept", subject_entity_id=entity.id,
        disposition=Disposition.PENDING, semantic_type_id=semantic_type if required else None,
    )
    interp.add_proposition(prop)
    value = interp.frame_dimension_values[
        next(i for i, v in interp.frame_dimension_values.items() if v.value == "asserted")
    ]
    interp.add_proposition_frame_value(PropositionFrameValue(
        id="frame", proposition_id=prop.id, dimension_id=dim.id,
        reference_value_id=value.id,
    ))
    return interp, prop


def test_registration_is_idempotent_and_has_five_values():
    interp = ResolutionInterpreter()
    first = register_epistemic_standing_dimension(interp)
    second = register_epistemic_standing_dimension(interp)
    assert first is second
    assert first.name == EPISTEMIC_STANDING_DIMENSION_NAME
    assert {v.value for v in interp.frame_dimension_values.values()} == set(EPISTEMIC_STANDING_VALUES)


def test_e84_context_required_unframed_mismatch_and_scoped():
    interp, prop = _fixture()
    assert interp.evaluate_proposition(prop)[2] == "context_required"
    prop.frame_values.clear()
    assert interp.evaluate_proposition(prop)[2] == "unframed_required"
    interp, prop = _fixture()
    assert interp.evaluate_proposition(prop, {EPISTEMIC_STANDING_DIMENSION_NAME: "retracted"})[2] == "context_mismatch"
    assert interp.evaluate_proposition(prop, {EPISTEMIC_STANDING_DIMENSION_NAME: "asserted"})[2] == "scoped"


def test_zero_requirements_remain_not_scoped():
    interp, prop = _fixture(required=False)
    assert interp.evaluate_proposition(prop)[2] == "not_scoped"


def test_projection_and_unknown_values():
    assert project_standing_to_v158_assertion("asserted") == "asserted"
    assert project_standing_to_v158_assertion("inferred") == "inferred"
    assert project_standing_to_v158_assertion("speculative") == "inferred"
    assert project_standing_to_v158_assertion("contested") == "disputed"
    assert project_standing_to_v158_assertion("retracted") is None
    try:
        project_standing_to_v158_assertion("unknown")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown standing must fail closed")
