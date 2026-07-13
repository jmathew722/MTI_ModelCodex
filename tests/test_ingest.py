from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from pipeline.claude_extract import _content
from pipeline.geometry_evidence import load_geometry_evidence
from pipeline.ingest import (
    UnsupportedInputError,
    create_part_workspace,
    ingest_bytes,
    sanitize_part_id,
    save_upload,
)
from pipeline.render import convert_dwg_to_dxf, detect_view_role, normalize_raster, render_edrawings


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
    assert "DETERMINISTIC S0 GEOMETRY EVIDENCE" in prompt
    assert result.vector_metadata_path.name in prompt
