from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

from PIL import Image

from pipeline.config import Settings
from pipeline.ocr_check import _bbox_from_dimension, run_ocr_check


def _ocr_data(text: str, *, confidence: str = "90") -> dict[str, list[object]]:
    return {
        "text": [text],
        "conf": [confidence],
        "left": [2],
        "top": [3],
        "width": [10],
        "height": [6],
    }


def _ocr_many(*texts: str) -> dict[str, list[object]]:
    count = len(texts)
    return {
        "text": list(texts),
        "conf": [str(90 - index) for index in range(count)],
        "left": [index * 12 for index in range(count)],
        "top": [3] * count,
        "width": [10] * count,
        "height": [6] * count,
    }


def _install_fake_tesseract(monkeypatch, responses: list[object]):
    calls: list[dict[str, object]] = []
    fake = ModuleType("pytesseract")
    fake.Output = SimpleNamespace(DICT="dict")
    fake.pytesseract = SimpleNamespace(tesseract_cmd="")
    fake.get_tesseract_version = lambda: "5.4.1"

    def image_to_data(image, *, config, output_type, timeout):
        calls.append(
            {
                "size": image.size,
                "config": config,
                "output_type": output_type,
                "timeout": timeout,
            }
        )
        response = responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    fake.image_to_data = image_to_data
    monkeypatch.setitem(sys.modules, "pytesseract", fake)
    return fake, calls


def _settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "parts_dir": tmp_path,
        "tesseract_cmd": "C:/tools/tesseract.exe",
        "ocr_timeout_seconds": 2.5,
        "ocr_max_dimension_crops": 10,
        **overrides,
    }
    return Settings(**values)


def test_ocr_uses_bounded_view_specific_modes_and_maps_crop_tokens(
    tmp_path: Path, monkeypatch
) -> None:
    fake, calls = _install_fake_tesseract(
        monkeypatch,
        [_ocr_data("TITLE"), _ocr_data("12.5")],
    )
    render = tmp_path / "front.png"
    Image.new("RGB", (100, 80), "white").save(render)
    output = tmp_path / "output" / "ocr_tokens.json"
    extraction = {
        "dimensions": [{"dimension_id": "D1", "view_id": "front", "region": [0.1, 0.2, 0.3, 0.4]}]
    }

    result = run_ocr_check([render], extraction, output, settings=_settings(tmp_path))

    assert result["status"] == "pass"
    assert result["version"] == "5.4.1"
    assert result["attempted_images"] == result["processed_images"] == 2
    assert result["failed_images"] == 0
    assert [call["config"] for call in calls] == ["--psm 11", "--psm 6"]
    assert {call["timeout"] for call in calls} == {2.5}
    assert fake.pytesseract.tesseract_cmd == "C:/tools/tesseract.exe"
    assert result["dimension_crops"][0]["status"] == "pass"
    assert result["dimension_crops"][0]["bbox_px"] == [6, 12, 34, 36]
    crop_token = next(token for token in result["tokens"] if token["source"] == "dimension:D1")
    assert crop_token["bbox_px"] == [8, 15, 18, 21]
    assert (output.parent / result["dimension_crops"][0]["path"]).is_file()
    assert json.loads(output.read_text(encoding="utf-8")) == result


def test_ocr_timeout_is_partial_when_other_evidence_succeeds(tmp_path: Path, monkeypatch) -> None:
    _install_fake_tesseract(monkeypatch, [RuntimeError("process timeout"), _ocr_data("7")])
    render = tmp_path / "front.png"
    Image.new("RGB", (100, 80), "white").save(render)
    output = tmp_path / "ocr_tokens.json"
    extraction = {
        "dimensions": [{"dimension_id": "D1", "view_id": "front", "region": [0.1, 0.2, 0.3, 0.4]}]
    }

    result = run_ocr_check([render], extraction, output, settings=_settings(tmp_path))

    assert result["status"] == "partial"
    assert result["processed_images"] == 1
    assert result["failed_images"] == 1
    assert any("process timeout" in warning for warning in result["warnings"])
    assert result["dimension_crops"][0]["status"] == "pass"


def test_ocr_caps_extraction_driven_crop_fanout(tmp_path: Path, monkeypatch) -> None:
    _, calls = _install_fake_tesseract(monkeypatch, [_ocr_data("SHEET"), _ocr_data("1")])
    render = tmp_path / "front.png"
    Image.new("RGB", (100, 80), "white").save(render)
    extraction = {
        "dimensions": [
            {"dimension_id": "D1", "view_id": "front", "region": [0.1, 0.1, 0.2, 0.2]},
            {"dimension_id": "D2", "view_id": "front", "region": [0.3, 0.3, 0.4, 0.4]},
        ]
    }
    settings = _settings(tmp_path, ocr_max_dimension_crops=1)

    result = run_ocr_check([render], extraction, tmp_path / "ocr_tokens.json", settings=settings)

    assert result["status"] == "partial"
    assert len(result["dimension_crops"]) == 1
    assert len(calls) == 2
    assert any("crop limit reached" in warning.lower() for warning in result["warnings"])


def test_invalid_or_nonfinite_dimension_regions_are_ignored() -> None:
    assert _bbox_from_dimension({"region": [0, 0, "bad", 1]}, 100, 100) is None
    assert _bbox_from_dimension({"region": [0, 0, float("nan"), 1]}, 100, 100) is None
    assert _bbox_from_dimension({"region": [0, 0, float("inf"), 1]}, 100, 100) is None


def test_ocr_pixel_budget_scans_complete_sheets_first(tmp_path: Path, monkeypatch) -> None:
    _, calls = _install_fake_tesseract(monkeypatch, [_ocr_data("FIRST")])
    first = tmp_path / "front.png"
    second = tmp_path / "side.png"
    Image.new("RGB", (100, 80), "white").save(first)
    Image.new("RGB", (100, 80), "white").save(second)
    settings = _settings(tmp_path, ocr_max_total_pixels=8000)

    result = run_ocr_check([first, second], {}, tmp_path / "ocr_tokens.json", settings=settings)

    assert result["status"] == "partial"
    assert result["processed_pixels"] == 8000
    assert result["processed_images"] == 1
    assert len(calls) == 1
    assert any("pixel" in warning for warning in result["warnings"])


def test_ocr_compacts_review_tokens_deterministically(tmp_path: Path, monkeypatch) -> None:
    _install_fake_tesseract(monkeypatch, [_ocr_many("A", "B", "C")])
    render = tmp_path / "front.png"
    Image.new("RGB", (100, 80), "white").save(render)
    settings = _settings(tmp_path, ocr_max_tokens=2)

    result = run_ocr_check([render], {}, tmp_path / "ocr_tokens.json", settings=settings)

    assert result["status"] == "partial"
    assert result["original_token_count"] == 3
    assert result["retained_token_count"] == 2
    assert result["tokens_truncated"] == 1
    assert [token["text"] for token in result["tokens"]] == ["A", "B"]
