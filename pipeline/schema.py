"""Shared, versioned data contracts for the Draw2Part pipeline.

This module intentionally contains no model-client or CAD behavior.  It is the
single JSON contract between perception, deterministic resolution, macro
generation, verification, and the UI.

All geometric values emitted by extraction remain in their source units.  S3
selects one of those values and records both the selected candidate and the
canonical-inch value in :class:`ResolvedValue`.
"""

from __future__ import annotations

from enum import IntEnum, StrEnum
from typing import Annotated, Any

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

SCHEMA_VERSION = "1.0"

FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]
NonNegativeFloat = Annotated[FiniteFloat, Field(ge=0)]
PositiveFloat = Annotated[FiniteFloat, Field(gt=0)]
ConfidenceScore = Annotated[FiniteFloat, Field(ge=0, le=1)]


class Draw2PartModel(BaseModel):
    """Base model with deterministic, typo-resistant validation."""

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        validate_assignment=True,
        str_strip_whitespace=True,
    )


class Units(StrEnum):
    INCH = "in"
    MILLIMETER = "mm"
    CENTIMETER = "cm"
    METER = "m"
    DEGREE = "deg"
    RADIAN = "rad"
    UNITLESS = "unitless"

    @classmethod
    def _missing_(cls, value: object) -> Units | None:
        if not isinstance(value, str):
            return None
        aliases = {
            "inch": cls.INCH,
            "inches": cls.INCH,
            '"': cls.INCH,
            "millimeter": cls.MILLIMETER,
            "millimeters": cls.MILLIMETER,
            "millimetre": cls.MILLIMETER,
            "millimetres": cls.MILLIMETER,
            "centimeter": cls.CENTIMETER,
            "centimeters": cls.CENTIMETER,
            "centimetre": cls.CENTIMETER,
            "centimetres": cls.CENTIMETER,
            "meter": cls.METER,
            "meters": cls.METER,
            "metre": cls.METER,
            "metres": cls.METER,
            "degree": cls.DEGREE,
            "degrees": cls.DEGREE,
            "\u00b0": cls.DEGREE,
            "radian": cls.RADIAN,
            "radians": cls.RADIAN,
            "none": cls.UNITLESS,
            "count": cls.UNITLESS,
        }
        return aliases.get(value.strip().lower())


class ViewType(StrEnum):
    FRONT = "front"
    SIDE = "side"
    TOP = "top"
    BOTTOM = "bottom"
    REAR = "rear"
    SECTION = "section"
    DETAIL = "detail"
    ISOMETRIC = "isometric"
    AUXILIARY = "auxiliary"
    UNKNOWN = "unknown"


class FeatureType(StrEnum):
    REFERENCE_GEOMETRY = "reference_geometry"
    BASE_PROFILE = "base_profile"
    BOSS = "boss"
    CUT = "cut"
    HOLE = "hole"
    SLOT = "slot"
    NOTCH = "notch"
    PATTERN = "pattern"
    CHAMFER = "chamfer"
    FILLET = "fillet"
    THREAD = "thread"
    DATUM = "datum"
    NON_GEOMETRIC = "non_geometric"
    UNKNOWN = "unknown"

    @classmethod
    def _missing_(cls, value: object) -> FeatureType | None:
        if not isinstance(value, str):
            return None
        aliases = {
            "base": cls.BASE_PROFILE,
            "base_solid": cls.BASE_PROFILE,
            "extrusion": cls.BOSS,
            "extrude": cls.BOSS,
            "profile_cut": cls.CUT,
            "cutout": cls.CUT,
            "plain_hole": cls.HOLE,
            "counterbore": cls.HOLE,
            "countersink": cls.HOLE,
            "tapped_hole": cls.HOLE,
            "round": cls.FILLET,
            "note": cls.NON_GEOMETRIC,
            "annotation": cls.NON_GEOMETRIC,
        }
        return aliases.get(value.strip().lower())


