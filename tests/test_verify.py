from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pipeline.review import generate_engineering_review
from pipeline.verify import parse_must_meet_constraints, verify_model


def _plan(diameter: float = 0.5) -> dict[str, Any]:
    return {
        "part_id": "verified_plate",
        "envelope": {"width": 2.0, "height": 2.0, "thickness": 0.5, "units": "in"},
        "build_order": [
            {
                "step_number": 1,
                "feature_id": "BASE",
                "feature_type": "base_profile",
                "stage": 1,
                "operation": "extrude_base_solid",
                "key_values": {"size.thickness": 0.5},
                "placement": {},
                "disposition": "BUILT",
            },
            {
                "step_number": 2,
                "feature_id": "H1",
                "feature_type": "hole",
                "stage": 4,
                "operation": "cut_hole_plain",
                "key_values": {"hole.diameter": diameter},
                "placement": {"x": 1.0, "y": 1.0},
                "end_condition": "thru_all",
                "disposition": "BUILT",
            },
        ],
        "units": "inches",
    }


class _Section:
    def __init__(self, diameter: float) -> None:
        radius = diameter / 2
        self.discrete = [
            [
                [
                    1.0 + radius * math.cos(index * 2 * math.pi / 32),
                    1.0 + radius * math.sin(index * 2 * math.pi / 32),
                    0.25,
                ]
                for index in range(33)
            ]
        ]


class _Mesh:
    is_watertight = True

    def __init__(self, measured_diameter: float, coordinate_scale: float = 1.0) -> None:
        self.measured_diameter = measured_diameter
        self.vertices = [
            [0.0, 0.0, 0.0],
            [2.0 * coordinate_scale, 2.0 * coordinate_scale, 0.5 * coordinate_scale],
        ]
        self.bounds = [list(self.vertices[0]), list(self.vertices[1])]
        self.volume = 1.9 * coordinate_scale**3

    def apply_scale(self, scale: float) -> None:
        self.vertices = [[coordinate * scale for coordinate in point] for point in self.vertices]
        self.bounds = [[coordinate * scale for coordinate in point] for point in self.bounds]
        self.volume *= scale**3
        self.measured_diameter *= scale

    def section(self, **_kwargs: Any) -> _Section:
        return _Section(self.measured_diameter)


def _fake_trimesh(measured_diameter: float, coordinate_scale: float = 1.0) -> SimpleNamespace:
    return SimpleNamespace(
        load=lambda *_args, **_kwargs: _Mesh(measured_diameter, coordinate_scale)
    )


def test_must_meet_parser_is_deterministic() -> None:
    parsed = parse_must_meet_constraints("width <= 2 in\nhole count = 1\nSURFACE FINISH 32")

    assert parsed[0]["field"] == "width"
    assert parsed[1]["field"] == "hole_count"
    assert parsed[2]["parsed"] is False


def test_missing_trimesh_is_structured_unavailable_state(tmp_path: Path) -> None:
    stl = tmp_path / "part.stl"
    stl.write_bytes(b"solid placeholder")

    result = verify_model(_plan(), stl, tmp_path, trimesh_module=False)

    assert result.status == "unavailable"
    assert result.report_path.is_file()
    assert "trimesh is not installed" in result.errors[0]


def test_trimesh_verifies_envelope_hole_and_constraint(tmp_path: Path) -> None:
    stl = tmp_path / "verified_plate.STL"
    stl.write_bytes(b"mesh supplied by fake loader")

    result = verify_model(
        _plan(),
        stl,
        tmp_path,
        must_meet_spec="width <= 2 in\nhole count = 1",
        trimesh_module=_fake_trimesh(0.5),
    )

    assert result.status == "passed"
    assert result.verdict_counts["OK"] >= 5
    assert result.verdict_counts["WRONG_SIZE"] == 0
    payload = json.loads(result.report_path.read_text(encoding="utf-8"))
    assert payload["mesh_measurements"]["extents"] == [2.0, 2.0, 0.5]


