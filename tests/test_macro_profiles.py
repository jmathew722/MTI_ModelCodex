from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from pipeline.codex_macrogen import MacroGenerationError, generate_macro_package
from pipeline.config import Settings
from pipeline.macro_echo import MacroEchoError, echo_check


def _settings(tmp_path: Path) -> Settings:
    return Settings(parts_dir=tmp_path, openai_api_key=None, anthropic_api_key=None)


def _profile(points: list[tuple[float, float]], **updates) -> dict:
    result = {
        "closed": True,
        "points": [{"x": x, "y": y} for x, y in points],
        "arcs": [],
        "circles": [],
    }
    result.update(updates)
    return result


def _base(profile: dict | None = None) -> dict:
    return {
        "step_number": 1,
        "feature_id": "BASE",
        "feature_type": "base_profile",
        "operation": "extrude_base_solid",
        "key_values": {"profile": profile} if profile else {},
        "placement": {},
    }


def _plan(*steps: dict) -> dict:
    return {
        "part_id": "ProfilePlate",
        "envelope": {"width": 4.0, "height": 3.0, "thickness": 0.5, "units": "in"},
        "build_order": list(steps),
    }


def _manifest(part: Path) -> dict:
    return json.loads((part / "output" / "macros" / "manifest.json").read_text("utf-8"))


def _record(manifest: dict, source_feature_id: str) -> dict:
    return next(
        item for item in manifest["files"] if item.get("source_feature_id") == source_feature_id
    )


def test_blind_rectangle_uses_plan_depth_and_base_offset(tmp_path: Path) -> None:
    part = tmp_path / "ProfilePlate"
    cut = {
        "step_number": 2,
        "feature_id": "CUT1",
        "feature_type": "cut",
        "operation": "cut_profile",
        "key_values": {"size.width": 0.8, "size.height": 0.6, "size.depth": 0.2},
        "placement": {"x": 2.0, "y": 1.5},
        "end_condition": None,
    }
    plan = _plan(_base(), cut)
    generate_macro_package(part, plan, settings=_settings(tmp_path))

    record = _record(_manifest(part), "CUT1")
    fragment = record["fragments"][0]
    assert fragment["template"] == "rectangle_cut_blind.vba.tmpl"
    assert fragment["literals"] == {
        "x": "1.6",
        "y": "1.2",
        "width": "0.8",
        "height": "0.6",
        "depth": "0.2",
        "base_thickness": "0.5",
    }
    macro = (part / "output" / "macros" / record["name"]).read_text("utf-8")
    assert 'D2P_CutBlind(swModel, CDbl("0.2") * INCH_TO_M, CDbl("0.5") * INCH_TO_M)' in macro

    changed = copy.deepcopy(plan)
    changed["build_order"][1]["end_condition"] = "thru_all"
    with pytest.raises(MacroEchoError):
        echo_check(
            part / "output" / "macros",
            part / "output" / "macros" / "manifest.json",
            build_plan=changed,
        )


def test_notch_remains_through_without_explicit_blind_condition(tmp_path: Path) -> None:
    part = tmp_path / "ProfilePlate"
    notch = {
        "step_number": 2,
        "feature_id": "N1",
        "feature_type": "notch",
        "operation": "cut_edge_notch",
        "key_values": {"notch.span": 0.8, "notch.depth": 0.4},
        "placement": {"x_min": 0.0, "y_min": 1.0, "x_max": 0.4, "y_max": 1.8},
        "end_condition": None,
    }
    blind_notch = copy.deepcopy(notch)
    blind_notch.update({"step_number": 3, "feature_id": "N2", "end_condition": "blind"})
    blind_notch["key_values"]["size.depth"] = 0.15
    generate_macro_package(part, _plan(_base(), notch, blind_notch), settings=_settings(tmp_path))

    manifest = _manifest(part)
    fragment = _record(manifest, "N1")["fragments"][0]
    assert fragment["template"] == "rectangle_cut_through.vba.tmpl"
    assert "depth" not in fragment["literals"]
    explicit_blind = _record(manifest, "N2")["fragments"][0]
    assert explicit_blind["template"] == "rectangle_cut_blind.vba.tmpl"
    assert explicit_blind["literals"]["height"] == "0.8"
    assert explicit_blind["literals"]["depth"] == "0.15"


