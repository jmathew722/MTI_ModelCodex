from __future__ import annotations

import math

import pytest

from pipeline.coordinates import (
    CanonicalFrame,
    CoordinateInvariantError,
    Envelope2D,
    Rect2D,
    SourceOrigin,
    assert_edge_orientation,
    inches_to_meters_at_vba_boundary,
    length_to_inches,
    resolve_notch_anchor,
    to_canonical_from_top_left,
    translate_profile_to_lower_left,
)
from pipeline.schema import Edge, Point2D


@pytest.mark.parametrize(
    ("edge", "expected"),
    [
        (Edge.TOP, Rect2D(2, 8, 5, 10)),
        (Edge.BOTTOM, Rect2D(2, 0, 5, 2)),
        (Edge.LEFT, Rect2D(0, 2, 2, 5)),
        (Edge.RIGHT, Rect2D(8, 2, 10, 5)),
    ],
)
def test_notch_anchor_all_four_edges(edge: Edge, expected: Rect2D) -> None:
    assert resolve_notch_anchor(edge, 2, 3, 2, Envelope2D(10, 10)) == expected


def test_edge_orientation_guard_rejects_top_bottom_inversion() -> None:
    envelope = Envelope2D(10, 10)
    bottom_notch = resolve_notch_anchor("bottom", 2, 3, 2, envelope)
    with pytest.raises(CoordinateInvariantError, match="top"):
        assert_edge_orientation("top", bottom_notch, envelope)

    top_notch = resolve_notch_anchor("top", 2, 3, 2, envelope)
    with pytest.raises(CoordinateInvariantError, match="bottom"):
        assert_edge_orientation(top_notch, "bottom", envelope)


@pytest.mark.parametrize(
    ("offset", "span", "depth"),
    [(-1, 1, 1), (0, 0, 1), (0, 1, 0), (9, 2, 1), (0, 1, 11)],
)
def test_notch_values_are_rejected_never_clamped(offset: float, span: float, depth: float) -> None:
    with pytest.raises(CoordinateInvariantError):
        resolve_notch_anchor("top", offset, span, depth, Envelope2D(10, 10))


def test_explicit_image_to_canonical_transform_never_guesses_orientation() -> None:
    frame = CanonicalFrame(width=100, height=50, thickness=2)
    assert frame.to_canonical((10, 5), source_origin=SourceOrigin.LOWER_LEFT) == Point2D(x=10, y=5)
    assert frame.to_canonical((10, 5), source_origin=SourceOrigin.UPPER_LEFT) == Point2D(x=10, y=45)
    assert frame.to_canonical((10, 5), source_origin=SourceOrigin.UPPER_RIGHT) == Point2D(
        x=90, y=45
    )
    assert to_canonical_from_top_left((20, 10), width=100, height=50) == Point2D(x=20, y=40)


def test_profile_translation_preserves_orientation_and_unit_boundaries() -> None:
    translated = translate_profile_to_lower_left([(4, 7), (6, 7), (6, 8)])
    assert translated == (Point2D(x=0, y=0), Point2D(x=2, y=0), Point2D(x=2, y=1))
    assert math.isclose(length_to_inches(25.4, "mm"), 1.0)
    assert math.isclose(inches_to_meters_at_vba_boundary(1.0), 0.0254)