class DimensionKind(StrEnum):
    LINEAR = "linear"
    ORDINATE = "ordinate"
    DIAMETER = "diameter"
    RADIUS = "radius"
    ANGLE = "angle"
    DEPTH = "depth"
    COUNT = "count"
    SPACING = "spacing"
    BOLT_CIRCLE = "bolt_circle"
    THREAD = "thread"
    REFERENCE = "reference"
    UNKNOWN = "unknown"


class HoleKind(StrEnum):
    PLAIN = "plain"
    COUNTERBORE = "counterbore"
    COUNTERSINK = "countersink"
    TAPPED = "tapped"
    SPOTFACE = "spotface"
    UNKNOWN = "unknown"


class EndCondition(StrEnum):
    THRU_ALL = "thru_all"
    BLIND = "blind"
    UP_TO_NEXT = "up_to_next"
    UP_TO_SURFACE = "up_to_surface"
    MID_PLANE = "mid_plane"
    UNKNOWN = "unknown"


class PatternKind(StrEnum):
    LINEAR = "linear"
    CIRCULAR = "circular"
    MIRROR = "mirror"
    SKETCH = "sketch"
    UNKNOWN = "unknown"


class Edge(StrEnum):
    LEFT = "left"
    RIGHT = "right"
    BOTTOM = "bottom"
    TOP = "top"


class Severity(StrEnum):
    INFO = "INFO"
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"

    @classmethod
    def _missing_(cls, value: object) -> Severity | None:
        if not isinstance(value, str):
            return None
        aliases = {
            "info": cls.INFO,
            "low": cls.LOW,
            "warning": cls.MEDIUM,
            "medium": cls.MEDIUM,
            "error": cls.HIGH,
            "high": cls.HIGH,
            "critical": cls.CRITICAL,
        }
        return aliases.get(value.strip().lower())


class ResolutionConfidence(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"
    CRITICAL = "CRITICAL"


class AssumptionBasis(StrEnum):
    EXTRACTED_UNAMBIGUOUS = "extracted_unambiguous"
    SPEC_DRIVEN = "spec_driven"
    ARITHMETIC_CHAIN = "arithmetic_chain"
    GEOMETRIC_VALIDITY = "geometric_validity"
    CONSERVATIVE_GEOMETRY = "conservative_geometry"
    LAST_RESORT_CANDIDATE = "last_resort_candidate"
    UNRESOLVED_NO_CANDIDATE = "unresolved_no_candidate"


class Disposition(StrEnum):
    BUILT = "BUILT"
    BUILT_WITH_DERIVED_VALUE = "BUILT_WITH_DERIVED_VALUE"
    EXCLUDED_INCOMPLETE = "EXCLUDED_INCOMPLETE"
    PHANTOM_RECLASSIFIED = "PHANTOM_RECLASSIFIED"


class DispositionOverlay(StrEnum):
    NEEDS_HUMAN_INPUT = "NEEDS_HUMAN_INPUT"


class BuildStage(IntEnum):
    """Reference preamble plus seven executable stages from the specification."""

    REFERENCE_GEOMETRY = 0
    BASE_SOLID = 1
    BOSSES = 2
    PROFILE_CUTS = 3
    HOLES = 4
    PATTERNS = 5
    FINISHING = 6
    NON_GEOMETRIC = 7


class Point2D(Draw2PartModel):
    x: FiniteFloat
    y: FiniteFloat


class Point3D(Point2D):
    z: FiniteFloat = 0.0


class Vector2D(Draw2PartModel):
    x: FiniteFloat
    y: FiniteFloat

    @model_validator(mode="after")
    def nonzero(self) -> Vector2D:
        if self.x == 0 and self.y == 0:
            raise ValueError("a direction vector cannot be zero")
        return self


class BoundingBox(Draw2PartModel):
    """Axis-aligned region in source-image or model coordinates."""

    x_min: FiniteFloat
    y_min: FiniteFloat
    x_max: FiniteFloat
    y_max: FiniteFloat

    @model_validator(mode="before")
    @classmethod
    def accept_xyxy_sequence(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple)) and len(value) == 4:
            return dict(zip(("x_min", "y_min", "x_max", "y_max"), value, strict=True))
        return value

    @model_validator(mode="after")
    def ordered(self) -> BoundingBox:
        if self.x_max <= self.x_min or self.y_max <= self.y_min:
            raise ValueError("bounding box max values must exceed min values")
        return self

    @property
    def width(self) -> float:
        return self.x_max - self.x_min

    @property
    def height(self) -> float:
        return self.y_max - self.y_min


