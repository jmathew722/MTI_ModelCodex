from __future__ import annotations

import json
from pathlib import Path

import pytest

from pipeline.codex_macrogen import MacroGenerationError, generate_macro_package
from pipeline.config import Settings
from pipeline.macro_echo import MacroEchoError, echo_check
from pipeline.review import generate_engineering_review
from server.routes.parts import _verification_map


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        parts_dir=tmp_path,
        anthropic_api_key=None,
        openai_api_key=None,
        enable_solidworks_build=False,
    )


def _base_step(profile: dict | None = None) -> dict:
    values = {"profile": profile} if profile else {}
    return {
        "step_number": 1,
        "feature_id": "BASE",
        "feature_type": "base_profile",
        "stage": 1,
        "operation": "extrude_base_solid",
        "key_values": values,
        "placement": {},
    }


def _plan(*steps: dict) -> dict:
    return {
        "part_id": "RegressionPart",
        "envelope": {"width": 4.0, "height": 3.0, "thickness": 0.5, "units": "in"},
        "build_order": list(steps),
    }


def test_engineering_review_flattens_bounded_arbitration_rounds(tmp_path: Path) -> None:
    result = generate_engineering_review(
        "RegressionPart",
        tmp_path,
        review_findings=[
            {
                "id": "RV-1",
                "kind": "value_mismatch",
                "evidence": "OCR challenged the glyph",
                "severity": "critical",
            }
        ],
        arbitration_log={
            "run_id": "audit-run-123",
            "rounds": [
                {
                    "round": 1,
                    "rulings": [
                        {
                            "finding_id": "RV-1",
                            "ruling": "amend",
                            "reasoning": "Focused crop resolves the glyph",
                        }
                    ],
                }
            ],
        },
    )

    assert result.open_issue_count == 0
    assert "RV-1: value_mismatch → AMEND" in result.engineering_review_path.read_text(
        encoding="utf-8"
    )
    history = tmp_path / "run_history" / "audit-run-123_RegressionPart_learning_loop.txt"
    assert history.read_bytes() == result.learning_report_path.read_bytes()


def test_verification_map_links_s7_checks_to_build_rows() -> None:
    mapped = _verification_map(
        {"checks": [{"check_id": "H1", "feature_id": "H1", "verdict": "OK"}]}
    )
    assert mapped["H1"]["verdict"] == "OK"


def test_echo_compares_geometry_against_original_build_plan(tmp_path: Path) -> None:
    part = tmp_path / "RegressionPart"
    plan = _plan(
        _base_step(),
        {
            "step_number": 2,
            "feature_id": "H1",
            "feature_type": "hole",
            "stage": 4,
            "operation": "cut_hole_plain",
            "key_values": {"hole.diameter": 0.25},
            "placement": {"x": 1.0, "y": 1.25},
            "end_condition": "thru_all",
        },
    )
    generate_macro_package(part, plan, settings=_settings(tmp_path))
    changed = {**plan, "build_order": [dict(item) for item in plan["build_order"]]}
    changed["build_order"][1] = {
        **changed["build_order"][1],
        "key_values": {"hole.diameter": 0.375},
    }

    with pytest.raises(MacroEchoError):
        echo_check(
            part / "output" / "macros",
            part / "output" / "macros" / "manifest.json",
            build_plan=changed,
        )


def test_arc_bearing_profile_remains_hard_gated_from_macro(tmp_path: Path) -> None:
    curved_profile = {
        "closed": True,
        "points": [{"x": 0, "y": 0}, {"x": 4, "y": 0}, {"x": 2, "y": 3}],
        "arcs": [{"start": {"x": 0, "y": 0}, "end": {"x": 4, "y": 0}}],
        "circles": [],
    }
    with pytest.raises(MacroGenerationError, match="gates rejected"):
        generate_macro_package(
            tmp_path / "RegressionPart",
            _plan(_base_step(curved_profile)),
            settings=_settings(tmp_path),
        )


def test_boss_and_blind_hole_macros_use_base_offset_geometry(tmp_path: Path) -> None:
    part = tmp_path / "RegressionPart"
    plan = _plan(
        _base_step(),
        {
            "step_number": 2,
            "feature_id": "B1",
            "feature_type": "boss",
            "stage": 2,
            "operation": "extrude_boss",
            "key_values": {"size.diameter": 0.75, "size.height": 0.25},
            "placement": {"x": 2.0, "y": 1.5},
        },
        {
            "step_number": 3,
            "feature_id": "H1",
            "feature_type": "hole",
            "stage": 4,
            "operation": "cut_hole_plain",
            "key_values": {"hole.diameter": 0.2, "hole.depth": 0.3},
            "placement": {"x": 1.0, "y": 1.0},
            "end_condition": "blind",
        },
    )
    generate_macro_package(part, plan, settings=_settings(tmp_path))
    macros = list((part / "output" / "macros").glob("*.vba"))
    boss = next(path.read_text(encoding="utf-8") for path in macros if "_B1_" in path.name)
    blind = next(path.read_text(encoding="utf-8") for path in macros if "_H1_" in path.name)
    helpers = (part / "output" / "macros" / "00_setup.vba").read_text(encoding="utf-8")

    assert '(CDbl("0.5") + CDbl("0.25")) * INCH_TO_M' in boss
    assert 'D2P_CutBlind(swModel, CDbl("0.3") * INCH_TO_M, CDbl("0.5") * INCH_TO_M)' in blind
    assert "False, 3, startOffsetM, False, False" in helpers


def test_macro_expands_resolver_dotted_instance_positions(tmp_path: Path) -> None:
    part = tmp_path / "RegressionPart"
    plan = _plan(
        _base_step(),
        {
            "step_number": 2,
            "feature_id": "H_PATTERNED",
            "feature_type": "hole",
            "stage": 4,
            "operation": "cut_hole_plain",
            "key_values": {
                "hole.diameter": 0.2,
                "pattern.instance_positions.0.x": 1.0,
                "pattern.instance_positions.0.y": 1.0,
                "pattern.instance_positions.1.x": 3.0,
                "pattern.instance_positions.1.y": 2.0,
            },
            "placement": {},
            "end_condition": "thru_all",
        },
    )

    result = generate_macro_package(part, plan, settings=_settings(tmp_path))

    assert result["status"] == "pass"
    manifest = json.loads(
        (part / "output" / "macros" / "manifest.json").read_text(encoding="utf-8")
    )
    hole_file = next(item for item in manifest["files"] if item.get("feature_id") == "H_PATTERNED")
    assert len(hole_file["fragments"]) == 2
