from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from pipeline.claude_extract import ExtractionUnavailable, select_extraction
from pipeline.config import Settings
from pipeline.io_utils import atomic_write_json, read_json
from pipeline.orchestrator import (
    _canonicalize_review_findings,
    _findings_for_crop_frames,
    _prepare_review_views,
)
from pipeline.schema import Dimension, DrawingExtraction


class _FakeMessages:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        value = float(len(self.calls))
        payload = DrawingExtraction(
            part_id="VersionedPlate",
            dimensions=[Dimension(dimension_id="D1", value=value)],
        ).model_dump(mode="json")
        return SimpleNamespace(
            content=[
                SimpleNamespace(
                    type="tool_use",
                    name="submit_drawing_extraction",
                    input=payload,
                )
            ],
            usage=SimpleNamespace(
                input_tokens=10,
                output_tokens=5,
                cache_read_input_tokens=0,
            ),
        )


def _settings(tmp_path: Path, *, model: str = "claude-test-a") -> Settings:
    return Settings(
        parts_dir=tmp_path,
        anthropic_api_key="test-key",
        openai_api_key=None,
        claude_model=model,
    )


def test_nonreuse_extractions_are_request_keyed_and_never_overwrite_canonical(
    tmp_path: Path, monkeypatch
) -> None:
    part = tmp_path / "VersionedPlate"
    (part / "output").mkdir(parents=True)
    render = part / "render.png"
    Image.new("RGB", (200, 120), "white").save(render)
    messages = _FakeMessages()
    client = SimpleNamespace(messages=messages)

    first = select_extraction(
        part,
        [render],
        must_meet_spec="width <= 4",
        settings=_settings(tmp_path),
        client=client,
        input_hash="input-a",
        run_id="run-1",
    )
    canonical_path = part / "output" / "VersionedPlate_extraction.json"
    canonical = canonical_path.read_bytes()

    exact = select_extraction(
        part,
        [render],
        must_meet_spec="width <= 4",
        settings=_settings(tmp_path),
        client=client,
        input_hash="input-a",
        run_id="run-2",
    )
    changed_spec = select_extraction(
        part,
        [render],
        must_meet_spec="width <= 5",
        settings=_settings(tmp_path),
        client=client,
        input_hash="input-a",
        run_id="run-3",
    )
    changed_model = select_extraction(
        part,
        [render],
        must_meet_spec="width <= 5",
        settings=_settings(tmp_path, model="claude-test-b"),
        client=client,
        input_hash="input-a",
        run_id="run-4",
    )
    monkeypatch.setattr("pipeline.claude_extract.PROMPT_VERSION", "test-prompt-v-next")
    changed_prompt = select_extraction(
        part,
        [render],
        must_meet_spec="width <= 5",
        settings=_settings(tmp_path, model="claude-test-b"),
        client=client,
        input_hash="input-a",
        run_id="run-5",
    )
    changed_input = select_extraction(
        part,
        [render],
        must_meet_spec="width <= 5",
        settings=_settings(tmp_path, model="claude-test-b"),
        client=client,
        input_hash="input-b",
        run_id="run-6",
    )

    assert len(messages.calls) == 5
    assert first.kind == exact.kind == "versioned"
    assert exact.source == "version_cache"
    assert exact.artifact_path == first.artifact_path
    assert (
        len(
            {
                first.cache_key,
                changed_spec.cache_key,
                changed_model.cache_key,
                changed_prompt.cache_key,
                changed_input.cache_key,
            }
        )
        == 5
    )
    assert canonical_path.read_bytes() == canonical
    assert read_json(canonical_path)["dimensions"][0]["value"] == 1.0
    assert read_json(changed_input.artifact_path)["dimensions"][0]["value"] == 5.0

    reused = select_extraction(
        part,
        [render],
        must_meet_spec="a deliberately different spec",
        reuse_existing=True,
        settings=_settings(tmp_path, model="claude-test-c"),
        client=client,
        input_hash="input-a",
    )
    assert reused.kind == "raw"
    assert reused.artifact_path == canonical_path
    assert reused.extraction["dimensions"][0]["value"] == 1.0
    assert len(messages.calls) == 5


def test_nonreuse_does_not_silently_fall_back_to_unkeyed_canonical(tmp_path: Path) -> None:
    part = tmp_path / "VersionedPlate"
    output = part / "output"
    output.mkdir(parents=True)
    render = part / "render.png"
    Image.new("RGB", (100, 100), "white").save(render)
    canonical = DrawingExtraction(part_id=part.name).model_dump(mode="json")
    atomic_write_json(output / f"{part.name}_extraction.json", canonical)

    with pytest.raises(ExtractionUnavailable, match="no extraction matches"):
        select_extraction(
            part,
            [render],
            reuse_existing=False,
            settings=Settings(
                parts_dir=tmp_path,
                anthropic_api_key=None,
                openai_api_key=None,
            ),
            input_hash="new-input",
        )