class ScaleCallout(Draw2PartModel):
    raw_text: str
    drawing_units: PositiveFloat | None = None
    part_units: PositiveFloat | None = None


class CandidateEvidence(Draw2PartModel):
    value: FiniteFloat
    confidence: ConfidenceScore | None = None
    source_view_id: str | None = None
    region: BoundingBox | None = None
    raw_text: str | None = None


class NumericObservation(Draw2PartModel):
    """A scalar asserted by extraction, including all ambiguous readings."""

    value: FiniteFloat | None = None
    possible_values: list[FiniteFloat] = Field(default_factory=list)
    units: Units = Units.INCH
    confidence: ConfidenceScore | None = None
    raw_text: str | None = None
    source_dimension_id: str | None = None
    candidate_evidence: list[CandidateEvidence] = Field(default_factory=list)

    @field_validator("possible_values")
    @classmethod
    def unique_candidates(cls, values: list[float]) -> list[float]:
        # Preserve extraction order for the audit trail; resolver performs its
        # own stable numeric ordering before committing a fallback.
        result: list[float] = []
        for value in values:
            if value not in result:
                result.append(value)
        return result

    def candidates(self) -> tuple[float, ...]:
        values: list[float] = []
        if self.value is not None:
            values.append(self.value)
        values.extend(self.possible_values)
        values.extend(item.value for item in self.candidate_evidence)
        return tuple(dict.fromkeys(values))


class Tolerance(Draw2PartModel):
    lower_deviation: FiniteFloat | None = None
    upper_deviation: FiniteFloat | None = None
    lower_limit: FiniteFloat | None = None
    upper_limit: FiniteFloat | None = None
    fit_class: str | None = None
    raw_text: str | None = None

    @model_validator(mode="after")
    def valid_limits(self) -> Tolerance:
        if (
            self.lower_limit is not None
            and self.upper_limit is not None
            and self.lower_limit > self.upper_limit
        ):
            raise ValueError("lower tolerance limit exceeds upper limit")
        return self


class DrawingView(Draw2PartModel):
    view_id: str = Field(validation_alias=AliasChoices("view_id", "id"))
    view_type: ViewType = Field(
        default=ViewType.UNKNOWN,
        validation_alias=AliasChoices("view_type", "type"),
    )
    filename: str | None = None
    bounding_box: BoundingBox
    scale_callouts: list[ScaleCallout] = Field(default_factory=list)
    context_only: bool = False
    label: str | None = None
    confidence: ConfidenceScore | None = None


class AnchorKind(StrEnum):
    POINT = "point"
    EDGE = "edge"
    CENTERLINE = "centerline"
    FEATURE = "feature"
    DATUM = "datum"
    ORIGIN = "origin"
    UNKNOWN = "unknown"


class DimensionAnchor(Draw2PartModel):
    kind: AnchorKind = AnchorKind.UNKNOWN
    feature_id: str | None = None
    datum_id: str | None = None
    edge: Edge | None = None
    point: Point2D | None = None
    description: str | None = None


