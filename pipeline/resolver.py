"""S3 deterministic candidate resolution.

No function in this module calls a model, invents a dimension, clamps geometry,
or converts model inches to SolidWorks meters.  Arithmetic and geometric rules
may only *select* an extracted candidate.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from enum import IntEnum, StrEnum
from typing import Any

from pydantic import BaseModel

from .coordinates import angle_to_degrees, length_to_inches
from .schema import (
    AssumptionBasis,
    Dimension,
    DimensionKind,
    Disposition,
    DispositionOverlay,
    DispositionRecord,
    DrawingExtraction,
    EndCondition,
    Envelope,
    ExtractionResult,
    Feature,
    FeatureType,
    NumericObservation,
    ResolutionBundle,
    ResolutionConfidence,
    ResolutionResult,
    ResolvedDimension,
    ResolvedFeature,
    ResolvedPlacement,
    ResolvedValue,
    ReviewFinding,
    Units,
    ViewType,
)


class ResolutionError(ValueError):
    """Base error for deterministic resolution failures."""


class MissingCandidateError(ResolutionError):
    """A scalar had no extracted candidate; a default may not be invented."""


class AmbiguousValueError(ResolutionError):
    """Review-only mode encountered an ambiguity requiring commit mode."""


class MissingOuterProfileError(ResolutionError):
    """The only part-level domain hard failure."""


class ResolutionInvariantError(ResolutionError):
    """A purported resolution violated candidate-only commitment."""


class CommitMode(IntEnum):
    REVIEW_ONLY = 0
    COMMIT = 1


class ConservativePolicy(StrEnum):
    MINIMUM = "minimum"
    MAXIMUM = "maximum"
    NONE = "none"


def _finite(value: float, label: str = "candidate") -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ResolutionError(f"{label} must be numeric") from exc
    if not math.isfinite(result):
        raise ResolutionError(f"{label} must be finite")
    return result


def _coerce_units(value: Units | str | None) -> Units:
    if value is None:
        return Units.INCH
    try:
        return Units(value)
    except ValueError as exc:
        raise ResolutionError(f"unsupported units: {value!r}") from exc


def _raw_source(
    source: NumericObservation | Dimension | Sequence[float] | Mapping[str, Any],
    *,
    primary: float | None,
    units: Units | str | None,
    source_confidence: float | None,
) -> tuple[tuple[float, ...], float | None, Units, float | None]:
    if isinstance(source, Dimension):
        raw = source.candidates()
        return (
            raw,
            source.value if primary is None else primary,
            _coerce_units(units or source.units),
            (source.confidence if source_confidence is None else source_confidence),
        )
    if isinstance(source, NumericObservation):
        raw = source.candidates()
        return (
            raw,
            source.value if primary is None else primary,
            _coerce_units(units or source.units),
            (source.confidence if source_confidence is None else source_confidence),
        )
    if isinstance(source, Mapping):
        # Dimension dictionaries are distinguishable by their identity/kind
        # fields.  A normal observation intentionally stays lightweight.
        if "dimension_id" in source or "from_anchor" in source or "to_anchor" in source:
            return _raw_source(
                Dimension.model_validate(source),
                primary=primary,
                units=units,
                source_confidence=source_confidence,
            )
        return _raw_source(
            NumericObservation.model_validate(source),
            primary=primary,
            units=units,
            source_confidence=source_confidence,
        )
    if isinstance(source, (str, bytes, bytearray)):
        raise ResolutionError("candidate source must not be text")
    try:
        raw = tuple(_finite(value) for value in source)
    except TypeError as exc:
        raise ResolutionError("candidate source is not iterable") from exc
    return raw, primary, _coerce_units(units), source_confidence


def raw_candidate_values(
    source: NumericObservation | Dimension | Sequence[float] | Mapping[str, Any],
) -> tuple[float, ...]:
    """Return stable de-duplicated source-unit candidates."""

    raw, _, _, _ = _raw_source(source, primary=None, units=None, source_confidence=None)
    result: list[float] = []
    for candidate in raw:
        candidate = _finite(candidate)
        if candidate not in result:
            result.append(candidate)
    return tuple(result)


def _normalize(value: float, units: Units) -> tuple[float, Units]:
    if units in {Units.INCH, Units.MILLIMETER, Units.CENTIMETER, Units.METER}:
        return length_to_inches(value, units), Units.INCH
    if units in {Units.DEGREE, Units.RADIAN}:
        return angle_to_degrees(value, units), Units.DEGREE
    if units is Units.UNITLESS:
        return value, Units.UNITLESS
    raise ResolutionError(f"cannot normalize units {units.value}")


def candidate_values(
    source: NumericObservation | Dimension | Sequence[float] | Mapping[str, Any],
    *,
    units: Units | str | None = None,
) -> tuple[float, ...]:
    """Return stable de-duplicated candidates in canonical model units."""

    raw, _, source_units, _ = _raw_source(
        source,
        primary=None,
        units=units,
        source_confidence=None,
    )
    result: list[float] = []
    for candidate in raw:
        normalized, _ = _normalize(_finite(candidate), source_units)
        if normalized not in result:
            result.append(normalized)
    return tuple(result)


def _as_expected(values: float | Iterable[float] | None) -> tuple[float, ...]:
    if values is None:
        return ()
    if isinstance(values, (int, float)):
        return (_finite(values, "expected value"),)
    return tuple(_finite(value, "expected value") for value in values)


def _matching_indexes(
    normalized: Sequence[float],
    expected: Sequence[float],
    *,
    abs_tol: float,
) -> list[int]:
    return [
        index
        for index, candidate in enumerate(normalized)
        if any(math.isclose(candidate, target, rel_tol=0.0, abs_tol=abs_tol) for target in expected)
    ]


_CONFIDENCE_ORDER = {
    ResolutionConfidence.HIGH: 0,
    ResolutionConfidence.MEDIUM: 1,
    ResolutionConfidence.LOW: 2,
    ResolutionConfidence.CRITICAL: 3,
}


def _worse_confidence(
    basis_confidence: ResolutionConfidence,
    source_confidence: float | None,
    disputed: bool,
) -> ResolutionConfidence:
    if disputed:
        return ResolutionConfidence.CRITICAL
    if source_confidence is None or source_confidence >= 0.85:
        source_floor = ResolutionConfidence.HIGH
    elif source_confidence >= 0.60:
        source_floor = ResolutionConfidence.MEDIUM
    elif source_confidence >= 0.35:
        source_floor = ResolutionConfidence.LOW
    else:
        source_floor = ResolutionConfidence.CRITICAL
    return max((basis_confidence, source_floor), key=_CONFIDENCE_ORDER.__getitem__)


def resolve_candidate(
    source: NumericObservation | Dimension | Sequence[float] | Mapping[str, Any],
    *,
    primary: float | None = None,
    units: Units | str | None = None,
    spec_values: float | Iterable[float] | None = None,
    arithmetic_expected: float | Iterable[float] | None = None,
    geometrically_valid: Callable[[float], bool] | None = None,
    conservative_policy: ConservativePolicy | str = ConservativePolicy.MINIMUM,
    commit_mode: CommitMode | int | bool = CommitMode.COMMIT,
    source_confidence: float | None = None,
    disputed: bool = False,
    abs_tol: float = 1e-6,
) -> ResolvedValue:
    """Select a value using the fixed commitment ladder.

    Spec and arithmetic values are selectors only.  The returned raw selection
    is always one of ``source``'s extracted candidates; the canonical value is
    merely that candidate's deterministic unit conversion.
    """

    raw, preferred_raw, source_units, confidence = _raw_source(
        source,
        primary=primary,
        units=units,
        source_confidence=source_confidence,
    )
    de_duped_raw: list[float] = []
    for item in raw:
        item = _finite(item)
        if item not in de_duped_raw:
            de_duped_raw.append(item)
    if not de_duped_raw:
        raise MissingCandidateError("no extracted numeric candidate is available")
    if preferred_raw is not None:
        preferred_raw = _finite(preferred_raw, "primary")
        if preferred_raw not in de_duped_raw:
            raise ResolutionInvariantError("primary must be an extracted candidate")

    normalized_pairs = [_normalize(item, source_units) for item in de_duped_raw]
    normalized = [pair[0] for pair in normalized_pairs]
    model_units = normalized_pairs[0][1]
    abs_tol = _finite(abs_tol, "abs_tol")
    if abs_tol < 0:
        raise ResolutionError("abs_tol cannot be negative")
    policy = ConservativePolicy(conservative_policy)
    mode = CommitMode(int(commit_mode))

    selected_index: int | None = None
    basis: AssumptionBasis
    basis_confidence: ResolutionConfidence
    explanation: str

    if len(normalized) == 1:
        selected_index = 0
        basis = AssumptionBasis.EXTRACTED_UNAMBIGUOUS
        basis_confidence = ResolutionConfidence.HIGH
        explanation = "the extraction supplied one numeric candidate"
    else:
        spec_matches = _matching_indexes(
            normalized,
            _as_expected(spec_values),
            abs_tol=abs_tol,
        )
        if len(spec_matches) == 1:
            selected_index = spec_matches[0]
            basis = AssumptionBasis.SPEC_DRIVEN
            basis_confidence = ResolutionConfidence.HIGH
            explanation = "one extracted candidate satisfies the structured specification"

    if selected_index is None:
        arithmetic_matches = _matching_indexes(
            normalized,
            _as_expected(arithmetic_expected),
            abs_tol=abs_tol,
        )
        if len(arithmetic_matches) == 1:
            selected_index = arithmetic_matches[0]
            basis = AssumptionBasis.ARITHMETIC_CHAIN
            basis_confidence = ResolutionConfidence.MEDIUM
            explanation = "one extracted candidate satisfies the arithmetic chain"

    if selected_index is None and geometrically_valid is not None:
        valid_indexes: list[int] = []
        for index, value in enumerate(normalized):
            try:
                valid = bool(geometrically_valid(value))
            except Exception as exc:  # keep a bad validator from hiding its cause
                raise ResolutionError("geometric validator failed") from exc
            if valid:
                valid_indexes.append(index)
        if len(valid_indexes) == 1:
            selected_index = valid_indexes[0]
            basis = AssumptionBasis.GEOMETRIC_VALIDITY
            basis_confidence = ResolutionConfidence.MEDIUM
            explanation = "one extracted candidate is geometrically valid"

    if selected_index is None and mode is CommitMode.REVIEW_ONLY:
        raise AmbiguousValueError("multiple candidates remain and commit mode is disabled")

    if selected_index is None and policy is not ConservativePolicy.NONE:
        ordered = sorted(
            range(len(normalized)),
            key=lambda index: (normalized[index], de_duped_raw[index]),
        )
        selected_index = ordered[0] if policy is ConservativePolicy.MINIMUM else ordered[-1]
        basis = AssumptionBasis.CONSERVATIVE_GEOMETRY
        basis_confidence = ResolutionConfidence.LOW
        explanation = f"selected the {policy.value} extracted candidate conservatively"

    if selected_index is None:
        if preferred_raw is not None:
            selected_index = de_duped_raw.index(preferred_raw)
            explanation = "used extraction's primary reading as the last-resort candidate"
        else:
            selected_index = min(
                range(len(normalized)),
                key=lambda index: (normalized[index], de_duped_raw[index]),
            )
            explanation = "used the stable first numeric candidate as the last resort"
        basis = AssumptionBasis.LAST_RESORT_CANDIDATE
        basis_confidence = ResolutionConfidence.CRITICAL

    selected_raw = de_duped_raw[selected_index]
    resolved_value = normalized[selected_index]
    if selected_raw not in de_duped_raw:
        raise ResolutionInvariantError("resolution synthesized a source value")
    if not any(
        math.isclose(resolved_value, item, rel_tol=0.0, abs_tol=abs_tol) for item in normalized
    ):
        raise ResolutionInvariantError("resolution synthesized a normalized value")

    return ResolvedValue(
        selected_candidate=selected_raw,
        resolved_value=resolved_value,
        source_units=source_units,
        model_units=model_units,
        candidates=de_duped_raw,
        confidence=_worse_confidence(basis_confidence, confidence, disputed),
        assumption_basis=basis,
        explanation=explanation,
        needs_human_input=disputed or basis is AssumptionBasis.LAST_RESORT_CANDIDATE,
    )


def resolve_dimension(
    dimension: Dimension | Mapping[str, Any],
    *,
    spec_values: float | Iterable[float] | None = None,
    arithmetic_expected: float | Iterable[float] | None = None,
    geometrically_valid: Callable[[float], bool] | None = None,
    conservative_policy: ConservativePolicy | str = ConservativePolicy.MINIMUM,
    commit_mode: CommitMode | int | bool = CommitMode.COMMIT,
    disputed: bool = False,
) -> ResolvedDimension:
    record = dimension if isinstance(dimension, Dimension) else Dimension.model_validate(dimension)
    units = record.units
    if record.kind is DimensionKind.COUNT:
        units = Units.UNITLESS
    elif record.kind is DimensionKind.ANGLE and units not in {Units.DEGREE, Units.RADIAN}:
        units = Units.DEGREE
    resolution = resolve_candidate(
        record,
        units=units,
        spec_values=spec_values,
        arithmetic_expected=arithmetic_expected,
        geometrically_valid=geometrically_valid,
        conservative_policy=conservative_policy,
        commit_mode=commit_mode,
        disputed=disputed,
    )
    return ResolvedDimension(
        dimension_id=record.dimension_id,
        kind=record.kind,
        resolution=resolution,
        tolerance=record.tolerance,
        feature_ids=record.feature_ids,
    )


def _iter_observations(value: Any, path: str = "") -> Iterable[tuple[str, NumericObservation]]:
    if isinstance(value, NumericObservation):
        yield path, value
        return
    if isinstance(value, BaseModel):
        for field_name in value.__class__.model_fields:
            child = getattr(value, field_name)
            if child is not None:
                child_path = f"{path}.{field_name}" if path else field_name
                yield from _iter_observations(child, child_path)
        return
    if isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            child_path = f"{path}[{index}]"
            yield from _iter_observations(child, child_path)


def _lookup(mapping: Mapping[str, Any], feature_id: str, path: str) -> Any:
    for key in (
        f"{feature_id}.{path}",
        f"{feature_id}:{path}",
        path,
    ):
        if key in mapping:
            return mapping[key]
    return None


def _semantic_units(path: str, observation: NumericObservation) -> Units:
    leaf = path.rsplit(".", 1)[-1]
    if leaf in {"count", "quantity", "threads_per_inch"}:
        return Units.UNITLESS
    if "angle" in leaf and observation.units not in {Units.DEGREE, Units.RADIAN}:
        return Units.DEGREE
    return observation.units


def _default_geometric_validator(path: str) -> Callable[[float], bool] | None:
    leaf = path.rsplit(".", 1)[-1]
    positive = {
        "width",
        "height",
        "length",
        "thickness",
        "depth",
        "diameter",
        "radius",
        "span",
        "spacing",
        "bolt_circle_diameter",
        "counterbore_diameter",
        "counterbore_depth",
        "countersink_diameter",
        "spotface_diameter",
        "pitch",
        "major_diameter",
        "threads_per_inch",
    }
    if leaf == "count":
        return lambda value: value >= 1 and float(value).is_integer()
    if leaf in positive:
        return lambda value: value > 0
    if leaf in {"x", "y", "z", "offset"}:
        return lambda value: value >= 0
    return None


def _required_parameter_groups(feature: Feature) -> tuple[tuple[str, ...], ...]:
    groups: dict[FeatureType, tuple[tuple[str, ...], ...]] = {
        FeatureType.BASE_PROFILE: (("size.thickness", "size.depth"),),
        FeatureType.BOSS: (("size.depth", "size.thickness", "size.height"),),
        FeatureType.CUT: (("size.depth",),),
        FeatureType.HOLE: (
            ("hole.diameter", "size.diameter"),
            ("placement.x",),
            ("placement.y",),
        ),
        FeatureType.SLOT: (("slot.length",), ("slot.width",)),
        FeatureType.NOTCH: (("notch.offset",), ("notch.span",), ("notch.depth",)),
        FeatureType.PATTERN: (("pattern.count",),),
        FeatureType.FILLET: (("edge_treatment.radius", "size.radius"),),
        FeatureType.CHAMFER: (("edge_treatment.distance", "size.width"),),
    }
    # A patterned child can inherit position from its pattern operation.
    required = groups.get(feature.feature_type, ())
    if feature.feature_type is FeatureType.HOLE and feature.parent_feature_id:
        return required[:1]
    return required


def _profile_is_closed_outer(feature: Feature) -> bool:
    return (
        feature.feature_type is FeatureType.BASE_PROFILE
        and feature.profile is not None
        and feature.profile.closed
    )


def _parse_findings(
    values: Iterable[ReviewFinding | Mapping[str, Any] | str],
) -> tuple[set[str], set[str], list[str]]:
    dimensions: set[str] = set()
    features: set[str] = set()
    finding_ids: list[str] = []
    for value in values:
        if isinstance(value, str):
            finding_ids.append(value)
            continue
        finding = value if isinstance(value, ReviewFinding) else ReviewFinding.model_validate(value)
        finding_ids.append(finding.finding_id)
        if finding.related_dimension_id:
            dimensions.add(finding.related_dimension_id.casefold())
        if finding.related_feature_id:
            features.add(finding.related_feature_id.casefold())
        if finding.target_id:
            # The provider review contract intentionally keeps target_id
            # generic.  Mark both namespaces; only an existing matching record
            # is affected during resolution.
            dimensions.add(finding.target_id.casefold())
            features.add(finding.target_id.casefold())
    return dimensions, features, finding_ids


def _coerce_extraction(value: DrawingExtraction | Mapping[str, Any]) -> DrawingExtraction:
    return value if isinstance(value, ExtractionResult) else DrawingExtraction.model_validate(value)


def resolve_part(
    extraction: DrawingExtraction | Mapping[str, Any],
    *,
    structured_spec: Mapping[str, float | Iterable[float]] | None = None,
    arithmetic_chains: Mapping[str, float | Iterable[float]] | None = None,
    residual_findings: Iterable[ReviewFinding | Mapping[str, Any] | str] = (),
    residual_finding_ids: Iterable[str] = (),
    commit_mode: CommitMode | int | bool = CommitMode.COMMIT,
    conservative_policy: ConservativePolicy | str = ConservativePolicy.MINIMUM,
) -> ResolutionResult:
    """Resolve all dimensions/features in an extraction without model calls.

    ``structured_spec`` and ``arithmetic_chains`` use canonical-unit expected
    values keyed by dimension id or ``feature_id.parameter.path``.  Free-form
    specification text is deliberately not parsed here.
    """

    document = _coerce_extraction(extraction)
    base_features = [feature for feature in document.features if _profile_is_closed_outer(feature)]
    if not base_features:
        raise MissingOuterProfileError("no closed outer base profile was extracted")

    spec = structured_spec or {}
    arithmetic = arithmetic_chains or {}
    disputed_dimensions, disputed_features, parsed_finding_ids = _parse_findings(residual_findings)
    all_finding_ids = sorted(set(parsed_finding_ids).union(residual_finding_ids))

    resolved_dimensions: list[ResolvedDimension] = []
    dimension_by_id: dict[str, ResolvedDimension] = {}
    source_dimension_by_id = {
        dimension.dimension_id.casefold(): dimension for dimension in document.dimensions
    }
    critical_flags: list[str] = [f"unresolved review finding: {item}" for item in all_finding_ids]
    model_views = {view.view_type for view in document.views if not view.context_only}
    if ViewType.FRONT not in model_views:
        critical_flags.append("required front orthographic view was not extracted")
    companion_views = {
        ViewType.SIDE,
        ViewType.TOP,
        ViewType.BOTTOM,
        ViewType.REAR,
        ViewType.SECTION,
        ViewType.AUXILIARY,
    }
    if not model_views.intersection(companion_views):
        critical_flags.append("a second non-context orthographic/section view is required")
    cross_view_end_conditions: dict[str, set[EndCondition]] = {}
    for link in document.cross_view_links:
        if link.through_determination not in {None, EndCondition.UNKNOWN}:
            cross_view_end_conditions.setdefault(link.feature_id.casefold(), set()).add(
                link.through_determination
            )
    for dimension in sorted(document.dimensions, key=lambda item: item.dimension_id):
        dimension_spec = spec.get(
            dimension.dimension_id, spec.get(f"dimension.{dimension.dimension_id}")
        )
        dimension_arithmetic = arithmetic.get(
            dimension.dimension_id,
            arithmetic.get(f"dimension.{dimension.dimension_id}"),
        )
        disputed = dimension.dimension_id.casefold() in disputed_dimensions
        try:
            resolved = resolve_dimension(
                dimension,
                spec_values=dimension_spec,
                arithmetic_expected=dimension_arithmetic,
                geometrically_valid=_default_geometric_validator(dimension.kind.value),
                conservative_policy=conservative_policy,
                commit_mode=commit_mode,
                disputed=disputed,
            )
        except MissingCandidateError:
            critical_flags.append(f"dimension {dimension.dimension_id} has no extracted candidate")
            continue
        resolved_dimensions.append(resolved)
        dimension_by_id[dimension.dimension_id.casefold()] = resolved

    resolved_features: list[ResolvedFeature] = []
    for feature in sorted(document.features, key=lambda item: item.feature_id):
        effective_feature = feature
        if feature.hole is not None and feature.hole.end_condition is EndCondition.UNKNOWN:
            determinations = cross_view_end_conditions.get(feature.feature_id.casefold(), set())
            if len(determinations) == 1:
                effective_feature = feature.model_copy(
                    update={
                        "hole": feature.hole.model_copy(
                            update={"end_condition": next(iter(determinations))}
                        )
                    }
                )
            elif len(determinations) > 1:
                critical_flags.append(
                    f"feature {feature.feature_id}: conflicting cross-view end conditions"
                )
        parameters: dict[str, ResolvedValue] = {}
        unresolved: list[str] = []
        disputed_feature = feature.feature_id.casefold() in disputed_features
        for path, observation in _iter_observations(feature):
            observation_source = observation
            if not observation.candidates() and observation.source_dimension_id:
                source_dimension = source_dimension_by_id.get(
                    observation.source_dimension_id.casefold()
                )
                if source_dimension is not None:
                    observation_source = NumericObservation(
                        value=source_dimension.value,
                        possible_values=source_dimension.possible_values,
                        units=source_dimension.units,
                        confidence=source_dimension.confidence,
                        raw_text=source_dimension.raw_text,
                        source_dimension_id=source_dimension.dimension_id,
                        candidate_evidence=source_dimension.candidate_evidence,
                    )
            dimension_disputed = bool(
                observation.source_dimension_id
                and observation.source_dimension_id.casefold() in disputed_dimensions
            )
            try:
                parameters[path] = resolve_candidate(
                    observation_source,
                    units=_semantic_units(path, observation_source),
                    spec_values=_lookup(spec, feature.feature_id, path),
                    arithmetic_expected=_lookup(arithmetic, feature.feature_id, path),
                    geometrically_valid=_default_geometric_validator(path),
                    conservative_policy=conservative_policy,
                    commit_mode=commit_mode,
                    disputed=disputed_feature or dimension_disputed,
                )
            except MissingCandidateError:
                unresolved.append(path)

        parameter_paths = set(parameters)
        for alternatives in _required_parameter_groups(feature):
            if not any(path in parameter_paths for path in alternatives):
                unresolved.append("|".join(alternatives))
        unresolved = sorted(set(unresolved))

        if feature.is_phantom_suspect:
            disposition = Disposition.PHANTOM_RECLASSIFIED
        elif unresolved:
            disposition = Disposition.EXCLUDED_INCOMPLETE
        elif any(
            item.assumption_basis is not AssumptionBasis.EXTRACTED_UNAMBIGUOUS
            for item in parameters.values()
        ):
            disposition = Disposition.BUILT_WITH_DERIVED_VALUE
        else:
            disposition = Disposition.BUILT

        needs_human = (
            disputed_feature
            or bool(unresolved)
            or feature.is_phantom_suspect
            or any(item.needs_human_input for item in parameters.values())
        )
        if needs_human:
            critical_flags.extend(
                f"feature {feature.feature_id}: {path} needs human input" for path in unresolved
            )
        placement = None
        if feature.placement is not None:
            placement = ResolvedPlacement(
                x=parameters.get("placement.x"),
                y=parameters.get("placement.y"),
                z=parameters.get("placement.z"),
                reference=feature.placement.reference,
            )
        quantity = feature.quantity
        if feature.hole is not None and feature.hole.quantity is not None:
            quantity = feature.hole.quantity
        elif "pattern.count" in parameters:
            resolved_count = parameters["pattern.count"].resolved_value
            if resolved_count >= 1 and float(resolved_count).is_integer():
                quantity = int(resolved_count)
        resolved_features.append(
            ResolvedFeature(
                feature_id=feature.feature_id,
                feature_type=feature.feature_type,
                name=feature.name,
                parameters=parameters,
                placement=placement,
                source_dimension_ids=feature.dimension_ids,
                source_view_ids=feature.source_view_ids,
                quantity=quantity,
                parent_feature_id=feature.parent_feature_id,
                disposition=disposition,
                needs_human_input=needs_human,
                unresolved_fields=unresolved,
                original_feature=effective_feature,
            )
        )

    # The first lexical closed base profile is canonical when malformed input
    # provides more than one.  The ambiguity is retained as a critical flag.
    base = sorted(base_features, key=lambda item: item.feature_id)[0]
    if len(base_features) > 1:
        critical_flags.append("multiple closed base profiles extracted; lexical first retained")
    resolved_base = next(item for item in resolved_features if item.feature_id == base.feature_id)

    def value_for(*paths: str) -> float | None:
        for path in paths:
            value = resolved_base.parameters.get(path)
            if value is not None and value.model_units is Units.INCH and value.resolved_value > 0:
                return value.resolved_value
        return None

    width = value_for("size.width", "size.length")
    height = value_for("size.height")
    thickness = value_for("size.thickness", "size.depth")
    envelope = (
        Envelope(width=width, height=height, thickness=thickness)
        if width is not None and height is not None and thickness is not None
        else None
    )
    if envelope is None:
        critical_flags.append("base envelope is incomplete; no dimension was invented")

    return ResolutionResult(
        part_id=document.part_id,
        envelope=envelope,
        dimensions=resolved_dimensions,
        features=resolved_features,
        critical_flags=sorted(set(critical_flags)),
    )


def resolve_pipeline(
    extraction: DrawingExtraction | Mapping[str, Any],
    **kwargs: Any,
) -> ResolutionBundle:
    """Convenience pure API producing all three S3 output documents."""

    resolved = resolve_part(extraction, **kwargs)
    # Local import keeps schema/resolver usable without a sequencing dependency
    # cycle while preserving one source of build-order truth.
    from .sequencer import make_build_plan

    plan = make_build_plan(resolved)
    dispositions = [
        DispositionRecord(
            feature_id=feature.feature_id,
            disposition=feature.disposition,
            needs_human_input=feature.needs_human_input,
            overlays=([DispositionOverlay.NEEDS_HUMAN_INPUT] if feature.needs_human_input else []),
            reasons=feature.unresolved_fields,
        )
        for feature in sorted(resolved.features, key=lambda item: item.feature_id)
    ]
    return ResolutionBundle(resolved=resolved, build_plan=plan, dispositions=dispositions)


__all__ = [
    "AmbiguousValueError",
    "CommitMode",
    "ConservativePolicy",
    "MissingCandidateError",
    "MissingOuterProfileError",
    "ResolutionError",
    "ResolutionInvariantError",
    "candidate_values",
    "raw_candidate_values",
    "resolve_candidate",
    "resolve_dimension",
    "resolve_part",
    "resolve_pipeline",
]