def test_blind_straight_slot_uses_dotted_center_angle_and_depth(tmp_path: Path) -> None:
    part = tmp_path / "ProfilePlate"
    slot = {
        "step_number": 2,
        "feature_id": "S1",
        "feature_type": "slot",
        "operation": "cut_slot",
        "key_values": {
            "slot.center.x": 2.0,
            "slot.center.y": 1.5,
            "slot.length": 1.0,
            "slot.width": 0.25,
            "slot.depth": 0.2,
            "slot.angle": 90.0,
        },
        "placement": {},
        "end_condition": "blind",
    }
    plan = _plan(_base(), slot)
    generate_macro_package(part, plan, settings=_settings(tmp_path))

    fragment = _record(_manifest(part), "S1")["fragments"][0]
    assert fragment["template"] == "slot_cut_blind.vba.tmpl"
    assert float(fragment["literals"]["x1"]) == pytest.approx(2.0)
    assert float(fragment["literals"]["y1"]) == pytest.approx(1.0)
    assert float(fragment["literals"]["x2"]) == pytest.approx(2.0)
    assert float(fragment["literals"]["y2"]) == pytest.approx(2.0)
    assert fragment["literals"]["depth"] == "0.2"
    assert fragment["literals"]["base_thickness"] == "0.5"

    changed = copy.deepcopy(plan)
    changed["build_order"][1]["key_values"]["slot.depth"] = 0.3
    with pytest.raises(MacroEchoError):
        echo_check(
            part / "output" / "macros",
            part / "output" / "macros" / "manifest.json",
            build_plan=changed,
        )


def test_unknown_slot_without_depth_is_hard_gated(tmp_path: Path) -> None:
    slot = {
        "step_number": 2,
        "feature_id": "S_UNKNOWN",
        "feature_type": "slot",
        "operation": "cut_slot",
        "key_values": {
            "slot.center.x": 2.0,
            "slot.center.y": 1.5,
            "slot.length": 1.0,
            "slot.width": 0.25,
        },
        "placement": {},
        "end_condition": "unknown",
    }
    with pytest.raises(MacroGenerationError, match="gates rejected"):
        generate_macro_package(
            tmp_path / "ProfilePlate",
            _plan(_base(), slot),
            settings=_settings(tmp_path),
        )