class Dimension(Draw2PartModel):
    dimension_id: str = Field(validation_alias=AliasChoices("dimension_id", "id"))
    kind: DimensionKind = DimensionKind.UNKNOWN
    value: FiniteFloat | None = None
    possible_values: list[FiniteFloat] = Field(default_factory=list)
    units: Units = Units.INCH
    tolerance: Tolerance | None = None
    from_anchor: DimensionAnchor | None = None
    to_anchor: DimensionAnchor | None = None
    feature_ids: list[str] = Field(default_factory=list)
    source_view_id: str | None = None
    region: BoundingBox | None = None
    raw_text: str | None = None
    reference: bool = False
    confidence: ConfidenceScore | None = None
    candidate_evidence: list[CandidateEvidence] = Field(default_factory=list)

    @field_validator("possible_values")
    @classmethod
    def unique_candidates(cls, values: list[float]) -> list[float]:
        return list(dict.fromkeys(values))

    def candidates(self) -> tuple[float, ...]:
        values: list[float] = []
        if self.value is not None:
            values.append(self.value)
        values.extend(self.possible_values)
        values.extend(item.value for item in self.candidate_evidence)
        return tuple(dict.fromkeys(values))


class Arc2D(Draw2PartModel):
    center: Point2D
    radius: PositiveFloat
    start_angle_degrees: FiniteFloat
    end_angle_degrees: FiniteFloat


class Profile2D(Draw2PartModel):
    closed: bool
    points: list[Point2D] = Field(default_factory=list)
    arcs: list[Arc2D] = Field(default_factory=list)
    circles: list[NumericObservation] = Field(default_factory=list)
    source_view_id: str | None = None
    description: str | None = None


class FeaturePlacement(Draw2PartModel):
    x: NumericObservation | None = None
    y: NumericObservation | None = None
    z: NumericObservation | None = None
    reference: str | None = None
    anchor: DimensionAnchor | None = None
    axis: Vector2D | None = None


class FeatureSize(Draw2PartModel):
    width: NumericObservation | None = None
    height: NumericObservation | None = None
    length: NumericObservation | None = None
    thickness: NumericObservation | None = None
    depth: NumericObservation | None = None
    diameter: NumericObservation | None = None
    radius: NumericObservation | None = None
    angle: NumericObservation | None = None


class ThreadSpec(Draw2PartModel):
    designation: str | None = None
    major_diameter: NumericObservation | None = None
    pitch: NumericObservation | None = None
    threads_per_inch: NumericObservation | None = None
    thread_class: str | None = None
    handedness: str | None = None
    depth: NumericObservation | None = None


class HoleCallout(Draw2PartModel):
    kind: HoleKind = HoleKind.PLAIN
    diameter: NumericObservation | None = None
    depth: NumericObservation | None = None
    end_condition: EndCondition = EndCondition.UNKNOWN
    thru: bool | None = None
    counterbore_diameter: NumericObservation | None = None
    counterbore_depth: NumericObservation | None = None
    countersink_diameter: NumericObservation | None = None
    countersink_angle: NumericObservation | None = None
    spotface_diameter: NumericObservation | None = None
    thread: ThreadSpec | None = None
    quantity: int | None = Field(default=None, ge=1)
    raw_callout: str | None = None


class SlotSpec(Draw2PartModel):
    slot_type: str = "straight"
    length: NumericObservation | None = None
    width: NumericObservation | None = None
    depth: NumericObservation | None = None
    end_condition: EndCondition = EndCondition.UNKNOWN
    center: FeaturePlacement | None = None
    angle: NumericObservation | None = None


class NotchSpec(Draw2PartModel):
    edge: Edge
    offset: NumericObservation
    span: NumericObservation
    depth: NumericObservation


class PatternSpec(Draw2PartModel):
    kind: PatternKind
    count: NumericObservation | None = None
    spacing: NumericObservation | None = None
    bolt_circle_diameter: NumericObservation | None = None
    angular_spacing: NumericObservation | None = None
    total_angle: NumericObservation | None = None
    direction: Vector2D | None = None
    center: FeaturePlacement | None = None
    seed_feature_ids: list[str] = Field(default_factory=list)
    instance_positions: list[FeaturePlacement] = Field(default_factory=list)


