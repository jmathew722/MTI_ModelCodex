from __future__ import annotations

import random

import pytest

from pipeline.resolver import (
    AmbiguousValueError,
    ConservativePolicy,
    MissingCandidateError,
    MissingOuterProfileError,
    candidate_values,
    resolve_candidate,
    resolve_part,
    resolve_pipeline,
)
from pipeline.schema import (
    AssumptionBasis,
    BoundingBox,
    BuildStage,
    DrawingExtraction,
    DrawingView,
    Edge,
    EndCondition,
    Feature,
    FeatureSize,
    NotchSpec,
    NumericObservation,
    Point2D,
    Profile2D,
    ResolutionConfidence,
    SlotSpec,
)
from pipeline.sequencer import SequencingInvariantError, make_build_plan, sequence_features


def _base(feature_id: str = "BASE") -> Feature:
    return Feature(
        feature_id=feature_id,
        feature_type="base_profile",
        profile=Profile2D(
            closed=True,
            points=[Point2D(x=0, y=0), Point2D(x=10, y=0), Point2D(x=10, y=5)],
        ),
        size=FeatureSize(
            width=NumericObservation(value=10),
            height=NumericObservation(value=5),
            thickness=NumericObservation(value=0.5),
        ),
    )


def test_resolution_ladder_precedence_and_candidate_only_commitment() -> None:
    observation = NumericObservation(value=4, possible_values=[5, 6], confidence=0.9)

    spec = resolve_candidate(
        observation,
        spec_values=[6],
        arithmetic_expected=[5],
        geometrically_valid=lambda value: value == 4,
    )
    assert spec.selected_candidate == 6
    assert spec.assumption_basis is AssumptionBasis.SPEC_DRIVEN
    assert spec.confidence is ResolutionConfidence.HIGH

    arithmetic = resolve_candidate(observation, arithmetic_expected=5)
    assert arithmetic.selected_candidate == 5
    assert arithmetic.assumption_basis is AssumptionBasis.ARITHMETIC_CHAIN

    geometric = resolve_candidate(observation, geometrically_valid=lambda value: value == 4)
    assert geometric.selected_candidate == 4
    assert geometric.assumption_basis is AssumptionBasis.GEOMETRIC_VALIDITY

    conservative = resolve_candidate([6, 4, 5])
    assert conservative.selected_candidate == 4
    assert conservative.assumption_basis is AssumptionBasis.CONSERVATIVE_GEOMETRY

    last_resort = resolve_candidate(
        observation,
        conservative_policy=ConservativePolicy.NONE,
    )
    assert last_resort.selected_candidate == 4
    assert last_resort.assumption_basis is AssumptionBasis.LAST_RESORT_CANDIDATE
    assert last_resort.confidence is ResolutionConfidence.CRITICAL
    assert last_resort.needs_human_input is True

    # An arithmetic result that is not in the pool may not be committed.
    not_synthesized = resolve_candidate([4, 6], arithmetic_expected=5)
    assert not_synthesized.selected_candidate in {4, 6}
    assert not_synthesized.resolved_value != 5


def test_resolution_rejects_missing_candidates_and_review_only_ambiguity() -> None:
    with pytest.raises(MissingCandidateError):
        resolve_candidate(NumericObservation())
    with pytest.raises(AmbiguousValueError):
        resolve_candidate([1, 2], commit_mode=False)


def test_unit_normalization_is_auditable_and_disputes_force_critical() -> None:
    observation = NumericObservation(value=25.4, possible_values=[50.8], units="mm")
    assert candidate_values(observation) == (1.0, 2.0)
    resolved = resolve_candidate(observation, spec_values=2.0, disputed=True)
    assert resolved.selected_candidate == 50.8
    assert resolved.resolved_value == 2.0
    assert resolved.source_units.value == "mm"
    assert resolved.model_units.value == "in"
    assert resolved.confidence is ResolutionConfidence.CRITICAL
    assert resolved.needs_human_input is True


def test_no_closed_outer_profile_is_the_part_level_hard_failure() -> None:
    extraction = DrawingExtraction(
        part_id="OPEN",
        features=[
            Feature(
                feature_id="BASE",
                feature_type="base_profile",
                profile=Profile2D(closed=False),
            )
        ],
    )
    with pytest.raises(MissingOuterProfileError):
        resolve_part(extraction)


