from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline.codex_macrogen import MacroGenerationError, generate_macro_package
from pipeline.config import Settings
from pipeline.io_utils import read_json
from pipeline.macro_echo import MacroEchoError, echo_check


class _FakeClaudeMessages:
    def __init__(self, package_findings: list[dict] | None = None) -> None:
        self.calls: list[dict] = []
        self.package_findings = package_findings or []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        tool_name = kwargs["tool_choice"]["name"]
        if tool_name == "submit_macro_assembly_review":
            prompt = json.loads(kwargs["messages"][0]["content"])
            payload = {
                "file_text": prompt["valid_fallback"],
                "fragments": [
                    {"fragment_id": item["id"], "used_exactly": True}
                    for item in prompt["filled_fragments"]
                ],
                "notes": [],
            }
        else:
            payload = {"findings": self.package_findings}
        return SimpleNamespace(
            content=[
                SimpleNamespace(type="tool_use", name=tool_name, input=payload),
            ],
            usage=SimpleNamespace(
                input_tokens=12,
                output_tokens=4,
                cache_read_input_tokens=0,
            ),
        )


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
    assert 'Val("0.25")' in macro_text
    assert "CDbl(" not in macro_text
    assert "INCH_TO_M" in macro_text
    run_all = (part / "output" / "macros" / "RUN_ALL.vba").read_text(encoding="utf-8")
    helpers = (part / "output" / "macros" / "00_setup.vba").read_text(encoding="utf-8")
    assert "Public Sub main()" in run_all
    assert 'Err.Raise Err.Number, "RUN_ALL.main"' in run_all
    assert "MsgBox" not in run_all
    assert "GetBodies2(0, False)" in helpers
    assert "FeatureExtrusion3 returned Nothing" in helpers
    assert "swFeature.GetTypeName2" in helpers
    assert "swFeature.Select2(False, 0)" in helpers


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


def test_claude_is_used_for_advisory_macro_review_without_an_openai_key(
    tmp_path: Path,
) -> None:
    part = tmp_path / "GoldenPlate"
    messages = _FakeClaudeMessages()
    result = generate_macro_package(
        part,
        simple_plan(),
        settings=Settings(
            parts_dir=tmp_path,
            openai_api_key=None,
            anthropic_api_key="test-anthropic-key",
            claude_model="claude-test",
        ),
        client=SimpleNamespace(messages=messages),
        run_id="macro-run",
    )

    manifest = read_json(part / "output" / "macros" / "manifest.json")
    assert len(messages.calls) == 3
    assert {call["model"] for call in messages.calls} == {"claude-test"}
    assert manifest["advisory_provider"] == "anthropic"
    assert manifest["entry_point"] == {"module": "RUN_ALL", "procedure": "main"}
    assert all(item["provider"] == "anthropic" for item in manifest["assembly"])
    assert result["codex_review"]["status"] == "pass"
    assert result["codex_review"]["provider"] == "anthropic"
    usage = (part / "output" / "usage_log.txt").read_text(encoding="utf-8")
    assert "anthropic\tS4-assemble\tclaude-test" in usage
    assert "anthropic\tS4-package-review\tclaude-test" in usage


def test_late_unsupported_feature_fails_before_any_paid_advisory_call(
    tmp_path: Path,
) -> None:
    part = tmp_path / "GoldenPlate"
    baseline = generate_macro_package(
        part,
        simple_plan(),
        settings=Settings(parts_dir=tmp_path, openai_api_key=None, anthropic_api_key=None),
    )
    archive_before = Path(baseline["archive"]).read_bytes()
    macro_before = (part / "output" / "macros" / "02_BASE_base.vba").read_bytes()
    unsupported = simple_plan()
    unsupported["build_order"].append(
        {
            "step_number": 3,
            "feature_id": "P1",
            "feature_type": "pattern",
            "stage": 5,
            "operation": "circular_pattern",
            "key_values": {},
            "placement": {},
        }
    )
    messages = _FakeClaudeMessages()

    with pytest.raises(MacroGenerationError, match="gates rejected"):
        generate_macro_package(
            part,
            unsupported,
            settings=Settings(
                parts_dir=tmp_path,
                openai_api_key=None,
                anthropic_api_key="test-anthropic-key",
            ),
            client=SimpleNamespace(messages=messages),
        )

    assert messages.calls == []
    assert Path(baseline["archive"]).read_bytes() == archive_before
    assert (part / "output" / "macros" / "02_BASE_base.vba").read_bytes() == macro_before