class EdgeTreatmentSpec(Draw2PartModel):
    radius: NumericObservation | None = None
    distance: NumericObservation | None = None
    angle: NumericObservation | None = None
    edge_ids: list[str] = Field(default_factory=list)
    all_similar_edges: bool = False


class Feature(Draw2PartModel):
    feature_id: str = Field(validation_alias=AliasChoices("feature_id", "id"))
    feature_type: FeatureType = Field(validation_alias=AliasChoices("feature_type", "type"))
    name: str | None = None
    source_view_ids: list[str] = Field(default_factory=list)
    dimension_ids: list[str] = Field(default_factory=list)
    profile: Profile2D | None = None
    placement: FeaturePlacement | None = None
    size: FeatureSize | None = None
    hole: HoleCallout | None = None
    slot: SlotSpec | None = None
    notch: NotchSpec | None = None
    pattern: PatternSpec | None = None
    edge_treatment: EdgeTreatmentSpec | None = None
    quantity: int = Field(default=1, ge=1)
    parent_feature_id: str | None = None
    cross_view_link_ids: list[str] = Field(default_factory=list)
    note_ids: list[str] = Field(default_factory=list)
    raw_callout: str | None = None
    visual_evidence: str | None = None
    is_phantom_suspect: bool = False
    confidence: ConfidenceScore | None = None


class CrossViewLink(Draw2PartModel):
    link_id: str = Field(validation_alias=AliasChoices("link_id", "id"))
    feature_id: str
    from_view_id: str
    to_view_id: str
    from_region: BoundingBox | None = None
    to_region: BoundingBox | None = None
    relationship: str
    through_determination: EndCondition | None = None
    confidence: ConfidenceScore | None = None


class DatumReference(Draw2PartModel):
    datum_id: str = Field(validation_alias=AliasChoices("datum_id", "id"))
    letter: str | None = None
    kind: str
    source_view_id: str | None = None
    region: BoundingBox | None = None
    point: Point2D | None = None
    direction: Vector2D | None = None
    feature_id: str | None = None


class ReferencePoint(Draw2PartModel):
    reference_id: str = Field(validation_alias=AliasChoices("reference_id", "id"))
    point: Point2D
    label: str | None = None
    semantic: str | None = None
    source_view_id: str | None = None
    region: BoundingBox | None = None


class ReferenceLine(Draw2PartModel):
    reference_id: str = Field(validation_alias=AliasChoices("reference_id", "id"))
    start: Point2D
    end: Point2D
    kind: str = "centerline"
    label: str | None = None
    source_view_id: str | None = None

    @model_validator(mode="after")
    def nonzero_line(self) -> ReferenceLine:
        if self.start == self.end:
            raise ValueError("reference line endpoints must differ")
        return self


class GDTFrame(Draw2PartModel):
    frame_id: str = Field(validation_alias=AliasChoices("frame_id", "id"))
    characteristic: str
    tolerance_value: NumericObservation | None = None
    modifiers: list[str] = Field(default_factory=list)
    datum_sequence: list[str] = Field(default_factory=list)
    feature_ids: list[str] = Field(default_factory=list)
    source_view_id: str | None = None
    region: BoundingBox | None = None
    raw_text: str | None = None


class TextKind(StrEnum):
    TITLE_BLOCK = "title_block"
    GENERAL_NOTE = "general_note"
    FEATURE_NOTE = "feature_note"
    BOM = "bom"
    BALLOON = "balloon"
    MATERIAL = "material"
    FINISH = "finish"
    REVISION = "revision"
    OTHER = "other"