def test_unbound_crash_window_canonical_cannot_be_reused_for_changed_input(
    tmp_path: Path,
) -> None:
    part = tmp_path / "VersionedPlate"
    output = part / "output"
    output.mkdir(parents=True)
    render = part / "render.png"
    Image.new("RGB", (100, 100), "white").save(render)
    canonical = DrawingExtraction(part_id=part.name).model_dump(mode="json")
    atomic_write_json(output / f"{part.name}_extraction.json", canonical)

    with pytest.raises(ExtractionUnavailable, match="no trustworthy input binding"):
        select_extraction(
            part,
            [render],
            reuse_existing=True,
            settings=Settings(
                parts_dir=tmp_path,
                anthropic_api_key=None,
                openai_api_key=None,
            ),
            input_hash="changed-input",
        )


def test_synthetic_legacy_assumed_current_record_is_not_a_trustworthy_binding(
    tmp_path: Path,
) -> None:
    part = tmp_path / "VersionedPlate"
    output = part / "output"
    output.mkdir(parents=True)
    render = part / "render.png"
    Image.new("RGB", (100, 100), "white").save(render)
    canonical_path = output / f"{part.name}_extraction.json"
    atomic_write_json(
        canonical_path,
        DrawingExtraction(part_id=part.name).model_dump(mode="json"),
    )
    atomic_write_json(
        output / "extraction_source.json",
        {
            "input_hash": "current-input",
            "canonical": {
                "artifact": canonical_path.name,
                "input_hash": "current-input",
                "provenance_status": "legacy_artifact_assumed_current",
            },
        },
    )

    with pytest.raises(ExtractionUnavailable, match="no trustworthy input binding"):
        select_extraction(
            part,
            [render],
            reuse_existing=True,
            settings=Settings(
                parts_dir=tmp_path,
                anthropic_api_key=None,
                openai_api_key=None,
            ),
            input_hash="current-input",
        )


def test_wrong_part_provider_and_canonical_payloads_are_rejected(tmp_path: Path) -> None:
    part = tmp_path / "CorrectPart"
    output = part / "output"
    output.mkdir(parents=True)
    render = part / "render.png"
    Image.new("RGB", (100, 100), "white").save(render)
    messages = _FakeMessages()

    with pytest.raises(ExtractionUnavailable, match="does not match workspace"):
        select_extraction(
            part,
            [render],
            settings=_settings(tmp_path),
            client=SimpleNamespace(messages=messages),
            input_hash="input-a",
        )
    assert not (output / "CorrectPart_extraction.json").exists()

    wrong = DrawingExtraction(part_id="DifferentPart").model_dump(mode="json")
    atomic_write_json(output / "CorrectPart_extraction.json", wrong)
    with pytest.raises(ExtractionUnavailable, match="does not match workspace"):
        select_extraction(
            part,
            [render],
            reuse_existing=True,
            allow_unbound_reuse=True,
            settings=Settings(
                parts_dir=tmp_path,
                anthropic_api_key=None,
                openai_api_key=None,
            ),
            input_hash="input-a",
        )


def test_version_cache_repairs_missing_canonical_after_interrupted_publication(
    tmp_path: Path,
) -> None:
    part = tmp_path / "VersionedPlate"
    (part / "output").mkdir(parents=True)
    render = part / "render.png"
    Image.new("RGB", (100, 100), "white").save(render)
    messages = _FakeMessages()
    client = SimpleNamespace(messages=messages)
    settings = _settings(tmp_path)

    first = select_extraction(
        part,
        [render],
        settings=settings,
        client=client,
        input_hash="stable-input",
    )
    canonical = first.canonical_path
    expected = first.extraction
    canonical.unlink()

    recovered = select_extraction(
        part,
        [render],
        settings=settings,
        client=client,
        input_hash="stable-input",
    )

    assert recovered.source == "version_cache"
    assert recovered.canonical_path == canonical
    assert read_json(canonical) == expected
    assert len(messages.calls) == 1


def test_tampered_extraction_caches_are_recomputed_without_overwriting_canonical(
    tmp_path: Path,
) -> None:
    part = tmp_path / "VersionedPlate"
    (part / "output").mkdir(parents=True)
    render = part / "render.png"
    Image.new("RGB", (100, 100), "white").save(render)
    messages = _FakeMessages()
    client = SimpleNamespace(messages=messages)
    settings = _settings(tmp_path)

    first = select_extraction(
        part,
        [render],
        settings=settings,
        client=client,
        input_hash="stable-input",
    )
    canonical_before = first.canonical_path.read_bytes()
    replacement = DrawingExtraction(
        part_id=part.name,
        dimensions=[Dimension(dimension_id="WRONG", value=999.0)],
    ).model_dump(mode="json")
    request_cache = part / "output" / ".extraction_cache" / f"{first.cache_key}.json"
    atomic_write_json(first.artifact_path, replacement)
    atomic_write_json(request_cache, replacement)

    recovered = select_extraction(
        part,
        [render],
        settings=settings,
        client=client,
        input_hash="stable-input",
    )

    assert recovered.source == "provider"
    assert recovered.extraction["dimensions"][0]["value"] == 2.0
    assert len(messages.calls) == 2
    assert first.canonical_path.read_bytes() == canonical_before


