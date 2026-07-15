from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pipeline.prevalidate import feature_positions, prevalidate_build, summarize_build_plan


def _plan() -> dict[str, Any]:
    return {
        "part_id": "adapter_plate",
        "canonical_frame": "lower-left origin; +X right; +Y up; +Z thickness; inches",
        "envelope": {"width": 4.0, "height": 3.0, "thickness": 0.5, "units": "in"},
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
                "feature_id": "BOSS_1",
                "feature_type": "boss",
                "stage": 2,
                "operation": "extrude_boss",
                "key_values": {"size.diameter": 0.75, "size.depth": 0.25},
                "placement": {"x": 2.0, "y": 1.5},
                "disposition": "BUILT",
            },
            {
                "step_number": 3,
                "feature_id": "NOTCH_1",
                "feature_type": "notch",
                "stage": 3,
                "operation": "cut_edge_notch",
                "key_values": {"notch.depth": 0.5},
                "placement": {
                    "edge": "top",
                    "x_min": 1.0,
                    "y_min": 2.5,
                    "x_max": 2.0,
                    "y_max": 3.0,
                },
                "end_condition": "thru_all",
                "disposition": "BUILT_WITH_DERIVED_VALUE",
            },
            {
                "step_number": 4,
                "feature_id": "HOLE_1",
                "feature_type": "hole",
                "stage": 4,
                "operation": "cut_hole_plain",
                "key_values": {"hole.diameter": 0.25},
                "placement": {"x": 1.0, "y": 1.0},
                "end_condition": "thru_all",
                "disposition": "BUILT",
                "verification_expectations": {"quantity": 1},
            },
        ],
    }


class _FakeBounds:
    xmin = ymin = zmin = 0.0
    xmax = 4.0
    ymax = 3.0
    zmax = 0.75
    xlen = 4.0
    ylen = 3.0
    zlen = 0.75


class _FakeShape:
    def isValid(self) -> bool:
        return True

    def Solids(self) -> list[object]:
        return [object()]

    def Volume(self) -> float:
        return 5.9

    def BoundingBox(self) -> _FakeBounds:
        return _FakeBounds()


class _FakeWorkplane:
    operations: list[tuple[str, tuple[Any, ...]]] = []

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def _record(self, name: str, *values: Any) -> _FakeWorkplane:
        self.operations.append((name, values))
        return self

    def rect(self, *values: Any, **_kwargs: Any) -> _FakeWorkplane:
        return self._record("rect", *values)

    def circle(self, *values: Any) -> _FakeWorkplane:
        return self._record("circle", *values)

    def polyline(self, *values: Any) -> _FakeWorkplane:
        return self._record("polyline", *values)

    def close(self) -> _FakeWorkplane:
        return self._record("close")

    def slot2D(self, *values: Any) -> _FakeWorkplane:
        return self._record("slot", *values)

    def workplane(self, *values: Any, **_kwargs: Any) -> _FakeWorkplane:
        return self._record("workplane", *values)

    def loft(self, *values: Any, **_kwargs: Any) -> _FakeWorkplane:
        return self._record("loft", *values)

    def extrude(self, *values: Any) -> _FakeWorkplane:
        return self._record("extrude", *values)

    def union(self, _other: Any) -> _FakeWorkplane:
        return self._record("union")

    def cut(self, _other: Any) -> _FakeWorkplane:
        return self._record("cut")

    def val(self) -> _FakeShape:
        return _FakeShape()


class _FakeExporters:
    @staticmethod
    def export(_model: Any, path: str, **_kwargs: Any) -> None:
        Path(path).write_bytes(b"solid fake\nendsolid fake\n")


def _fake_cadquery() -> SimpleNamespace:
    _FakeWorkplane.operations.clear()
    return SimpleNamespace(Workplane=_FakeWorkplane, exporters=_FakeExporters())


def test_build_plan_summary_uses_canonical_build_order() -> None:
    summary = summarize_build_plan(_plan())

    assert summary["base"]["width"] == 4.0
    assert summary["operation_counts"] == {
        "base": 1,
        "hole": 1,
        "cut": 1,
        "boss": 1,
        "unsupported": 0,
    }
    assert summary["expected_hole_count"] == 1


def test_flattened_pattern_positions_are_expanded_without_guessing() -> None:
    record = {
        "key_values": {
            "pattern.instance_positions.0.x": 1.0,
            "pattern.instance_positions.0.y": 2.0,
            "pattern.instance_positions.1.x": 3.0,
            "pattern.instance_positions.1.y": 4.0,
        }
    }
    assert feature_positions(record) == [(1.0, 2.0), (3.0, 4.0)]


def test_missing_cadquery_returns_report_instead_of_import_crash(tmp_path: Path) -> None:
    result = prevalidate_build(_plan(), tmp_path, cq_module=False)

    assert result.status == "unavailable"
    assert result.can_continue_to_s6 is False
    assert result.stl_path is None
    report = json.loads(result.report_path.read_text(encoding="utf-8"))
    assert report["expected_hole_count"] == 1
    assert "CadQuery is not installed" in report["errors"][0]