class TextAnnotation(Draw2PartModel):
    text_id: str = Field(validation_alias=AliasChoices("text_id", "id"))
    kind: TextKind = TextKind.OTHER
    text: str
    source_view_id: str | None = None
    region: BoundingBox | None = None
    feature_ids: list[str] = Field(default_factory=list)
    balloon_number: str | None = None
    confidence: ConfidenceScore | None = None
    may_create_geometry: bool = False

    @model_validator(mode="after")
    def guard_balloon_geometry(self) -> TextAnnotation:
        if self.kind in {TextKind.BOM, TextKind.BALLOON} and self.may_create_geometry:
            raise ValueError("BOM/balloon text cannot synthesize geometry")
        return self


class BOMItem(Draw2PartModel):
    item_number: str
    part_number: str | None = None
    description: str | None = None
    quantity: int | None = Field(default=None, ge=1)
    material: str | None = None


class TitleBlock(Draw2PartModel):
    part_name: str | None = None
    part_number: str | None = None
    description: str | None = None
    material: str | None = None
    finish: str | None = None
    revision: str | None = None
    drawing_number: str | None = None
    drawn_by: str | None = None
    checked_by: str | None = None
    date: str | None = None
    default_units: Units | None = None
    default_tolerance: Tolerance | None = None
    scale: str | None = None


class ExtractionResult(Draw2PartModel):
    schema_version: str = SCHEMA_VERSION
    prompt_version: str | None = None
    part_id: str
    part_name: str | None = None
    source_files: list[str] = Field(default_factory=list)
    image_hashes: dict[str, str] = Field(default_factory=dict)
    default_units: Units = Units.INCH
    views: list[DrawingView] = Field(default_factory=list)
    dimensions: list[Dimension] = Field(default_factory=list)
    features: list[Feature] = Field(default_factory=list)
    cross_view_links: list[CrossViewLink] = Field(default_factory=list)
    datums: list[DatumReference] = Field(default_factory=list)
    reference_points: list[ReferencePoint] = Field(default_factory=list)
    centerlines: list[ReferenceLine] = Field(default_factory=list)
    symmetry_axes: list[ReferenceLine] = Field(default_factory=list)
    gdt_frames: list[GDTFrame] = Field(default_factory=list)
    text_annotations: list[TextAnnotation] = Field(default_factory=list)
    bom_items: list[BOMItem] = Field(default_factory=list)
    title_block: TitleBlock | None = None
    general_notes: list[str] = Field(default_factory=list)
    overall_confidence: ConfidenceScore | None = None
    appears_blank: bool = False
    ink_density: NonNegativeFloat | None = None
    extraction_warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_ids_and_references(self) -> ExtractionResult:
        collections: tuple[tuple[str, list[Any], str], ...] = (
            ("view", self.views, "view_id"),
            ("dimension", self.dimensions, "dimension_id"),
            ("feature", self.features, "feature_id"),
            ("cross-view link", self.cross_view_links, "link_id"),
            ("datum", self.datums, "datum_id"),
            ("reference point", self.reference_points, "reference_id"),
            ("centerline", self.centerlines, "reference_id"),
            ("symmetry axis", self.symmetry_axes, "reference_id"),
            ("GD&T frame", self.gdt_frames, "frame_id"),
            ("text", self.text_annotations, "text_id"),
        )
        for label, records, field_name in collections:
            ids = [getattr(record, field_name) for record in records]
            if len(ids) != len({item.casefold() for item in ids}):
                raise ValueError(f"duplicate {label} id")
        return self


class OCRToken(Draw2PartModel):
    token_id: str = Field(validation_alias=AliasChoices("token_id", "id"))
    text: str
    confidence: ConfidenceScore | None = None
    source_view_id: str
    region: BoundingBox


class ReviewFindingKind(StrEnum):
    VALUE_MISMATCH = "value_mismatch"
    MISSING_DIM = "missing_dim"
    PHANTOM_FEATURE = "phantom_feature"
    COUNT_MISMATCH = "count_mismatch"
    UNIT_ERROR = "unit_error"
    TOLERANCE_ERROR = "tolerance_error"
    OTHER = "other"