def test_excluded_hole_is_not_required_geometry_in_s7(tmp_path: Path) -> None:
    plan = _plan()
    plan["build_order"][1]["disposition"] = "EXCLUDED_INCOMPLETE"
    plan["build_order"][1]["needs_human_input"] = True
    stl = tmp_path / "verified_plate.STL"
    stl.write_bytes(b"mesh supplied by fake loader")
    mesh = _Mesh(0.5)
    mesh.section = lambda **_kwargs: SimpleNamespace(discrete=[])

    result = verify_model(
        plan,
        stl,
        tmp_path,
        trimesh_module=SimpleNamespace(load=lambda *_args, **_kwargs: mesh),
    )

    payload = json.loads(result.report_path.read_text(encoding="utf-8"))
    excluded = next(item for item in payload["checks"] if item.get("feature_id") == "H1")
    assert result.verdict_counts["MISSING"] == 0
    assert excluded["kind"] == "excluded"
    assert excluded["status"] == "SKIPPED"
    assert excluded["verdict"] == "OK"


def test_wrong_hole_size_fails_and_flows_into_read_first_review(tmp_path: Path) -> None:
    stl = tmp_path / "verified_plate.STL"
    stl.write_bytes(b"mesh supplied by fake loader")
    verification = verify_model(
        _plan(0.5),
        stl,
        tmp_path,
        trimesh_module=_fake_trimesh(0.75),
    )
    assert verification.status == "failed"
    assert verification.verdict_counts["WRONG_SIZE"] == 1

    review = generate_engineering_review(
        "verified_plate",
        tmp_path,
        verification=verification.report_path,
        prevalidation={"status": "passed", "watertight": True},
        sw_build={"status": "passed", "automated": True},
    )
    report = review.engineering_review_path.read_text(encoding="utf-8")
    learning = review.learning_report_path.read_text(encoding="utf-8")
    assert report.startswith("DRAW2PART ENGINEERING REVIEW — READ THIS FIRST")
    assert review.status == "NOT_READY"
    assert "WRONG_SIZE" in report
    assert "PASTE-READY FIXES BRIEF" in learning


@pytest.mark.parametrize(
    ("source_units", "coordinate_scale", "expected_scale"),
    [("millimeters", 25.4, 1 / 25.4), ("meters", 0.0254, 1 / 0.0254)],
)
def test_unitless_solidworks_stl_is_scaled_from_known_units(
    tmp_path: Path,
    source_units: str,
    coordinate_scale: float,
    expected_scale: float,
) -> None:
    stl = tmp_path / "verified_plate.STL"
    stl.write_bytes(b"unitless mesh supplied by fake loader")

    result = verify_model(
        _plan(),
        stl,
        tmp_path,
        trimesh_module=_fake_trimesh(0.5 * coordinate_scale, coordinate_scale),
    )

    payload = json.loads(result.report_path.read_text(encoding="utf-8"))
    measurements = payload["mesh_measurements"]
    assert result.status == "passed"
    assert measurements["inferred_stl_source_units"] == source_units
    assert math.isclose(measurements["stl_scale_to_inches"], expected_scale)
    assert measurements["extents"] == pytest.approx([2.0, 2.0, 0.5])


def test_arbitrary_stl_scale_is_not_forced_to_match(tmp_path: Path) -> None:
    stl = tmp_path / "verified_plate.STL"
    stl.write_bytes(b"arbitrarily scaled mesh supplied by fake loader")

    result = verify_model(
        _plan(),
        stl,
        tmp_path,
        trimesh_module=_fake_trimesh(3.5, 7.0),
    )

    payload = json.loads(result.report_path.read_text(encoding="utf-8"))
    assert result.status == "failed"
    assert payload["mesh_measurements"]["inferred_stl_source_units"] is None
    assert payload["mesh_measurements"]["stl_scale_to_inches"] == 1.0
    assert any("unit scale was not inferred" in warning for warning in result.warnings)
