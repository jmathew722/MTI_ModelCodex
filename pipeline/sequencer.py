"""Deterministic seven-stage build sequencing for S3.

Reference geometry is an explicit stage-0 preamble.  The seven executable
stages then follow the architecture exactly: base, bosses, profile cuts, holes,
patterns, finishing, and non-geometric records.  Nothing is silently dropped.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from typing import Any, TypeVar

from pydantic import BaseModel

from .coordinates import Envelope2D, resolve_notch_anchor
from .schema import (
    BuildPlan,
    BuildStage,
    BuildStep,
    Disposition,
    EndCondition,
    Feature,
    FeatureType,
    HoleKind,
    PatternKind,
    ResolutionResult,
    ResolvedFeature,
    Units,
)


class SequencingInvariantError(ValueError):
    """Raised when input metadata contradicts the fixed build order."""


_STAGE_BY_FEATURE_TYPE: dict[FeatureType, BuildStage] = {
    FeatureType.REFERENCE_GEOMETRY: BuildStage.REFERENCE_GEOMETRY,
    FeatureType.DATUM: BuildStage.REFERENCE_GEOMETRY,
    FeatureType.BASE_PROFILE: BuildStage.BASE_SOLID,
    FeatureType.BOSS: BuildStage.BOSSES,
    FeatureType.CUT: BuildStage.PROFILE_CUTS,
    FeatureType.SLOT: BuildStage.PROFILE_CUTS,
    FeatureType.NOTCH: BuildStage.PROFILE_CUTS,
    FeatureType.HOLE: BuildStage.HOLES,
    FeatureType.THREAD: BuildStage.HOLES,
    FeatureType.PATTERN: BuildStage.PATTERNS,
    FeatureType.CHAMFER: BuildStage.FINISHING,
    FeatureType.FILLET: BuildStage.FINISHING,
    FeatureType.NON_GEOMETRIC: BuildStage.NON_GEOMETRIC,
    FeatureType.UNKNOWN: BuildStage.NON_GEOMETRIC,
}


def _feature_type(
    value: Feature | ResolvedFeature | FeatureType | str | Mapping[str, Any],
) -> FeatureType:
    if isinstance(value, FeatureType):
        return value
    if isinstance(value, str):
        return FeatureType(value)
    if isinstance(value, Mapping):
        raw = value.get("feature_type", value.get("type"))
        if raw is None:
            raise SequencingInvariantError("feature dictionary has no feature_type")
        return FeatureType(raw)
    return value.feature_type


def stage_for(
    feature: Feature | ResolvedFeature | FeatureType | str | Mapping[str, Any],
) -> BuildStage:
    """Map a feature explicitly; no substring or name heuristics are used."""

    feature_type = _feature_type(feature)
    try:
        return _STAGE_BY_FEATURE_TYPE[feature_type]
    except KeyError as exc:  # defensive if the enum grows without a mapping
        raise SequencingInvariantError(f"feature type {feature_type.value!r} has no stage") from exc


TFeature = TypeVar("TFeature", Feature, ResolvedFeature)


def sequence_features(features: Iterable[TFeature]) -> tuple[TFeature, ...]:
    """Return byte-stable stage/ASCII-id order independent of caller order."""

    records = list(features)
    folded_ids: set[str] = set()
    for feature in records:
        folded = feature.feature_id.casefold()
        if folded in folded_ids:
            raise SequencingInvariantError(
                f"duplicate feature id is unsafe on Windows: {feature.feature_id}"
            )
        folded_ids.add(folded)
    return tuple(sorted(records, key=lambda feature: (int(stage_for(feature)), feature.feature_id)))


def _operation(feature: ResolvedFeature) -> str:
    if feature.disposition is Disposition.PHANTOM_RECLASSIFIED:
        return "record_phantom_reclassification"
    if feature.disposition is Disposition.EXCLUDED_INCOMPLETE:
        return "record_incomplete_feature"

    original = feature.original_feature
    feature_type = feature.feature_type
    if feature_type is FeatureType.REFERENCE_GEOMETRY:
        return "create_reference_geometry"
    if feature_type is FeatureType.DATUM:
        return "create_datum"
    if feature_type is FeatureType.BASE_PROFILE:
        return "extrude_base_solid"
    if feature_type is FeatureType.BOSS:
        return "extrude_boss"
    if feature_type is FeatureType.CUT:
        return "cut_profile"
    if feature_type is FeatureType.SLOT:
        return "cut_slot"
    if feature_type is FeatureType.NOTCH:
        return "cut_edge_notch"
    if feature_type is FeatureType.HOLE:
        kind = (
            original.hole.kind
            if original is not None and original.hole is not None
            else HoleKind.PLAIN
        )
        return {
            HoleKind.PLAIN: "cut_hole_plain",
            HoleKind.COUNTERBORE: "cut_hole_counterbore",
            HoleKind.COUNTERSINK: "cut_hole_countersink",
            HoleKind.TAPPED: "cut_hole_tapped",
            HoleKind.SPOTFACE: "cut_hole_spotface",
            HoleKind.UNKNOWN: "cut_hole_plain_flagged",
        }[kind]
    if feature_type is FeatureType.THREAD:
        return "apply_thread"
    if feature_type is FeatureType.PATTERN:
        kind = (
            original.pattern.kind
            if original is not None and original.pattern is not None
            else PatternKind.UNKNOWN
        )
        return {
            PatternKind.LINEAR: "create_linear_pattern",
            PatternKind.CIRCULAR: "create_circular_pattern",
            PatternKind.MIRROR: "create_mirror_pattern",
            PatternKind.SKETCH: "create_sketch_pattern",
            PatternKind.UNKNOWN: "create_pattern_flagged",
        }[kind]
    if feature_type is FeatureType.CHAMFER:
        return "apply_chamfer"
    if feature_type is FeatureType.FILLET:
        return "apply_fillet"
    return "record_non_geometric"


def _end_condition(feature: ResolvedFeature) -> EndCondition | None:
    original = feature.original_feature
    if original is None:
        return None
    # ``notch.depth`` is the in-plane penetration measured from an edge.  It
    # must never be reinterpreted downstream as a Z cut depth.
    if feature.feature_type is FeatureType.NOTCH:
        return EndCondition.THRU_ALL
    if original.hole is not None:
        if original.hole.end_condition is not EndCondition.UNKNOWN:
            return original.hole.end_condition
        if original.hole.thru is True:
            return EndCondition.THRU_ALL
        if original.hole.thru is False and original.hole.depth is not None:
            return EndCondition.BLIND
        return original.hole.end_condition
    if original.slot is not None:
        if original.slot.end_condition is EndCondition.UNKNOWN and original.slot.depth is not None:
            return EndCondition.BLIND
        return original.slot.end_condition
    return None


def _dependencies(feature: ResolvedFeature) -> list[str]:
    result: list[str] = []
    if feature.parent_feature_id:
        result.append(feature.parent_feature_id)
    original = feature.original_feature
    if original is not None and original.pattern is not None:
        result.extend(original.pattern.seed_feature_ids)
    return sorted(set(result))


def _profile_payload(feature: ResolvedFeature) -> dict[str, Any] | None:
    original = feature.original_feature
    if original is None or original.profile is None:
        return None
    profile = original.profile
    has_coordinate_geometry = bool(profile.points or profile.arcs)
    noninch_sources = sorted(
        path
        for path, value in feature.parameters.items()
        if value.source_units in {Units.MILLIMETER, Units.CENTIMETER, Units.METER}
    )
    if has_coordinate_geometry and noninch_sources:
        # Profile2D points/arcs intentionally have no coordinate-units field.
        # Associated scalar dimensions cannot prove the coordinate units, so
        # converting the vertices would be an unsafe inference.
        raise SequencingInvariantError(
            f"feature {feature.feature_id} has profile coordinates without a schema-defined "
            "units field and non-inch source dimensions "
            f"({', '.join(noninch_sources)}); profile normalization is ambiguous"
        )
    return profile.model_dump(mode="json")


def _step_payload(
    feature: ResolvedFeature,
    resolution: ResolutionResult,
) -> tuple[dict[str, Any], dict[str, Any], Disposition]:
    key_values: dict[str, Any] = {
        path: resolved.resolved_value
        for path, resolved in sorted(feature.parameters.items())
        if not path.startswith("placement.")
    }
    placement: dict[str, Any] = {}
    if feature.placement is not None:
        for axis in ("x", "y", "z"):
            resolved = getattr(feature.placement, axis)
            if resolved is not None:
                placement[axis] = resolved.resolved_value
        if feature.placement.reference:
            placement["reference"] = feature.placement.reference

    profile = _profile_payload(feature)
    if profile is not None:
        key_values["profile"] = profile
    key_values["quantity"] = feature.quantity

    disposition = feature.disposition
    original = feature.original_feature
    if (
        feature.feature_type is FeatureType.SLOT
        and original is not None
        and original.slot is not None
    ):
        # Slot type is non-numeric, so it is not present in the resolver's
        # ResolvedValue map.  Preserve it explicitly for every CAD consumer.
        key_values["slot.slot_type"] = original.slot.slot_type
    if (
        feature.feature_type is FeatureType.NOTCH
        and original is not None
        and original.notch is not None
        and resolution.envelope is not None
        and all(
            name in feature.parameters for name in ("notch.offset", "notch.span", "notch.depth")
        )
    ):
        rect = resolve_notch_anchor(
            original.notch.edge,
            feature.parameters["notch.offset"].resolved_value,
            feature.parameters["notch.span"].resolved_value,
            feature.parameters["notch.depth"].resolved_value,
            Envelope2D(resolution.envelope.width, resolution.envelope.height),
        )
        placement.update(
            {
                "edge": original.notch.edge.value,
                "x_min": rect.x_min,
                "y_min": rect.y_min,
                "x_max": rect.x_max,
                "y_max": rect.y_max,
            }
        )
        if disposition is Disposition.BUILT:
            disposition = Disposition.BUILT_WITH_DERIVED_VALUE
    return key_values, placement, disposition


def _verification_expectations(
    feature: ResolvedFeature,
    key_values: Mapping[str, Any],
    placement: Mapping[str, Any],
    resolution: ResolutionResult,
) -> dict[str, Any]:
    expected: dict[str, Any] = {}
    if feature.feature_type is FeatureType.BASE_PROFILE and resolution.envelope is not None:
        expected["envelope"] = resolution.envelope.model_dump(mode="json")
    if feature.feature_type is FeatureType.HOLE:
        diameter = key_values.get("hole.diameter", key_values.get("size.diameter"))
        if diameter is not None:
            expected["diameter"] = diameter
        if "x" in placement and "y" in placement:
            expected["center"] = {"x": placement["x"], "y": placement["y"]}
        expected["quantity"] = feature.quantity
    if feature.feature_type is FeatureType.NOTCH:
        for name in ("edge", "x_min", "y_min", "x_max", "y_max"):
            if name in placement:
                expected[name] = placement[name]
    return expected


def _validate_dependencies(steps: list[BuildStep]) -> None:
    position = {step.feature_id.casefold(): index for index, step in enumerate(steps)}
    for index, step in enumerate(steps):
        for dependency in step.dependencies:
            dependency_index = position.get(dependency.casefold())
            if dependency_index is None:
                raise SequencingInvariantError(
                    f"feature {step.feature_id} depends on missing feature {dependency}"
                )
            if dependency_index >= index:
                raise SequencingInvariantError(
                    f"fixed order puts dependency {dependency} after {step.feature_id}"
                )


def _assert_nonoverlapping_holes(steps: list[BuildStep]) -> None:
    circles: list[tuple[str, float, float, float]] = []
    for step in steps:
        if step.feature_type is not FeatureType.HOLE:
            continue
        diameter = step.key_values.get("hole.diameter", step.key_values.get("size.diameter"))
        x = step.placement.get("x")
        y = step.placement.get("y")
        if not all(isinstance(value, (int, float)) for value in (diameter, x, y)):
            continue
        circles.append((step.feature_id, float(x), float(y), float(diameter) / 2.0))
    for index, first in enumerate(circles):
        for second in circles[index + 1 :]:
            separation = math.hypot(first[1] - second[1], first[2] - second[2])
            if separation < first[3] + second[3] - 1e-9:
                raise SequencingInvariantError(
                    f"holes {first[0]} and {second[0]} overlap in the build plan"
                )


def canonical_json_bytes(value: BaseModel | Mapping[str, Any] | list[Any]) -> bytes:
    """Serialize model data to stable cache/hash bytes."""

    if isinstance(value, BaseModel):
        payload: Any = value.model_dump(mode="json")
    else:
        payload = value
    if isinstance(value, BuildPlan) and isinstance(payload, dict):
        payload = dict(payload)
        payload.pop("deterministic_hash", None)
    try:
        rendered = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise SequencingInvariantError("build data is not canonical JSON") from exc
    return rendered.encode("utf-8")


def deterministic_hash(value: BaseModel | Mapping[str, Any] | list[Any]) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def make_build_plan(
    resolution: ResolutionResult | Mapping[str, Any],
) -> BuildPlan:
    """Create the fixed-order plan consumed by macro and CadQuery builders."""

    resolved = (
        resolution
        if isinstance(resolution, ResolutionResult)
        else ResolutionResult.model_validate(resolution)
    )
    ordered = sequence_features(resolved.features)
    steps: list[BuildStep] = []
    for step_number, feature in enumerate(ordered, start=1):
        key_values, placement, disposition = _step_payload(feature, resolved)
        steps.append(
            BuildStep(
                step_number=step_number,
                feature_id=feature.feature_id,
                feature_type=feature.feature_type,
                stage=stage_for(feature),
                operation=_operation(feature),
                key_values=key_values,
                placement=placement,
                end_condition=_end_condition(feature),
                dependencies=_dependencies(feature),
                disposition=disposition,
                needs_human_input=(
                    feature.needs_human_input or feature.feature_type is FeatureType.UNKNOWN
                ),
                verification_expectations=_verification_expectations(
                    feature,
                    key_values,
                    placement,
                    resolved,
                ),
            )
        )

    _validate_dependencies(steps)
    _assert_nonoverlapping_holes(steps)
    plan = BuildPlan(
        part_id=resolved.part_id,
        envelope=resolved.envelope,
        build_order=steps,
    )
    return plan.model_copy(update={"deterministic_hash": deterministic_hash(plan)})


# Verb-oriented alias for callers that already have resolved features.
sequence_build = make_build_plan


__all__ = [
    "SequencingInvariantError",
    "canonical_json_bytes",
    "deterministic_hash",
    "make_build_plan",
    "sequence_build",
    "sequence_features",
    "stage_for",
]
