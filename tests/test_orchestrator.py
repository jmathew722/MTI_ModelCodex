from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

from pipeline.claude_extract import ExtractionSelection
from pipeline.config import Settings
from pipeline.io_utils import atomic_write_json, read_json
from pipeline.orchestrator import _render_stage, _resolution, run_part
from pipeline.schema import (
    DrawingExtraction,
    Feature,
    FeaturePlacement,
    FeatureSize,
    HoleCallout,
    NumericObservation,
    Point2D,
    Profile2D,
)
from pipeline.usage_log import UsageRecord, append_usage


def _extraction(part_id: str) -> dict:
    return DrawingExtraction(
        part_id=part_id,
        features=[
            Feature(
                feature_id="BASE",
                feature_type="base_profile",
                profile=Profile2D(
                    closed=True,
                    points=[
                        Point2D(x=0, y=0),
                        Point2D(x=4, y=0),
                        Point2D(x=4, y=3),
                        Point2D(x=0, y=3),
                    ],
                ),
                size=FeatureSize(
                    width=NumericObservation(value=4),
                    height=NumericObservation(value=3),
                    thickness=NumericObservation(value=0.5),
                ),
            ),
            Feature(
                feature_id="H1",
                feature_type="hole",
                placement=FeaturePlacement(
                    x=NumericObservation(value=1),
                    y=NumericObservation(value=1.25),
                ),
                hole=HoleCallout(
                    diameter=NumericObservation(value=0.25),
                    end_condition="thru_all",
                    thru=True,
                ),
            ),
        ],
    ).model_dump(mode="json")


def test_resolution_cache_rejects_a_schema_valid_tampered_build_plan(tmp_path: Path) -> None:
    part_id = "CacheIntegrityPlate"
    output = tmp_path / "output"
    output.mkdir()
    arguments = {
        "structured_spec": {},
        "arithmetic_chains": {},
        "residual_findings": [],
        "commit_mode": False,
    }

    _, original_plan, _, first_cached = _resolution(
        _extraction(part_id), output, part_id, **arguments
    )
    assert first_cached is False
    _, _, _, second_cached = _resolution(_extraction(part_id), output, part_id, **arguments)
    assert second_cached is True

    plan_path = output / f"{part_id}_build_plan.json"
    tampered = read_json(plan_path)
    tampered["build_order"][0]["operation"] = "schema-valid-but-wrong-operation"
    atomic_write_json(plan_path, tampered)

    _, recovered_plan, _, third_cached = _resolution(
        _extraction(part_id), output, part_id, **arguments
    )

    assert third_cached is False
    assert recovered_plan == original_plan
    assert read_json(plan_path) == original_plan

    (output / ".resolution_cache.json").write_text("{truncated", encoding="utf-8")
    _, recovered_again, _, corrupt_cached = _resolution(
        _extraction(part_id), output, part_id, **arguments
    )
    assert corrupt_cached is False
    assert recovered_again == original_plan


def test_corrupt_render_manifest_is_recomputed_as_a_cache_miss(tmp_path: Path) -> None:
    part = tmp_path / "RenderCachePlate"
    input_dir = part / "input"
    renders = part / "renders"
    output = part / "output"
    input_dir.mkdir(parents=True)
    renders.mkdir()
    output.mkdir()
    source = input_dir / "drawing.png"
    Image.new("RGB", (160, 120), "white").save(source)
    (output / "render_manifest.json").write_text("{truncated", encoding="utf-8")
    settings = Settings(
        parts_dir=tmp_path,
        anthropic_api_key=None,
        openai_api_key=None,
        enable_solidworks_build=False,
    )

    render_paths, manifest, source_kind = _render_stage(part, [source], renders, output, settings)

    assert source_kind == "rendered"
    assert render_paths and all(path.is_file() for path in render_paths)
    assert read_json(output / "render_manifest.json") == manifest