def test_advisory_error_finding_flags_but_does_not_override_mechanical_gates(
    tmp_path: Path,
) -> None:
    messages = _FakeClaudeMessages(
        [
            {
                "file": "00_setup.vba",
                "severity": "error",
                "concern": "Advisory concern for human review",
                "recommendation": "Inspect before production use",
            }
        ]
    )
    result = generate_macro_package(
        tmp_path / "GoldenPlate",
        simple_plan(),
        settings=Settings(
            parts_dir=tmp_path,
            openai_api_key=None,
            anthropic_api_key="test-anthropic-key",
        ),
        client=SimpleNamespace(messages=messages),
    )

    assert result["status"] == "pass"
    assert result["codex_review"]["status"] == "flagged"
    assert Path(result["archive"]).is_file()


def test_excluded_feature_is_recorded_but_never_emits_or_runs_geometry(tmp_path: Path) -> None:
    plan = simple_plan()
    plan["build_order"][1]["disposition"] = "PHANTOM_RECLASSIFIED"
    plan["build_order"][1]["needs_human_input"] = True
    part = tmp_path / "GoldenPlate"

    result = generate_macro_package(
        part,
        plan,
        settings=Settings(parts_dir=tmp_path, openai_api_key=None, anthropic_api_key=None),
        run_id="excluded-run",
    )

    macro_dir = part / "output" / "macros"
    manifest = read_json(macro_dir / "manifest.json")
    run_all = (macro_dir / "RUN_ALL.vba").read_text(encoding="utf-8")
    assert result["status"] == "pass"
    assert manifest["excluded_steps"] == [
        {
            "feature_id": "H1",
            "source_feature_id": "H1",
            "status": "SKIPPED",
            "reason": "needs_human_input is true",
            "disposition": "PHANTOM_RECLASSIFIED",
        }
    ]
    assert not list(macro_dir.glob("*_H1_*.vba"))
    assert "D2P_H1" not in run_all
    assert all(item.get("feature_id") != "H1" for item in manifest["files"])


def test_advisory_failure_opens_circuit_after_one_provider_call(tmp_path: Path) -> None:
    class _UnavailableMessages:
        def __init__(self) -> None:
            self.calls = 0

        def create(self, **_kwargs):
            self.calls += 1
            raise TimeoutError("provider unavailable")

    messages = _UnavailableMessages()
    result = generate_macro_package(
        tmp_path / "GoldenPlate",
        simple_plan(),
        settings=Settings(
            parts_dir=tmp_path,
            openai_api_key=None,
            anthropic_api_key="test-anthropic-key",
            strict_gate=False,
        ),
        client=SimpleNamespace(messages=messages),
    )

    manifest = read_json(tmp_path / "GoldenPlate" / "output" / "macros" / "manifest.json")
    assert result["status"] == "pass"
    assert messages.calls == 1
    assert [item["status"] for item in manifest["assembly"]] == [
        "fallback",
        "skipped_circuit_open",
    ]
    assert result["codex_review"]["status"] == "skipped"
    assert "circuit opened" in result["codex_review"]["reason"].lower()


def test_advisory_calls_are_bounded_and_reserve_package_review(tmp_path: Path) -> None:
    messages = _FakeClaudeMessages()
    result = generate_macro_package(
        tmp_path / "GoldenPlate",
        simple_plan(),
        settings=Settings(
            parts_dir=tmp_path,
            openai_api_key=None,
            anthropic_api_key="test-anthropic-key",
            claude_model="claude-test",
            macro_advisory_max_calls=2,
        ),
        client=SimpleNamespace(messages=messages),
    )

    manifest = read_json(tmp_path / "GoldenPlate" / "output" / "macros" / "manifest.json")
    tool_names = [call["tool_choice"]["name"] for call in messages.calls]
    assert result["status"] == "pass"
    assert tool_names == ["submit_macro_assembly_review", "submit_macro_package_review"]
    assert [item["status"] for item in manifest["assembly"]] == [
        "advisory_exact_match",
        "skipped_call_budget",
    ]
    assert manifest["advisory_call_budget"] == {"maximum": 2, "used": 2}
    assert result["codex_review"]["status"] == "pass"
