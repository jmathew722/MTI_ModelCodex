from __future__ import annotations

import pytest
from pydantic import ValidationError

from pipeline.schema import (
    BoundingBox,
    DrawingExtraction,
    Feature,
    FeatureSize,
    NumericObservation,
    Profile2D,
    TextAnnotation,
)


def test_drawing_extraction_covers_views_geometry_and_drawing_metadata() -> None:
    extraction = DrawingExtraction.model_validate(
        {
            "part_id": "BRACKET-01",
            "part_name": "Mounting bracket",
            "default_units": "inches",
            "views": [
                {
                    "id": "V-FRONT",
                    "type": "front",
                    "filename": "01_front.png",
                    "bounding_box": [0.05, 0.08, 0.62, 0.78],
                    "scale_callouts": [
                        {"raw_text": "SCALE 2:1", "drawing_units": 2, "part_units": 1}
                    ],
                },
                {
                    "id": "V-SIDE",
                    "type": "side",
                    "bounding_box": {"x_min": 0.65, "y_min": 0.08, "x_max": 0.92, "y_max": 0.78},
                },
            ],
            "dimensions": [
                {
                    "id": "D-WIDTH",
                    "kind": "linear",
                    "value": 4.0,
                    "possible_values": [4.0, 4.8, 4.8],
                    "units": "in",
                    "from_anchor": {"kind": "edge", "edge": "left"},
                    "to_anchor": {"kind": "edge", "edge": "right"},
                    "feature_ids": ["BASE"],
                    "source_view_id": "V-FRONT",
                    "region": [0.1, 0.7, 0.5, 0.76],
                    "confidence": 0.82,
                }
            ],
            "features": [
                {
                    "id": "BASE",
                    "type": "base_profile",
                    "source_view_ids": ["V-FRONT"],
                    "dimension_ids": ["D-WIDTH"],
                    "profile": {
                        "closed": True,
                        "points": [{"x": 0, "y": 0}, {"x": 4, "y": 0}, {"x": 4, "y": 2}],
                    },
                    "size": {
                        "width": {"value": 4, "possible_values": [4.8], "units": "in"},
                        "height": {"value": 2, "units": "in"},
                        "thickness": {"value": 0.25, "units": "in"},
                    },
                },
                {
                    "id": "H1",
                    "type": "hole",
                    "source_view_ids": ["V-FRONT", "V-SIDE"],
                    "placement": {"x": {"value": 1}, "y": {"value": 1}},
                    "hole": {
                        "kind": "counterbore",
                        "diameter": {"value": 0.25},
                        "counterbore_diameter": {"value": 0.5},
                        "counterbore_depth": {"value": 0.1},
                        "end_condition": "thru_all",
                        "thru": True,
                    },
                },
                {
                    "id": "P1",
                    "type": "pattern",
                    "pattern": {
                        "kind": "circular",
                        "count": {"value": 4, "units": "unitless"},
                        "bolt_circle_diameter": {"value": 3},
                        "seed_feature_ids": ["H1"],
                    },
                },
            ],
            "cross_view_links": [
                {
                    "id": "L-H1",
                    "feature_id": "H1",
                    "from_view_id": "V-FRONT",
                    "to_view_id": "V-SIDE",
                    "relationship": "same through hole",
                    "through_determination": "thru_all",
                }
            ],
            "datums": [{"id": "DAT-A", "letter": "A", "kind": "face", "feature_id": "BASE"}],
            "reference_points": [
                {"id": "RP-ORIGIN", "point": {"x": 0, "y": 0}, "semantic": "lower-left"}
            ],
            "centerlines": [{"id": "CL-1", "start": {"x": 0, "y": 1}, "end": {"x": 4, "y": 1}}],
            "symmetry_axes": [{"id": "SYM-1", "start": {"x": 2, "y": 0}, "end": {"x": 2, "y": 2}}],
            "gdt_frames": [
                {
                    "id": "GDT-1",
                    "characteristic": "position",
                    "tolerance_value": {"value": 0.01},
                    "datum_sequence": ["DAT-A"],
                    "feature_ids": ["H1"],
                }
            ],
            "text_annotations": [
                {
                    "id": "TXT-1",
                    "kind": "feature_note",
                    "text": "BREAK SHARP EDGES",
                    "feature_ids": ["BASE"],
                },
                {"id": "BAL-1", "kind": "balloon", "text": "1", "balloon_number": "1"},
            ],
            "bom_items": [{"item_number": "1", "description": "BRACKET", "quantity": 1}],
            "title_block": {
                "part_name": "Mounting bracket",
                "material": "6061-T6",
                "revision": "B",
            },
            "general_notes": ["DEBURR"],
            "overall_confidence": 0.88,
            "appears_blank": False,
            "ink_density": 0.17,
        }
    )

    assert extraction.dimensions[0].possible_values == [4.0, 4.8]
    assert extraction.features[1].hole.thru is True
    assert extraction.features[2].pattern.seed_feature_ids == ["H1"]
    assert extraction.title_block.material == "6061-T6"
    assert DrawingExtraction.model_json_schema()["type"] == "object"


def test_schema_rejects_invalid_regions_extra_keys_and_casefold_duplicate_ids() -> None:
    with pytest.raises(ValidationError, match="bounding box"):
        BoundingBox(x_min=1, y_min=0, x_max=0, y_max=1)

    with pytest.raises(ValidationError, match="Extra inputs"):
        NumericObservation(value=1, invented_geometry=99)

    base = Feature(
        feature_id="BASE",
        feature_type="base_profile",
        profile=Profile2D(closed=True),
        size=FeatureSize(thickness=NumericObservation(value=0.25)),
    )
    with pytest.raises(ValidationError, match="duplicate feature id"):
        DrawingExtraction(
            part_id="P", features=[base, base.model_copy(update={"feature_id": "base"})]
        )


def test_balloon_and_bom_text_cannot_create_phantom_geometry() -> None:
    with pytest.raises(ValidationError, match="cannot synthesize geometry"):
        TextAnnotation(
            text_id="BAL-7",
            kind="balloon",
            text="7",
            may_create_geometry=True,
        )