class ReviewFinding(Draw2PartModel):
    finding_id: str = Field(validation_alias=AliasChoices("finding_id", "id"))
    kind: ReviewFindingKind
    claude_said: JsonValue | None = None
    evidence: str
    region: BoundingBox | None = None
    source_view_id: str | None = Field(
        default=None,
        validation_alias=AliasChoices("source_view_id", "view_id"),
    )
    target_id: str | None = None
    field: str | None = Field(
        default=None,
        description="Existing dotted field relative to target_id that is challenged",
    )
    related_dimension_id: str | None = None
    related_feature_id: str | None = None
    severity: Severity


class ReviewFindings(Draw2PartModel):
    part_id: str
    findings: list[ReviewFinding] = Field(default_factory=list)
    codex_review: str = "completed"


class ArbitrationRulingKind(StrEnum):
    CONFIRM = "confirm"
    AMEND = "amend"
    UNRESOLVED = "unresolved"


class ArbitrationRuling(Draw2PartModel):
    finding_id: str
    ruling: ArbitrationRulingKind
    amended_value: JsonValue | None = None
    amended_candidates: list[FiniteFloat] = Field(default_factory=list)
    target_id: str | None = None
    field: str | None = None
    reasoning: str
    confidence: ConfidenceScore | None = None
    round_number: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def amendment_has_value(self) -> ArbitrationRuling:
        if (
            self.ruling is ArbitrationRulingKind.AMEND
            and self.amended_value is None
            and not self.amended_candidates
        ):
            raise ValueError("an amend ruling requires amended_value or amended_candidates")
        if self.ruling is ArbitrationRulingKind.CONFIRM and (
            self.amended_value is not None or self.amended_candidates
        ):
            raise ValueError("a confirm ruling cannot carry amended_value")
        return self


class ResolvedValue(Draw2PartModel):
    """An auditable S3 commitment.

    ``selected_candidate`` is exactly one extracted source-unit number.
    ``resolved_value`` is its deterministic representation in ``model_units``.
    """

    selected_candidate: FiniteFloat
    resolved_value: FiniteFloat
    source_units: Units
    model_units: Units
    candidates: list[FiniteFloat]
    confidence: ResolutionConfidence
    assumption_basis: AssumptionBasis
    explanation: str
    needs_human_input: bool = False

    @model_validator(mode="after")
    def selected_was_extracted(self) -> ResolvedValue:
        if not any(self.selected_candidate == item for item in self.candidates):
            raise ValueError("selected_candidate must be one of candidates")
        return self


class ResolvedDimension(Draw2PartModel):
    dimension_id: str
    kind: DimensionKind
    resolution: ResolvedValue
    tolerance: Tolerance | None = None
    feature_ids: list[str] = Field(default_factory=list)


class ResolvedPlacement(Draw2PartModel):
    x: ResolvedValue | None = None
    y: ResolvedValue | None = None
    z: ResolvedValue | None = None
    reference: str | None = None


class ResolvedFeature(Draw2PartModel):
    feature_id: str
    feature_type: FeatureType
    name: str | None = None
    parameters: dict[str, ResolvedValue] = Field(default_factory=dict)
    placement: ResolvedPlacement | None = None
    source_dimension_ids: list[str] = Field(default_factory=list)
    source_view_ids: list[str] = Field(default_factory=list)
    quantity: int = Field(default=1, ge=1)
    parent_feature_id: str | None = None
    disposition: Disposition
    needs_human_input: bool = False
    unresolved_fields: list[str] = Field(default_factory=list)
    original_feature: Feature | None = None


class Envelope(Draw2PartModel):
    width: PositiveFloat
    height: PositiveFloat
    thickness: PositiveFloat
    units: Units = Units.INCH

    @model_validator(mode="after")
    def canonical_units(self) -> Envelope:
        if self.units is not Units.INCH:
            raise ValueError("resolved model envelope must use canonical inches")
        return self