def test_polygon_base_cut_boss_and_rectangular_boss_use_fixed_templates(
    tmp_path: Path,
) -> None:
    part = tmp_path / "ProfilePlate"
    base_profile = _profile([(0, 0), (4, 0), (4, 3), (2, 1.5), (0, 3)])
    cut_profile = _profile([(0.5, 0.5), (1.2, 0.5), (0.8, 1.1)])
    boss_profile = _profile([(2.5, 1.8), (3.2, 1.8), (2.85, 2.4)])
    plan = _plan(
        _base(base_profile),
        {
            "step_number": 2,
            "feature_id": "CUT-1",
            "feature_type": "cut",
            "operation": "cut_profile",
            "key_values": {"profile": cut_profile, "size.depth": 0.2},
            "placement": {},
            "end_condition": None,
        },
        {
            "step_number": 3,
            "feature_id": "BOSS-POLY",
            "feature_type": "boss",
            "operation": "extrude_boss",
            "key_values": {"profile": boss_profile, "size.depth": 0.25},
            "placement": {},
        },
        {
            "step_number": 4,
            "feature_id": "BOSS-RECT",
            "feature_type": "boss",
            "operation": "extrude_boss",
            "key_values": {"size.width": 0.8, "size.height": 0.6, "size.depth": 0.3},
            "placement": {"x": 1.8, "y": 2.2},
        },
    )
    generate_macro_package(part, plan, settings=_settings(tmp_path))
    manifest = _manifest(part)

    base_record = _record(manifest, "BASE")
    assert [item["template"] for item in base_record["fragments"]] == (
        ["profile_sketch_begin.vba.tmpl"]
        + ["profile_line.vba.tmpl"] * 5
        + ["profile_base_end.vba.tmpl"]
    )
    cut_record = _record(manifest, "CUT-1")
    assert cut_record["fragments"][-1]["template"] == "profile_cut_blind_end.vba.tmpl"
    assert cut_record["fragments"][-1]["literals"] == {
        "depth": "0.2",
        "base_thickness": "0.5",
    }
    boss_record = _record(manifest, "BOSS-POLY")
    assert boss_record["fragments"][-1]["template"] == "profile_boss_end.vba.tmpl"
    assert boss_record["fragments"][-1]["literals"] == {
        "boss_height": "0.25",
        "base_thickness": "0.5",
    }
    rectangular_boss = _record(manifest, "BOSS-RECT")["fragments"][0]
    assert rectangular_boss["template"] == "rectangle_boss.vba.tmpl"
    assert rectangular_boss["literals"] == {
        "x": "1.4",
        "y": "1.9",
        "width": "0.8",
        "profile_height": "0.6",
        "boss_height": "0.3",
        "base_thickness": "0.5",
    }

    changed = copy.deepcopy(plan)
    changed["build_order"][1]["key_values"]["profile"]["points"][1]["x"] = 1.3
    with pytest.raises(MacroEchoError):
        echo_check(
            part / "output" / "macros",
            part / "output" / "macros" / "manifest.json",
            build_plan=changed,
        )


def test_explicit_through_polygon_cut_selects_through_finish(tmp_path: Path) -> None:
    part = tmp_path / "ProfilePlate"
    cut = {
        "step_number": 2,
        "feature_id": "CUT-THRU",
        "feature_type": "cut",
        "operation": "cut_profile",
        "key_values": {
            "profile": _profile([(0.5, 0.5), (1.2, 0.5), (0.8, 1.1)]),
            "size.depth": 0.2,
        },
        "placement": {},
        "end_condition": "thru_all",
    }
    generate_macro_package(part, _plan(_base(), cut), settings=_settings(tmp_path))

    record = _record(_manifest(part), "CUT-THRU")
    assert record["fragments"][-1]["template"] == "profile_cut_through_end.vba.tmpl"
    assert record["fragments"][-1]["literals"] == {}


def test_missing_polygon_segment_fails_independent_sequence_gate(tmp_path: Path) -> None:
    part = tmp_path / "ProfilePlate"
    plan = _plan(_base(_profile([(0, 0), (4, 0), (2, 3)])))
    generate_macro_package(part, plan, settings=_settings(tmp_path))
    manifest = _manifest(part)
    record = _record(manifest, "BASE")
    removed = record["fragments"].pop(2)
    macro_path = part / "output" / "macros" / record["name"]
    text = macro_path.read_text("utf-8").replace(removed["text"], "")
    macro_path.write_text(text, encoding="utf-8", newline="\n")
    record["canonical_sha256"] = hashlib.sha256(text.encode()).hexdigest()

    report = echo_check(
        part / "output" / "macros",
        manifest,
        build_plan=plan,
        enforce=False,
    )
    assert any(issue["code"] == "profile_fragment_sequence_mismatch" for issue in report["issues"])


@pytest.mark.parametrize(
    "profile",
    [
        _profile([(0, 0), (4, 0), (2, 3)], closed=False),
        _profile([(0, 0), (4, 0), (2, 3)], arcs=[{"kind": "arc"}]),
        _profile([(0, 0), (4, 0), (2, 3)], circles=[1.0]),
        _profile([(0, 0), (4, 3), (0, 3), (4, 0)]),
    ],
)
def test_unsupported_or_invalid_profiles_remain_hard_gated(tmp_path: Path, profile: dict) -> None:
    with pytest.raises(MacroGenerationError, match="gates rejected"):
        generate_macro_package(
            tmp_path / "ProfilePlate",
            _plan(_base(profile)),
            settings=_settings(tmp_path),
        )
