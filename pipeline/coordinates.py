"""Canonical coordinate transforms and edge-feature invariants.

The resolved model always uses inches with a lower-left origin, +X to the
right, +Y up, and +Z through thickness.  Raster/image conventions must be
declared explicitly before they can enter that frame.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from .schema import Edge, Point2D, Units

INCH_TO_METERS = 0.0254
MM_PER_INCH = 25.4


class CoordinateInvariantError(ValueError):
    """Raised when geometry contradicts the canonical coordinate contract."""


class SourceOrigin(StrEnum):
    LOWER_LEFT = "lower_left"
    LOWER_RIGHT = "lower_right"
    UPPER_LEFT = "upper_left"
    UPPER_RIGHT = "upper_right"


def _finite(name: str, value: float) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise CoordinateInvariantError(f"{name} must be finite")
    return result


@dataclass(frozen=True, slots=True)
class Envelope2D:
    width: float
    height: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "width", _finite("width", self.width))
        object.__setattr__(self, "height", _finite("height", self.height))
        if self.width <= 0 or self.height <= 0:
            raise CoordinateInvariantError("envelope dimensions must be positive")


@dataclass(frozen=True, slots=True)
class Rect2D:
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    def __post_init__(self) -> None:
        for name in ("x_min", "y_min", "x_max", "y_max"):
            object.__setattr__(self, name, _finite(name, getattr(self, name)))
        if self.x_max <= self.x_min or self.y_max <= self.y_min:
            raise CoordinateInvariantError("rectangle must have positive width and height")

    @property
    def width(self) -> float:
        return self.x_max - self.x_min

    @property
    def height(self) -> float:
        return self.y_max - self.y_min

    @property
    def lower_left(self) -> Point2D:
        return Point2D(x=self.x_min, y=self.y_min)


@dataclass(frozen=True, slots=True)
class CanonicalFrame:
    """Part envelope expressed in the pipeline's canonical inch frame."""

    width: float
    height: float
    thickness: float

    def __post_init__(self) -> None:
        for name in ("width", "height", "thickness"):
            object.__setattr__(self, name, _finite(name, getattr(self, name)))
            if getattr(self, name) <= 0:
                raise CoordinateInvariantError(f"{name} must be positive")

    @property
    def envelope_2d(self) -> Envelope2D:
        return Envelope2D(self.width, self.height)

    def to_canonical(
        self,
        point: Point2D | Sequence[float],
        *,
        source_origin: SourceOrigin | str,
    ) -> Point2D:
        """Map a declared corner-origin convention into lower-left/+X/+Y.

        Coordinates are distances from the declared source corner.  Thus an
        upper-left image convention has +X right and +Y down; a lower-right
        convention has +X left and +Y up.  No orientation is inferred.
        """

        origin = SourceOrigin(source_origin)
        if isinstance(point, Point2D):
            x, y = point.x, point.y
        else:
            if len(point) != 2:
                raise CoordinateInvariantError("a 2D point must have two coordinates")
            x, y = point
        x = _finite("x", x)
        y = _finite("y", y)
        if x < 0 or y < 0 or x > self.width or y > self.height:
            raise CoordinateInvariantError("source point lies outside the declared envelope")

        canonical_x = (
            self.width - x
            if origin
            in {
                SourceOrigin.LOWER_RIGHT,
                SourceOrigin.UPPER_RIGHT,
            }
            else x
        )
        canonical_y = (
            self.height - y
            if origin
            in {
                SourceOrigin.UPPER_LEFT,
                SourceOrigin.UPPER_RIGHT,
            }
            else y
        )
        return Point2D(x=canonical_x, y=canonical_y)


def to_canonical_from_top_left(
    point: Point2D | Sequence[float],
    *,
    width: float,
    height: float,
) -> Point2D:
    """Explicit convenience transform for ordinary pixel coordinates."""

    # Thickness is irrelevant to a 2D transform but CanonicalFrame validates
    # its complete invariant, so use a dimensionless positive sentinel here.
    return CanonicalFrame(width, height, 1.0).to_canonical(
        point,
        source_origin=SourceOrigin.UPPER_LEFT,
    )


def translate_profile_to_lower_left(
    points: Iterable[Point2D | Sequence[float]],
) -> tuple[Point2D, ...]:
    """Translate a profile without rotating or reflecting it."""

    materialized: list[tuple[float, float]] = []
    for point in points:
        if isinstance(point, Point2D):
            x, y = point.x, point.y
        else:
            if len(point) != 2:
                raise CoordinateInvariantError("a 2D point must have two coordinates")
            x, y = point
        materialized.append((_finite("x", x), _finite("y", y)))
    if not materialized:
        raise CoordinateInvariantError("cannot translate an empty profile")
    min_x = min(point[0] for point in materialized)
    min_y = min(point[1] for point in materialized)
    return tuple(Point2D(x=x - min_x, y=y - min_y) for x, y in materialized)