def test_source_sheet_regions_are_remapped_for_view_crops_without_mutating_s1(
    tmp_path: Path,
) -> None:
    source = tmp_path / "front.png"
    renders = tmp_path / "renders"
    renders.mkdir()
    Image.new("RGB", (1000, 500), "white").save(source)
    extraction = {
        "part_id": "CropPlate",
        "views": [
            {
                "view_id": "front",
                "view_type": "front",
                "bounding_box": {"x_min": 0.1, "y_min": 0.1, "x_max": 0.5, "y_max": 0.9},
            },
            {
                "view_id": "right side",
                "view_type": "right",
                "bounding_box": {"x_min": 0.55, "y_min": 0.1, "x_max": 0.9, "y_max": 0.9},
            },
        ],
        "dimensions": [
            {
                "dimension_id": "D-front",
                "value": 1.0,
                "source_view_id": "front",
                "region": {"x_min": 0.2, "y_min": 0.3, "x_max": 0.3, "y_max": 0.4},
                "candidate_evidence": [
                    {
                        "value": 1.0,
                        "source_view_id": "front",
                        "region": {
                            "x_min": 0.2,
                            "y_min": 0.3,
                            "x_max": 0.3,
                            "y_max": 0.4,
                        },
                    }
                ],
            },
            {
                "dimension_id": "D-sheet",
                "value": 2.0,
                "region": {"x_min": 0.01, "y_min": 0.02, "x_max": 0.08, "y_max": 0.08},
            },
        ],
        "features": [],
    }
    immutable = copy.deepcopy(extraction)

    review_paths, review, frames = _prepare_review_views([source], extraction, renders)

    assert extraction == immutable
    assert len(review_paths) == 3
    assert review_paths[0].stem.startswith("__full_sheet_")
    assert Image.open(source).size == (1000, 500)
    assert Image.open(frames["front"]["path"]).size == (400, 400)
    assert frames["right side"]["review_view_id"] == "right_side"
    assert review["views"][0]["bounding_box"] == {
        "x_min": 0.0,
        "y_min": 0.0,
        "x_max": 1.0,
        "y_max": 1.0,
    }
    dimension = review["dimensions"][0]
    assert dimension["source_view_id"] == "front"
    assert dimension["region"] == {
        "x_min": 0.25,
        "y_min": 0.25,
        "x_max": 0.5,
        "y_max": 0.375,
    }
    assert dimension["candidate_evidence"][0]["region"] == dimension["region"]
    assert review["dimensions"][1]["source_view_id"] == review_paths[0].stem

    findings = _findings_for_crop_frames(
        [{"id": "RV-1", "view_id": "right_side", "region": [0.1, 0.2, 0.3, 0.4]}],
        frames,
    )
    assert findings[0]["view_id"] == "right_side"
    assert findings[0]["source_view_id"] == "right side"
    assert findings[0]["region"] == [0.1, 0.2, 0.3, 0.4]

    canonical_findings = _canonicalize_review_findings(
        findings,
        frames,
        source_render=source,
        full_sheet_render=review_paths[0],
    )
    assert canonical_findings[0]["region"] == [0.585, 0.26, 0.655, 0.42]
    assert canonical_findings[0]["source_view_id"] == "front"
    assert canonical_findings[0]["view_id"] == "front"
    assert canonical_findings[0]["logical_view_id"] == "right side"
    assert canonical_findings[0]["crop_view_id"] == "right_side"
    assert canonical_findings[0]["coordinate_frame"] == "source_render_normalized"


def test_multi_render_findings_keep_their_own_source_frame(tmp_path: Path) -> None:
    front = tmp_path / "front.png"
    side = tmp_path / "side.png"
    front.write_bytes(b"front")
    side.write_bytes(b"side")

    canonical = _canonicalize_review_findings(
        [
            {"id": "side-finding", "view_id": "side", "region": [0.1, 0.2, 0.3, 0.4]},
            {"id": "unknown-finding", "view_id": "invented", "region": [0, 0, 1, 1]},
        ],
        {},
        source_render=front,
        full_sheet_render=front,
        render_lookup={"front": front, "side": side},
    )

    assert canonical[0]["view_id"] == "side"
    assert canonical[0]["source_view_id"] == "side"
    assert canonical[0]["source_render"] == "side.png"
    assert canonical[0]["region"] == [0.1, 0.2, 0.3, 0.4]
    assert canonical[0]["coordinate_frame"] == "source_render_normalized"
    assert canonical[1]["view_id"] == "invented"
    assert canonical[1]["coordinate_frame"] == "unresolved_source_render"
    assert "region" not in canonical[1]
    assert "source_render" not in canonical[1]
