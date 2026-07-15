from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from pipeline.claude_extract import SYSTEM_PROMPT, _content
from pipeline.config import Settings
from pipeline.geometry_evidence import load_geometry_evidence
from pipeline.ingest import (
    UnsupportedInputError,
    create_part_workspace,
    ingest_bytes,
    sanitize_part_id,
    save_upload,
)
from pipeline.orchestrator import _render_stage
from pipeline.render import (
    RENDER_PIPELINE_VERSION,
    RenderError,
    RenderSettings,
    convert_dwg_to_dxf,
    detect_view_role,
    normalize_raster,
    render_edrawings,
    render_pdf,
)
from server.routes.upload import _write_render_manifest


def test_workspace_is_safe_and_created_immediately(tmp_path: Path) -> None:
    workspace = create_part_workspace("../../CON", tmp_path / "parts")

    assert workspace.part_id == "CON_part"
    assert workspace.input_dir.is_dir()
    assert workspace.renders_dir.is_dir()
    assert workspace.output_dir.is_dir()
    assert workspace.root.resolve().is_relative_to((tmp_path / "parts").resolve())
    assert sanitize_part_id("gear bracket rev A") == "gear_bracket_rev_A"


def test_upload_is_verbatim_hash_idempotent_and_never_overwritten(tmp_path: Path) -> None:
    raw = b"\x00original\r\nbytes\xff"
    result = ingest_bytes("../Bracket Drawing.PDF", raw, tmp_path / "parts")
    item = result.files[0]

    assert item.path.read_bytes() == raw
    assert item.stored_name == "Bracket_Drawing.pdf"
    retried = save_upload(result.workspace, "Bracket Drawing.PDF", raw)
    assert retried.path == item.path
    assert retried.reused_existing is True

    changed = save_upload(result.workspace, "Bracket Drawing.PDF", b"different")
    assert changed.path.name == "Bracket_Drawing_2.pdf"
    assert item.path.read_bytes() == raw


def test_unsupported_upload_is_rejected_before_write(tmp_path: Path) -> None:
    workspace = create_part_workspace("part", tmp_path)
    with pytest.raises(UnsupportedInputError):
        save_upload(workspace, "payload.exe", b"not a drawing")
    assert list(workspace.input_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("01_widget.png", "front"),
        ("widget right view.jpg", "right"),
        ("widget_isometric_front.png", "isometric"),
        ("drawing.pdf", "full"),
    ],
)
def test_view_role_detection(filename: str, expected: str) -> None:
    assert detect_view_role(filename) == expected


def test_extraction_prompt_requires_an_explicit_base_profile_closure_state() -> None:
    normalized = " ".join(SYSTEM_PROMPT.split())
    assert "Every base_profile feature must include a profile object" in normalized
    assert "coordinates may remain empty rather than being invented" in normalized


def test_oda_conversion_uses_argument_vector_and_verified_output(tmp_path: Path) -> None:
    source = tmp_path / "source.dwg"
    source.write_bytes(b"verbatim dwg")
    executable = tmp_path / "ODAFileConverter.exe"
    executable.write_bytes(b"placeholder")
    target = tmp_path / "render" / "source.dxf"
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_runner(command: list[str], **kwargs: object) -> SimpleNamespace:
        calls.append((command, kwargs))
        output_dir = Path(command[2])
        (output_dir / "source.dxf").write_text("0\nEOF\n", encoding="ascii")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    converted = convert_dwg_to_dxf(
        source,
        target,
        oda_converter=executable,
        runner=fake_runner,
    )

    assert converted.read_text(encoding="ascii") == "0\nEOF\n"
    assert calls[0][1]["shell"] is False
    assert calls[0][0][0] == str(executable.resolve())


def test_edrawings_non_windows_is_clear_manual_state(tmp_path: Path) -> None:
    source = tmp_path / "drawing.edrw"
    source.write_bytes(b"original stays in input")

    result = render_edrawings(source, tmp_path / "renders", platform_name="Linux")

    assert result.status == "manual_required"
    assert "export a PDF" in (result.manual_instructions or "")
    assert source.read_bytes() == b"original stays in input"


def test_pdf_render_is_capped_for_provider_and_browser_safety(tmp_path: Path) -> None:
    import fitz

    source = tmp_path / "oversized-sheet.pdf"
    document = fitz.open()
    document.new_page(width=1440, height=1080)
    document.save(source)
    document.close()

    result = render_pdf(
        source,
        tmp_path / "renders",
        settings=RenderSettings(
            max_image_long_edge=512,
            pdf_dpi_steps=(300,),
            cap_pdf_long_edge=True,
        ),
    )

    artifact = result.renders[0]
    assert max(artifact.width or 0, artifact.height or 0) <= 512


def test_pdf_page_limit_fails_before_rendering_unbounded_input(tmp_path: Path) -> None:
    import fitz

    source = tmp_path / "too-many-pages.pdf"
    document = fitz.open()
    document.new_page()
    document.new_page()
    document.save(source)
    document.close()

    with pytest.raises(RenderError, match="configured safety limit is 1"):
        render_pdf(
            source,
            tmp_path / "renders",
            settings=RenderSettings(max_pdf_pages=1),
        )