def test_local_pipeline_from_immutable_extraction(tmp_path: Path) -> None:
    part_id = "GoldenPlate"
    part = tmp_path / part_id
    for name in ("input", "renders", "output"):
        (part / name).mkdir(parents=True)
    image = Image.new("RGB", (640, 480), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((80, 80, 560, 400), outline="black", width=4)
    draw.ellipse((185, 230, 215, 260), outline="black", width=3)
    image.save(part / "input" / "01_front.png")
    atomic_write_json(part / "output" / f"{part_id}_extraction.json", _extraction(part_id))
    stale_amended = part / "output" / f"{part_id}_extraction_amended.json"
    atomic_write_json(stale_amended, {**_extraction(part_id), "part_name": "STALE"})
    (part / "output" / f"{part_id}.SLDPRT").write_bytes(b"prior-user-part")
    (part / "output" / f"{part_id}.STL").write_bytes(b"prior-user-stl")
    append_usage(
        part / "output" / "usage_log.txt",
        UsageRecord(
            provider="anthropic",
            stage="S1",
            model="historical-model",
            input_tokens=999,
            cost_usd=0.25,
            run_id="historical-run",
        ),
    )

    settings = Settings(
        parts_dir=tmp_path,
        anthropic_api_key=None,
        openai_api_key=None,
        enable_solidworks_build=False,
    )
    events: list[dict] = []
    result = run_part(
        part_id,
        {"reuse_extraction": True, "allow_unbound_extraction_reuse": True},
        events.append,
        settings,
    )

    assert result["status"] == "READY_WITH_OPEN_ITEMS"
    assert Path(result["prevalidation_stl"]).is_file()
    assert (part / "output" / f"{part_id}_build_plan.json").is_file()
    assert (part / "output" / f"{part_id}_engineering_review.txt").is_file()
    assert (part / "output" / f"{part_id}_macros.zip").is_file()
    assert {event["stage"] for event in events} == {f"S{index}" for index in range(8)}
    state = read_json(part / "output" / "pipeline_state.json")
    assert state["status"] == "READY_WITH_OPEN_ITEMS"
    assert state["active_extraction_artifact"] == f"{part_id}_extraction.json"
    assert state["active_extraction"]["kind"] == "raw"
    assert state["stale_amended_extraction_removed"] is True
    assert result["active_extraction_artifact"] == f"{part_id}_extraction.json"
    assert not stale_amended.exists()
    assert result["sldprt"] is None and result["stl"] is None
    stale_cad = list((part / "output" / "_stale_cad_artifacts").glob("*"))
    assert len(stale_cad) == 1
    assert (stale_cad[0] / f"{part_id}.SLDPRT").read_bytes() == b"prior-user-part"
    assert (stale_cad[0] / f"{part_id}.STL").read_bytes() == b"prior-user-stl"
    assert result["usage_history"]["records"] == result["usage"]["records"] + 1
    assert (
        round(result["usage_history"]["total_cost_usd"] - result["usage"]["total_cost_usd"], 8)
        == 0.25
    )


def test_existing_solidworks_session_refusal_becomes_manual_handoff(
    tmp_path: Path, monkeypatch
) -> None:
    part_id = "SafeSessionPlate"
    part = tmp_path / part_id
    for name in ("input", "renders", "output"):
        (part / name).mkdir(parents=True)
    Image.new("RGB", (320, 240), "white").save(part / "input" / "01_front.png")
    atomic_write_json(part / "output" / f"{part_id}_extraction.json", _extraction(part_id))

    refused = {
        "status": "existing_session_refused",
        "part_id": part_id,
        "automated": False,
        "owned_session": False,
        "process_id": 4242,
        "sldprt_path": None,
        "stl_path": None,
        "feature_results": [],
        "measurements": None,
        "errors": [],
        "warnings": ["Pre-existing SOLIDWORKS session detected."],
    }
    monkeypatch.setattr(
        "pipeline.sw_direct.run_direct_solidworks_build",
        lambda *args, **kwargs: refused,
    )
    monkeypatch.setattr(
        "pipeline.orchestrator.run_solidworks_build",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("unsafe macro automation fallback was invoked")
        ),
    )
    settings = Settings(
        parts_dir=tmp_path,
        anthropic_api_key=None,
        openai_api_key=None,
        enable_solidworks_build=True,
    )

    result = run_part(
        part_id,
        {"reuse_extraction": True, "allow_unbound_extraction_reuse": True},
        settings=settings,
    )
    state = read_json(part / "output" / "pipeline_state.json")
    macro_result = read_json(part / "output" / "macros" / "logs" / "macro_result.json")

    assert result["status"] == "READY_WITH_OPEN_ITEMS"
    assert state["stages"]["S6"]["status"] == "flagged"
    assert state["stages"]["S6"]["details"]["direct_status"] == "existing_session_refused"
    assert "manual macro handoff" in state["stages"]["S6"]["message"].lower()
    assert macro_result["status"] == "manual_required"
    assert macro_result["direct_status"] == "existing_session_refused"
    assert macro_result["macro_archive"].endswith(f"{part_id}_macros.zip")
    assert "left the existing SOLIDWORKS session untouched" in macro_result["manual_instructions"]