class ResolutionResult(Draw2PartModel):
    schema_version: str = SCHEMA_VERSION
    part_id: str
    envelope: Envelope | None = None
    dimensions: list[ResolvedDimension] = Field(default_factory=list)
    features: list[ResolvedFeature] = Field(default_factory=list)
    critical_flags: list[str] = Field(default_factory=list)


class DispositionRecord(Draw2PartModel):
    feature_id: str
    disposition: Disposition
    needs_human_input: bool = False
    overlays: list[DispositionOverlay] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class BuildStep(Draw2PartModel):
    step_number: int = Field(ge=1)
    feature_id: str
    feature_type: FeatureType
    stage: BuildStage
    operation: str
    key_values: dict[str, JsonValue] = Field(default_factory=dict)
    placement: dict[str, JsonValue] = Field(default_factory=dict)
    end_condition: EndCondition | None = None
    dependencies: list[str] = Field(default_factory=list)
    disposition: Disposition
    needs_human_input: bool = False
    verification_expectations: dict[str, JsonValue] = Field(default_factory=dict)


class BuildPlan(Draw2PartModel):
    schema_version: str = SCHEMA_VERSION
    part_id: str
    canonical_frame: str = "lower-left origin; +X right; +Y up; +Z thickness; inches"
    envelope: Envelope | None = None
    build_order: list[BuildStep] = Field(default_factory=list)
    deterministic_hash: str | None = None


class ResolutionBundle(Draw2PartModel):
    resolved: ResolutionResult
    build_plan: BuildPlan
    dispositions: list[DispositionRecord]


# Readable compatibility aliases for call sites and external users.  The aliases
# intentionally point at one implementation so JSON schemas cannot drift.
View = DrawingView
PartExtraction = ExtractionResult
ExtractionSchema = ExtractionResult
DrawingExtraction = ExtractionResult
FeatureExtraction = Feature
DimensionExtraction = Dimension
ReviewReport = ReviewFindings


__all__ = [
    "SCHEMA_VERSION",
    "AnchorKind",
    "Arc2D",
    "ArbitrationRuling",
    "ArbitrationRulingKind",
    "AssumptionBasis",
    "BOMItem",
    "BoundingBox",
    "BuildPlan",
    "BuildStage",
    "BuildStep",
    "CandidateEvidence",
    "CrossViewLink",
    "DatumReference",
    "Dimension",
    "DimensionAnchor",
    "DimensionExtraction",
    "DimensionKind",
    "Disposition",
    "DispositionOverlay",
    "DispositionRecord",
    "DrawingView",
    "DrawingExtraction",
    "Edge",
    "EdgeTreatmentSpec",
    "EndCondition",
    "Envelope",
    "ExtractionResult",
    "ExtractionSchema",
    "Feature",
    "FeatureExtraction",
    "FeaturePlacement",
    "FeatureSize",
    "FeatureType",
    "GDTFrame",
    "HoleCallout",
    "HoleKind",
    "NotchSpec",
    "NumericObservation",
    "OCRToken",
    "PartExtraction",
    "PatternKind",
    "PatternSpec",
    "Point2D",
    "Point3D",
    "Profile2D",
    "ReferenceLine",
    "ReferencePoint",
    "ResolutionBundle",
    "ResolutionConfidence",
    "ResolutionResult",
    "ResolvedDimension",
    "ResolvedFeature",
    "ResolvedPlacement",
    "ResolvedValue",
    "ReviewFinding",
    "ReviewFindingKind",
    "ReviewFindings",
    "ReviewReport",
    "ScaleCallout",
    "Severity",
    "SlotSpec",
    "TextAnnotation",
    "TextKind",
    "ThreadSpec",
    "TitleBlock",
    "Tolerance",
    "Units",
    "Vector2D",
    "View",
    "ViewType",
]
