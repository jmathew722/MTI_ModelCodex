from __future__ import annotations

import json
import time
from pathlib import Path

from pipeline.sw_build import (
    current_cad_artifact,
    mark_cad_artifact_verification,
    retire_prior_cad_artifacts,
    run_solidworks_build,
)


def test_source_only_macro_handoff_does_not_start_solidworks(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    (macros / "RUN_ALL.vba").write_text("Option Explicit\n", encoding="utf-8")
    calls: list[str] = []

    def forbidden_com_factory(progid: str):
        calls.append(progid)
        raise AssertionError("source-only handoff must not open SOLIDWORKS")

    result = run_solidworks_build(
        {
            "part_id": "SourceOnly",
            "envelope": {"width": 2.0, "height": 1.0, "thickness": 0.25},
            "build_order": [],
        },
        macros,
        tmp_path / "output",
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=forbidden_com_factory,
    )

    assert result.status == "manual_required"
    assert result.automated is False
    assert calls == []
    assert "source-only VBA requires manual import" in result.warnings[0]


def test_unproven_existing_cad_is_preserved_but_never_accepted(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    output = tmp_path / "output"
    macros.mkdir()
    output.mkdir()
    part = output / "Legacy.SLDPRT"
    stl = output / "Legacy.STL"
    part.write_bytes(b"old-user-part")
    stl.write_bytes(b"old-user-stl")

    result = run_solidworks_build(
        {"part_id": "Legacy", "build_order": []},
        macros,
        output,
        platform_name="Windows",
    )

    assert result.status == "manual_required"
    assert result.sldprt_path is None and result.stl_path is None
    assert "not proven current" in result.warnings[0]
    assert part.read_bytes() == b"old-user-part"
    assert stl.read_bytes() == b"old-user-stl"


def test_fresh_external_cad_is_bound_then_promoted_only_by_s7(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    output = tmp_path / "output"
    macros.mkdir()
    output.mkdir()
    context = {
        "run_id": "run-current",
        "input_hash": "input-current",
        "build_plan_hash": "plan-current",
        "artifact_epoch_ns": time.time_ns(),
    }
    part = output / "External.SLDPRT"
    stl = output / "External.STL"
    part.write_bytes(b"new-user-part")
    stl.write_bytes(b"new-user-stl")

    result = run_solidworks_build(
        {"part_id": "External", "build_order": []},
        macros,
        output,
        provenance=context,
        platform_name="Windows",
    )

    assert result.status == "completed_external"
    provenance = json.loads((output / "cad_artifact_provenance.json").read_text())
    assert provenance["run_id"] == context["run_id"]
    assert provenance["input_hash"] == context["input_hash"]
    assert provenance["build_plan_hash"] == context["build_plan_hash"]
    assert provenance["final_stl"]["verified"] is False
    assert current_cad_artifact(output, context=context, kind="stl") == stl
    assert current_cad_artifact(output, context=context, kind="stl", require_verified=True) is None

    report = output / "External_feature_verification.json"
    report.write_text('{"status":"passed"}', encoding="utf-8")
    mark_cad_artifact_verification(
        output,
        context=context,
        status="passed",
        verification_report=report,
    )
    assert current_cad_artifact(output, context=context, kind="stl", require_verified=True) == stl


def test_prior_cad_is_safely_retired_with_hash_manifest(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    (output / "Part.SLDPRT").write_bytes(b"part-data")
    (output / "Part.STL").write_bytes(b"stl-data")
    (output / "prevalidation.stl").write_bytes(b"preview-data")
    (output / "cad_artifact_provenance.json").write_text("{}", encoding="utf-8")

    retirement = retire_prior_cad_artifacts(output, "run-next")

    assert len(retirement["retired"]) == 4
    assert not any(output.glob("*.stl"))
    assert not any(output.glob("*.SLDPRT"))
    archive = output / retirement["archive"]
    assert (archive / "Part.SLDPRT").read_bytes() == b"part-data"
    assert (archive / "Part.STL").read_bytes() == b"stl-data"
    assert (archive / "prevalidation.stl").read_bytes() == b"preview-data"
    assert (archive / "retirement_manifest.json").is_file()