def test_resolve_and_sequence_are_stable_and_notch_uses_canonical_anchor() -> None:
    features = [
        Feature(
            feature_id="F2",
            feature_type="boss",
            size=FeatureSize(depth=NumericObservation(value=1)),
        ),
        Feature(
            feature_id="F10",
            feature_type="boss",
            size=FeatureSize(depth=NumericObservation(value=1)),
        ),
        Feature(
            feature_id="N-TOP",
            feature_type="notch",
            notch=NotchSpec(
                edge=Edge.TOP,
                offset=NumericObservation(value=2),
                span=NumericObservation(value=3),
                depth=NumericObservation(value=1),
            ),
        ),
        Feature(feature_id="META", feature_type="unknown"),
        _base(),
    ]
    first = resolve_pipeline(DrawingExtraction(part_id="P", features=features))
    shuffled = list(features)
    random.Random(42).shuffle(shuffled)
    second = resolve_pipeline(DrawingExtraction(part_id="P", features=shuffled))

    assert [step.feature_id for step in first.build_plan.build_order] == [
        "BASE",
        "F10",
        "F2",
        "N-TOP",
        "META",
    ]
    assert first.build_plan.deterministic_hash == second.build_plan.deterministic_hash
    notch = next(step for step in first.build_plan.build_order if step.feature_id == "N-TOP")
    assert notch.stage is BuildStage.PROFILE_CUTS
    assert notch.end_condition is EndCondition.THRU_ALL
    assert notch.placement == {
        "edge": "top",
        "x_min": 2.0,
        "y_min": 4.0,
        "x_max": 5.0,
        "y_max": 5.0,
    }
    metadata = first.build_plan.build_order[-1]
    assert metadata.stage is BuildStage.NON_GEOMETRIC
    assert metadata.needs_human_input is True


def test_slot_type_is_preserved_for_downstream_geometry_gates() -> None:
    extraction = DrawingExtraction(
        part_id="SLOT_KIND",
        features=[
            _base(),
            Feature(
                feature_id="SLOT_ARC",
                feature_type="slot",
                slot=SlotSpec(
                    slot_type="arc",
                    length=NumericObservation(value=1.0),
                    width=NumericObservation(value=0.25),
                ),
            ),
        ],
    )

    plan = resolve_pipeline(extraction).build_plan
    slot = next(step for step in plan.build_order if step.feature_id == "SLOT_ARC")

    assert slot.key_values["slot.slot_type"] == "arc"


def test_noninch_profile_coordinates_are_gated_when_units_are_ambiguous() -> None:
    base = Feature(
        feature_id="BASE_MM",
        feature_type="base_profile",
        profile=Profile2D(
            closed=True,
            points=[Point2D(x=0, y=0), Point2D(x=254, y=0), Point2D(x=254, y=127)],
        ),
        size=FeatureSize(
            width=NumericObservation(value=254, units="mm"),
            height=NumericObservation(value=127, units="mm"),
            thickness=NumericObservation(value=12.7, units="mm"),
        ),
    )
    resolved = resolve_part(DrawingExtraction(part_id="PROFILE_MM", features=[base]))

    with pytest.raises(SequencingInvariantError, match="profile normalization is ambiguous"):
        make_build_plan(resolved)


def test_duplicate_feature_ids_and_backward_dependencies_are_rejected() -> None:
    with pytest.raises(SequencingInvariantError, match="duplicate feature id"):
        sequence_features([_base("F"), _base("f")])

    child = Feature(
        feature_id="A-CHILD",
        feature_type="boss",
        parent_feature_id="Z-PARENT",
        size=FeatureSize(depth=NumericObservation(value=1)),
    )
    parent = Feature(
        feature_id="Z-PARENT",
        feature_type="boss",
        size=FeatureSize(depth=NumericObservation(value=1)),
    )
    resolved = resolve_part(DrawingExtraction(part_id="P", features=[_base(), child, parent]))
    with pytest.raises(SequencingInvariantError, match="after"):
        make_build_plan(resolved)


def test_missing_required_orthographic_views_are_explicit_critical_flags() -> None:
    missing = resolve_part(DrawingExtraction(part_id="P", features=[_base()]))
    assert "required front orthographic view was not extracted" in missing.critical_flags
    assert "a second non-context orthographic/section view is required" in missing.critical_flags

    box = BoundingBox(x_min=0, y_min=0, x_max=1, y_max=1)
    complete = resolve_part(
        DrawingExtraction(
            part_id="P",
            views=[
                DrawingView(view_id="front", view_type="front", bounding_box=box),
                DrawingView(view_id="side", view_type="side", bounding_box=box),
            ],
            features=[_base()],
        )
    )
    assert not any("orthographic" in item for item in complete.critical_flags)