def test_versioned_s1_artifact_remains_active_with_request_provenance(
    tmp_path: Path, monkeypatch
) -> None:
    part_id = "VersionedActivePlate"
    part = tmp_path / part_id
    for name in ("input", "renders", "output"):
        (part / name).mkdir(parents=True)
    Image.new("RGB", (640, 480), "white").save(part / "input" / "01_front.png")
    canonical_path = part / "output" / f"{part_id}_extraction.json"
    canonical = _extraction(part_id)
    atomic_write_json(canonical_path, canonical)
    (part / "output" / "extraction_source.json").write_text("{truncated", encoding="utf-8")
    versioned = {
        **canonical,
        "part_name": "request-keyed-result",
        "views": [
            {
                "view_id": "front",
                "view_type": "front",
                "bounding_box": {"x_min": 0.1, "y_min": 0.1, "x_max": 0.5, "y_max": 0.9},
            },
            {
                "view_id": "right",
                "view_type": "side",
                "bounding_box": {"x_min": 0.55, "y_min": 0.1, "x_max": 0.9, "y_max": 0.9},
            },
        ],
    }
    cache_key = "a" * 64
    version_path = part / "output" / "extractions" / f"{part_id}_extraction_{cache_key}.json"
    atomic_write_json(version_path, versioned)
    provenance = {
        "cache_key": cache_key,
        "input_hash": "render-request-hash",
        "must_meet_hash": "spec-hash",
        "prompt_version": "prompt-v2",
        "prompt_hash": "prompt-hash",
        "model": "claude-test",
        "schema_hash": "schema-hash",
    }
    monkeypatch.setattr(
        "pipeline.orchestrator.select_extraction",
        lambda *args, **kwargs: ExtractionSelection(
            extraction=versioned,
            artifact_path=version_path,
            canonical_path=canonical_path,
            kind="versioned",
            source="provider",
            cache_key=cache_key,
            provenance=provenance,
        ),
    )

    def fake_review(part_dir, render_paths, extraction, ocr, **kwargs):
        findings = [
            {
                "id": "RV-crop",
                "kind": "value_mismatch",
                "claude_said": "1.0",
                "evidence": "crop-relative discrepancy",
                "view_id": "right",
                "region": [0.1, 0.2, 0.3, 0.4],
                "severity": "warning",
            }
        ]
        atomic_write_json(part_dir / "output" / "review_findings.json", findings)
        return {"status": "flagged", "findings": findings}

    monkeypatch.setattr("pipeline.orchestrator.review_extraction", fake_review)
    settings = Settings(
        parts_dir=tmp_path,
        anthropic_api_key=None,
        openai_api_key=None,
        enable_solidworks_build=False,
    )

    result = run_part(part_id, {"reuse_extraction": False}, settings=settings)

    artifact = f"extractions/{version_path.name}"
    state = read_json(part / "output" / "pipeline_state.json")
    source = read_json(part / "output" / "extraction_source.json")
    arbitration = read_json(part / "output" / "arbitration_log.json")
    review_findings = read_json(part / "output" / "review_findings.json")
    render_manifest = read_json(part / "output" / "render_manifest.json")
    source_render_id = Path(render_manifest["render_paths"][0]).stem
    assert read_json(canonical_path) == canonical
    assert result["active_extraction_artifact"] == artifact
    assert state["active_extraction"]["kind"] == "versioned"
    assert state["active_extraction"]["provenance"]["cache_key"] == cache_key
    assert source["active"]["artifact"] == artifact
    assert source["versions"][cache_key]["artifact"] == artifact
    assert "canonical" not in source
    assert "input_hash" not in source
    assert arbitration["base_extraction_artifact"] == artifact
    assert arbitration["active_extraction_artifact"] == artifact
    assert review_findings[0]["region"] == [0.585, 0.26, 0.655, 0.42]
    assert review_findings[0]["source_view_id"] == source_render_id
    assert review_findings[0]["logical_view_id"] == "right"
    assert review_findings[0]["coordinate_frame"] == "source_render_normalized"
    assert arbitration["residual_findings"][0]["region"] == review_findings[0]["region"]


