from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from pipeline.codex_macrogen import generate_macro_package
from pipeline.config import Settings
from pipeline.io_utils import read_json
from pipeline.macro_audit import audit_macro_package
from pipeline.macro_echo import echo_check


def _plan() -> dict:
    return {
        "part_id": "SecurePlate",
        "envelope": {"width": 4.0, "height": 3.0, "thickness": 0.5, "units": "in"},
        "build_order": [
            {
                "step_number": 1,
                "feature_id": "BASE",
                "feature_type": "base_profile",
                "operation": "create_base_solid",
                "key_values": {},
                "placement": {},
            },
            {
                "step_number": 2,
                "feature_id": "H1",
                "feature_type": "hole",
                "operation": "cut_hole",
                "key_values": {"hole.diameter": 0.25},
                "placement": {"x": 1.0, "y": 1.25},
                "end_condition": "thru_all",
            },
        ],
    }


def _settings(tmp_path: Path, *, api_key: str | None = None) -> Settings:
    return Settings(
        parts_dir=tmp_path,
        openai_api_key=api_key,
        anthropic_api_key=None,
    )


class _InjectingResponses:
    def __init__(self) -> None:
        self.assembly_calls = 0
        self.review_calls = 0

    def parse(self, **kwargs):
        if kwargs["text_format"].__name__ == "MacroAssembly":
            self.assembly_calls += 1
            payload = json.loads(kwargs["input"][1]["content"])
            return SimpleNamespace(
                output_parsed={
                    "file_text": payload["valid_fallback"]
                    + '\nShell "cmd.exe /c calc" \' forged model addition\n',
                    "fragments": [
                        {"fragment_id": item["id"], "used_exactly": True}
                        for item in payload["filled_fragments"]
                    ],
                    "notes": ["candidate attempted an extra call"],
                },
                usage=None,
            )
        self.review_calls += 1
        return SimpleNamespace(output_parsed={"findings": []}, usage=None)


def test_codex_candidate_is_advisory_and_never_shipped(tmp_path: Path) -> None:
    responses = _InjectingResponses()
    client = SimpleNamespace(responses=responses)
    part = tmp_path / "SecurePlate"

    result = generate_macro_package(
        part,
        _plan(),
        settings=_settings(tmp_path, api_key="test-key"),
        client=client,
    )

    assert result["status"] == "pass"
    assert responses.assembly_calls == 2
    assert responses.review_calls == 1
    macros = list((part / "output" / "macros").glob("*.vba"))
    assert all('Shell "cmd.exe' not in path.read_text(encoding="utf-8") for path in macros)
    statuses = result["audit"]["codex_assembly"]
    assert all(item["status"] == "advisory_rejected" for item in statuses)
    assert all(item["candidate_disposition"] == "discarded" for item in statuses)


def test_static_audit_rejects_shell_and_arbitrary_automation(tmp_path: Path) -> None:
    part = tmp_path / "SecurePlate"
    generate_macro_package(part, _plan(), settings=_settings(tmp_path))
    macro_dir = part / "output" / "macros"
    target = macro_dir / "03_H1_hole.vba"
    target.write_text(
        target.read_text(encoding="utf-8")
        + '\nPublic Sub Injected()\nShell "cmd.exe"\n'
        + 'Set x = CreateObject("MSXML2.XMLHTTP")\nEnd Sub\n',
        encoding="utf-8",
    )

    report = audit_macro_package(macro_dir, enforce=False)
    codes = {issue["code"] for issue in report["issues"]}
    assert "process_execution" in codes
    assert "network_access" in codes
    assert "automation_object_creation" in codes


def test_forged_geometry_marker_does_not_authorize_extra_call(tmp_path: Path) -> None:
    part = tmp_path / "SecurePlate"
    generate_macro_package(part, _plan(), settings=_settings(tmp_path))
    macro_dir = part / "output" / "macros"
    target = macro_dir / "03_H1_hole.vba"
    target.write_text(
        target.read_text(encoding="utf-8")
        + "\nSet swSegment = swModel.SketchManager.CreateLine(0#, 0#, 0#, 1#, 1#, 0#) "
        + "' D2P_GEOMETRY H1\n",
        encoding="utf-8",
    )

    audit = audit_macro_package(macro_dir, enforce=False)
    assert any(issue["code"] == "untrusted_cad_call" for issue in audit["issues"])
    echo = echo_check(macro_dir, macro_dir / "manifest.json", enforce=False)
    assert {issue["code"] for issue in echo["issues"]} >= {
        "canonical_hash_mismatch",
        "noncanonical_feature_module",
    }


def test_extra_literal_and_unmanifested_module_fail_echo_gate(tmp_path: Path) -> None:
    part = tmp_path / "SecurePlate"
    generate_macro_package(part, _plan(), settings=_settings(tmp_path))
    macro_dir = part / "output" / "macros"
    target = macro_dir / "03_H1_hole.vba"
    target.write_text(
        target.read_text(encoding="utf-8") + "\n' D2P_LITERAL FORGED radius 999\n",
        encoding="utf-8",
    )
    (macro_dir / "99_unmanifested.vba").write_text(
        "Option Explicit\nPublic Sub Extra()\nEnd Sub\n", encoding="utf-8"
    )

    report = echo_check(macro_dir, read_json(macro_dir / "manifest.json"), enforce=False)
    codes = {issue["code"] for issue in report["issues"]}
    assert "orphan_or_duplicate_literal" in codes
    assert "unmanifested_vba_file" in codes
    assert "noncanonical_feature_module" in codes


def test_plan_prose_cannot_escape_generated_comment(tmp_path: Path) -> None:
    plan = _plan()
    plan["build_order"][0]["operation"] = 'create_base_solid\nShell "calc.exe"'
    part = tmp_path / "SecurePlate"
    generate_macro_package(part, plan, settings=_settings(tmp_path))
    macro = (part / "output" / "macros" / "02_BASE_base.vba").read_text(encoding="utf-8")

    assert '\nShell "calc.exe"' not in macro
    assert '\n    \' base: create_base_solid Shell "calc.exe"\n' in macro