def test_pdf_native_text_is_retained_as_positioned_evidence(tmp_path: Path) -> None:
    import fitz

    source = tmp_path / "vector-text.pdf"
    document = fitz.open()
    page = document.new_page(width=612, height=792)
    page.insert_text((72, 96), "4X DIA .250 THRU")
    document.save(source)
    document.close()

    part = tmp_path / "NativeTextPart"
    result = render_pdf(
        source,
        part / "renders",
        settings=RenderSettings(max_image_long_edge=512, pdf_dpi_steps=(72,)),
    )

    metadata = json.loads(result.vector_metadata_path.read_text(encoding="utf-8"))
    words = metadata["pages"][0]["native_text_words"]
    assert " ".join(word["text"] for word in words) == "4X DIA .250 THRU"
    assert all(word["source"] == "pdf_native_text" for word in words)
    assert all(0 <= coordinate <= 1 for word in words for coordinate in word["bbox_normalized"])
    evidence = load_geometry_evidence(part)
    prompt = _content([], "", part.name, geometry_evidence=evidence)[-1]["text"]
    assert "GEOMETRY/TEXT EVIDENCE" in prompt
    assert "4X" in prompt and ".250" in prompt


def test_render_cache_verifies_artifact_hashes_and_selects_current_evidence(
    tmp_path: Path,
) -> None:
    part = tmp_path / "HashBoundRender"
    input_dir = part / "input"
    renders_dir = part / "renders"
    output_dir = part / "output"
    for directory in (input_dir, renders_dir, output_dir):
        directory.mkdir(parents=True)
    source = input_dir / "front.png"
    Image.new("RGB", (128, 96), "white").save(source)
    settings = Settings(parts_dir=tmp_path, max_image_long_edge=512)

    first_paths, first_manifest, first_source = _render_stage(
        part, [source], renders_dir, output_dir, settings
    )
    assert first_source == "rendered"
    assert first_manifest["render_pipeline_version"] == RENDER_PIPELINE_VERSION
    assert first_manifest["render_sha256"]
    assert len(load_geometry_evidence(part)["files"]) == 1

    _, _, second_source = _render_stage(part, [source], renders_dir, output_dir, settings)
    assert second_source == "cache"

    first_paths[0].write_bytes(b"tampered-render")
    new_paths, new_manifest, third_source = _render_stage(
        part, [source], renders_dir, output_dir, settings
    )
    assert third_source == "rendered"
    assert new_paths[0] != first_paths[0]
    assert new_manifest["render_sha256"]
    evidence = load_geometry_evidence(part)
    assert [item["file"] for item in evidence["files"]] == [
        Path(new_manifest["evidence_paths"][0]).name
    ]


def test_upload_manifest_is_seeded_only_for_a_complete_render_set(tmp_path: Path) -> None:
    root = tmp_path / "UploadCache"
    input_dir = root / "input"
    renders_dir = root / "renders"
    output_dir = root / "output"
    for directory in (input_dir, renders_dir, output_dir):
        directory.mkdir(parents=True)
    sources = [input_dir / "front.png", input_dir / "side.png"]
    previews = [renders_dir / "01_front.png", renders_dir / "02_side.png"]
    for path in sources + previews:
        Image.new("RGB", (32, 24), "white").save(path)
    workspace = SimpleNamespace(
        root=root,
        input_dir=input_dir,
        renders_dir=renders_dir,
        output_dir=output_dir,
    )
    settings = Settings(parts_dir=tmp_path, max_image_long_edge=512)
    first_record = {"source_path": str(sources[0]), "path": str(previews[0])}

    _write_render_manifest(workspace, settings, [first_record], [], None)
    assert not (output_dir / "render_manifest.json").exists()

    records = [
        first_record,
        {"source_path": str(sources[1]), "path": str(previews[1])},
    ]
    _write_render_manifest(workspace, settings, records, [], None)
    manifest = json.loads((output_dir / "render_manifest.json").read_text(encoding="utf-8"))
    assert manifest["render_pipeline_version"] == RENDER_PIPELINE_VERSION
    assert len(manifest["render_sha256"]) == 2
    _, _, source_kind = _render_stage(root, sources, renders_dir, output_dir, settings)
    assert source_kind == "cache"


def test_raster_hough_evidence_is_persisted_and_supplied_to_extraction(tmp_path: Path) -> None:
    part = tmp_path / "HoughPart"
    source = part / "input" / "front.png"
    source.parent.mkdir(parents=True)
    image = Image.new("RGB", (256, 256), "white")
    ImageDraw.Draw(image).ellipse((72, 72, 184, 184), outline="black", width=4)
    image.save(source)

    result = normalize_raster(source, part / "renders")

    assert result.vector_metadata_path is not None
    metadata = json.loads(result.vector_metadata_path.read_text(encoding="utf-8"))
    assert metadata["format"] == "raster_hough"
    assert metadata["source_render"] == result.renders[0].path.name
    evidence = load_geometry_evidence(part)
    prompt = _content([], "", part.name, geometry_evidence=evidence)[-1]["text"]
    assert "DETERMINISTIC S0 GEOMETRY/TEXT EVIDENCE" in prompt
    assert result.vector_metadata_path.name in prompt