def test_direct_cad_is_hash_bound_and_promoted_only_after_s7(tmp_path: Path, monkeypatch) -> None:
    part_id = "ProvenancePlate"
    part = tmp_path / part_id
    for name in ("input", "renders", "output"):
        (part / name).mkdir(parents=True)
    Image.new("RGB", (320, 240), "white").save(part / "input" / "01_front.png")
    atomic_write_json(part / "output" / f"{part_id}_extraction.json", _extraction(part_id))

    def direct_build(_plan, output_dir, **_kwargs):
        output = Path(output_dir)
        sldprt = output / f"{part_id}.SLDPRT"
        stl = output / f"{part_id}.STL"
        sldprt.write_bytes(b"current-direct-part")
        stl.write_bytes(b"current-direct-stl")
        return {
            "status": "passed",
            "part_id": part_id,
            "automated": True,
            "sldprt_path": str(sldprt),
            "stl_path": str(stl),
            "feature_results": [],
            "errors": [],
            "warnings": [],
        }

    def verified(_plan, stl_path, output_dir, **_kwargs):
        report = Path(output_dir) / f"{part_id}_feature_verification.json"
        atomic_write_json(report, {"status": "passed", "checks": []})
        return SimpleNamespace(
            report_path=report,
            as_dict=lambda: {
                "status": "passed",
                "report_path": str(report),
                "stl_path": str(stl_path),
                "checks": [],
                "errors": [],
                "warnings": [],
            },
        )

    monkeypatch.setattr(
        "pipeline.sw_direct.run_direct_solidworks_build",
        direct_build,
    )
    monkeypatch.setattr("pipeline.orchestrator.verify_model", verified)
    settings = Settings(
        parts_dir=tmp_path,
        anthropic_api_key=None,
        openai_api_key=None,
        enable_solidworks_build=True,
    )

    result = run_part(
        part_id,
        {"reuse_extraction": True, "allow_unbound_extraction_reuse": True},
        settings=settings,
    )

    provenance = read_json(part / "output" / "cad_artifact_provenance.json")
    assert result["sldprt"].endswith(f"{part_id}.SLDPRT")
    assert result["stl"].endswith(f"{part_id}.STL")
    assert provenance["run_id"] == result["run_id"]
    assert (
        provenance["build_plan_hash"]
        == read_json(part / "output" / f"{part_id}_build_plan.json")["deterministic_hash"]
    )
    assert provenance["prevalidation_stl"]["provisional"] is True
    assert provenance["final_stl"]["verified"] is True
    assert provenance["final_stl"]["verification_status"] == "passed"

    monkeypatch.setattr(
        "pipeline.orchestrator.mark_cad_artifact_verification",
        lambda *args, **kwargs: None,
    )
    unbound = run_part(part_id, {"reuse_extraction": True}, settings=settings)
    assert unbound["status"] == "FAILED"
    assert unbound["stl"] is None and unbound["sldprt"] is None
    assert unbound["stages"]["S7"]["status"] == "failed"