def test_supported_geometry_builds_stl_and_watertight_report(tmp_path: Path) -> None:
    result = prevalidate_build(
        _plan(),
        tmp_path,
        cq_module=_fake_cadquery(),
        trimesh_module=False,
    )

    assert result.status == "passed"
    assert result.can_continue_to_s6 is True
    assert result.watertight is True
    assert result.expected_hole_count == result.built_hole_count == 1
    assert result.stl_path is not None and result.stl_path.read_bytes().startswith(b"solid")
    operation_names = [item[0] for item in _FakeWorkplane.operations]
    assert operation_names.count("union") >= 1
    assert operation_names.count("cut") >= 2


def test_excluded_hole_is_skipped_instead_of_cut_in_s5(tmp_path: Path) -> None:
    plan = _plan()
    hole = next(item for item in plan["build_order"] if item["feature_type"] == "hole")
    hole["disposition"] = "EXCLUDED_INCOMPLETE"
    hole["needs_human_input"] = True

    result = prevalidate_build(
        plan,
        tmp_path,
        cq_module=_fake_cadquery(),
        trimesh_module=False,
    )

    report = json.loads(result.report_path.read_text(encoding="utf-8"))
    hole_trace = next(
        item for item in report["feature_trace"] if item["feature_id"] == hole["feature_id"]
    )
    assert result.status == "flagged"
    assert report["expected_hole_count"] == 0
    assert report["built_hole_count"] == 0
    assert hole_trace["operation"] == "excluded"
    assert hole_trace["status"] == "skipped"


def test_nonstraight_slot_is_hard_gated_in_s5(tmp_path: Path) -> None:
    plan = _plan()
    plan["build_order"] = [
        plan["build_order"][0],
        {
            "feature_id": "SLOT_ARC",
            "feature_type": "slot",
            "operation": "cut_slot",
            "key_values": {
                "slot.slot_type": "arc",
                "slot.length": 1.0,
                "slot.width": 0.25,
            },
            "placement": {"x": 2.0, "y": 1.5},
            "end_condition": "thru_all",
            "disposition": "BUILT",
        },
    ]

    result = prevalidate_build(
        plan,
        tmp_path,
        cq_module=_fake_cadquery(),
        trimesh_module=False,
    )

    assert result.status == "failed"
    assert any("supports only straight slots" in error for error in result.errors)
    assert not any(name == "slot" for name, _args in _FakeWorkplane.operations)


def test_notch_depth_remains_xy_and_notch_is_through_all_in_s5(tmp_path: Path) -> None:
    plan = _plan()
    notch = plan["build_order"][2]
    notch["end_condition"] = "blind"
    plan["build_order"] = [plan["build_order"][0], notch]

    result = prevalidate_build(
        plan,
        tmp_path,
        cq_module=_fake_cadquery(),
        trimesh_module=False,
    )

    assert result.status == "passed"
    extrusion_lengths = [args[0] for name, args in _FakeWorkplane.operations if name == "extrude"]
    assert len(extrusion_lengths) == 2
    assert all(length > 0 for length in extrusion_lengths)
    assert -notch["key_values"]["notch.depth"] not in extrusion_lengths


def test_rectangular_boss_uses_size_depth_as_z_height_in_s5(tmp_path: Path) -> None:
    plan = _plan()
    boss = plan["build_order"][1]
    boss["key_values"] = {
        "size.width": 1.0,
        "size.height": 1.5,
        "size.depth": 0.2,
    }
    plan["build_order"] = [plan["build_order"][0], boss]

    result = prevalidate_build(
        plan,
        tmp_path,
        cq_module=_fake_cadquery(),
        trimesh_module=False,
    )

    assert result.status == "passed"
    extrusion_lengths = [args[0] for name, args in _FakeWorkplane.operations if name == "extrude"]
    assert extrusion_lengths == [0.5, 0.2]

    del boss["key_values"]["size.depth"]
    rejected = prevalidate_build(
        plan,
        tmp_path / "missing-z-height",
        cq_module=_fake_cadquery(),
        trimesh_module=False,
    )
    assert rejected.status == "failed"
    assert any("explicit Z height" in error for error in rejected.errors)


def test_noninch_profile_coordinates_are_not_guessed_in_s5(tmp_path: Path) -> None:
    plan = _plan()
    plan["build_order"] = [plan["build_order"][0]]
    plan["build_order"][0]["key_values"]["profile"] = {
        "closed": True,
        "units": "mm",
        "points": [{"x": 0, "y": 0}, {"x": 101.6, "y": 0}, {"x": 0, "y": 76.2}],
    }

    result = prevalidate_build(
        plan,
        tmp_path,
        cq_module=_fake_cadquery(),
        trimesh_module=False,
    )

    assert result.status == "failed"
    assert any("refusing to guess a scale" in error for error in result.errors)