def resolve_notch_anchor(
    edge: Edge | str,
    offset: float,
    span: float,
    depth: float,
    envelope: Envelope2D,
) -> Rect2D:
    """Resolve an edge notch to its canonical cut rectangle.

    ``offset`` is measured to the notch start: from the left for horizontal
    edges and from the bottom for vertical edges.  ``span`` is tangential to
    the edge and ``depth`` points inward.  This is deliberately the only locus
    of ``height - depth`` / ``width - depth`` anchor arithmetic.
    """

    resolved_edge = Edge(edge)
    offset = _finite("offset", offset)
    span = _finite("span", span)
    depth = _finite("depth", depth)
    if offset < 0:
        raise CoordinateInvariantError("notch offset cannot be negative")
    if span <= 0 or depth <= 0:
        raise CoordinateInvariantError("notch span and depth must be positive")

    if resolved_edge in {Edge.TOP, Edge.BOTTOM}:
        if offset + span > envelope.width:
            raise CoordinateInvariantError("horizontal notch exceeds envelope width")
        if depth > envelope.height:
            raise CoordinateInvariantError("notch depth exceeds envelope height")
        if resolved_edge is Edge.TOP:
            rect = Rect2D(offset, envelope.height - depth, offset + span, envelope.height)
        else:
            rect = Rect2D(offset, 0.0, offset + span, depth)
    else:
        if offset + span > envelope.height:
            raise CoordinateInvariantError("vertical notch exceeds envelope height")
        if depth > envelope.width:
            raise CoordinateInvariantError("notch depth exceeds envelope width")
        if resolved_edge is Edge.RIGHT:
            rect = Rect2D(envelope.width - depth, offset, envelope.width, offset + span)
        else:
            rect = Rect2D(0.0, offset, depth, offset + span)

    assert_edge_orientation(resolved_edge, rect, envelope)
    return rect


def assert_edge_orientation(
    edge: Edge | str | Rect2D,
    rect: Rect2D | Edge | str,
    envelope: Envelope2D,
    *,
    tolerance: float = 1e-9,
) -> None:
    """Assert that a cut rectangle touches and enters from its named edge.

    For compatibility with early callers, ``(rect, edge, envelope)`` is also
    accepted; the documented form is ``(edge, rect, envelope)``.
    """

    if isinstance(edge, Rect2D):
        edge, rect = rect, edge
    resolved_edge = Edge(edge)
    if not isinstance(rect, Rect2D):
        raise TypeError("rect must be a Rect2D")
    tolerance = _finite("tolerance", tolerance)
    if tolerance < 0:
        raise CoordinateInvariantError("tolerance cannot be negative")

    inside = (
        rect.x_min >= -tolerance
        and rect.y_min >= -tolerance
        and rect.x_max <= envelope.width + tolerance
        and rect.y_max <= envelope.height + tolerance
    )
    if not inside:
        raise CoordinateInvariantError("edge feature lies outside the envelope")

    contacts = {
        Edge.LEFT: math.isclose(rect.x_min, 0.0, abs_tol=tolerance),
        Edge.RIGHT: math.isclose(rect.x_max, envelope.width, abs_tol=tolerance),
        Edge.BOTTOM: math.isclose(rect.y_min, 0.0, abs_tol=tolerance),
        Edge.TOP: math.isclose(rect.y_max, envelope.height, abs_tol=tolerance),
    }
    if not contacts[resolved_edge]:
        raise CoordinateInvariantError(
            f"{resolved_edge.value} feature does not enter from the {resolved_edge.value} edge"
        )


def length_to_inches(value: float, units: Units | str) -> float:
    """Normalize an extracted length after candidate selection."""

    value = _finite("value", value)
    unit = Units(units)
    if unit is Units.INCH:
        return value
    if unit is Units.MILLIMETER:
        return value / MM_PER_INCH
    if unit is Units.CENTIMETER:
        return value / 2.54
    if unit is Units.METER:
        return value / INCH_TO_METERS
    raise CoordinateInvariantError(f"{unit.value} is not a length unit")


def angle_to_degrees(value: float, units: Units | str) -> float:
    value = _finite("value", value)
    unit = Units(units)
    if unit is Units.DEGREE:
        return value
    if unit is Units.RADIAN:
        return math.degrees(value)
    if unit is Units.UNITLESS:
        return value
    raise CoordinateInvariantError(f"{unit.value} is not an angular unit")


def inches_to_meters_at_vba_boundary(value: float) -> float:
    """The sole model-inch to SolidWorks-meter conversion primitive."""

    return _finite("value", value) * INCH_TO_METERS


# Short name retained for template emitters; resolution code must not call it.
inches_to_meters = inches_to_meters_at_vba_boundary


__all__ = [
    "INCH_TO_METERS",
    "MM_PER_INCH",
    "CanonicalFrame",
    "CoordinateInvariantError",
    "Edge",
    "Envelope2D",
    "Rect2D",
    "SourceOrigin",
    "angle_to_degrees",
    "assert_edge_orientation",
    "inches_to_meters",
    "inches_to_meters_at_vba_boundary",
    "length_to_inches",
    "resolve_notch_anchor",
    "to_canonical_from_top_left",
    "translate_profile_to_lower_left",
]
