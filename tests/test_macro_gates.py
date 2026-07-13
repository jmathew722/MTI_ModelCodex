from __future__ import annotations

from pathlib import Path

import pytest

from pipeline.codex_macrogen import generate_macro_package
from pipeline.config import Settings
from pipeline.io_utils import read_json
from pipeline.macro_echo import MacroEchoError, echo_check


def simple_plan() -> dict:
    return {
        "part_id": "GoldenPlate",
        "envelope": {"width": 4.0, "height": 3.0, "thickness": 0.5, "units": "in"},
        "build_order": [
            {
                "step_number": 1,
                "feature_id": "BASE",
                "feature_type": "base_profile",
                "stage": 1,
                "operation": "create_base_solid",
                "key_values": {},
                "placement": {},
            },
            {
                "step_number": 2,
                "feature_id": "H1",
                "feature_type": "hole",
                "stage": 4,
                "operation": "cut_hole",
                "key_values": {"hole.diameter": 0.25},
                "placement": {"x": 1.0, "y": 1.25},
                "end_condition": "thru_all",
            },
        ],
    }


def test_deterministic_macro_package_passes_all_gates(tmp_path: Path) -> None:
    part = tmp_path / "GoldenPlate"
    result = generate_macro_package(
        part,
        simple_plan(),
        settings=Settings(parts_dir=tmp_path, openai_api_key=None, anthropic_api_key=None),
    )
    assert result["status"] == "pass"
    assert Path(result["archive"]).is_file()
    report = read_json(part / "output" / "GoldenPlate_audit_report.json")
    assert report["static_audit"]["status"] == "pass"
    assert report["echo_check"]["status"] == "pass"
    macro_text = (part / "output" / "macros" / "03_H1_hole.vba").read_text(encoding="utf-8")
    assert 'CDbl("0.25")' in macro_text
    assert "INCH_TO_M" in macro_text


def test_echo_gate_rejects_cross_contaminated_literal(tmp_path: Path) -> None:
    part = tmp_path / "GoldenPlate"
    generate_macro_package(
        part,
        simple_plan(),
        settings=Settings(parts_dir=tmp_path, openai_api_key=None, anthropic_api_key=None),
    )
    macro_dir = part / "output" / "macros"
    target = macro_dir / "03_H1_hole.vba"
    target.write_text(
        target.read_text(encoding="utf-8").replace(
            "D2P_LITERAL H1 diameter 0.25", "D2P_LITERAL H1 diameter 0.3"
        ),
        encoding="utf-8",
    )
    with pytest.raises(MacroEchoError):
        echo_check(macro_dir, macro_dir / "manifest.json")
