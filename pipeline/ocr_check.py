"""Deterministic Tesseract pass over complete renders and dimension crops."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

from PIL import Image

from pipeline.config import Settings, get_settings
from pipeline.io_utils import atomic_write_json


def _safe_crop_id(value: Any) -> str:
    raw = str(value or "dimension")
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_")[:56] or "dimension"
    return f"{stem}_{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:8]}"


def _bbox_from_dimension(
    dimension: dict[str, Any], width: int, height: int
) -> tuple[int, int, int, int] | None:
    raw = (
        dimension.get("region")
        or dimension.get("bbox")
        or dimension.get("source_region")
        or dimension.get("bounding_box")
    )
    if isinstance(raw, dict):
        raw = [
            raw.get("x0", raw.get("x_min")),
            raw.get("y0", raw.get("y_min")),
            raw.get("x1", raw.get("x_max")),
            raw.get("y1", raw.get("y_max")),
        ]
    if not isinstance(raw, (list, tuple)) or len(raw) != 4 or any(v is None for v in raw):
        return None
    values = [float(v) for v in raw]
    if max(abs(v) for v in values) <= 1.01:
        values = [values[0] * width, values[1] * height, values[2] * width, values[3] * height]
    x0, y0, x1, y1 = values
    pad = max(4, round(min(width, height) * 0.004))
    box = (
        max(0, int(min(x0, x1)) - pad),
        max(0, int(min(y0, y1)) - pad),
        min(width, int(max(x0, x1)) + pad),
        min(height, int(max(y0, y1)) + pad),
    )
    return box if box[2] > box[0] and box[3] > box[1] else None


def _tokens_for_image(
    image: Image.Image, *, source: str, offset: tuple[int, int] = (0, 0)
) -> list[dict[str, Any]]:
    import pytesseract
    from pytesseract import Output

    data = pytesseract.image_to_data(image, config="--psm 11", output_type=Output.DICT)
    tokens: list[dict[str, Any]] = []
    for index, text in enumerate(data.get("text", [])):
        text = (text or "").strip()
        try:
            confidence = float(data["conf"][index])
        except (KeyError, TypeError, ValueError):
            confidence = -1
        if not text or confidence < 0:
            continue
        left = int(data["left"][index]) + offset[0]
        top = int(data["top"][index]) + offset[1]
        width = int(data["width"][index])
        height = int(data["height"][index])
        tokens.append(
            {
                "text": text,
                "confidence": round(confidence / 100, 4),
                "bbox_px": [left, top, left + width, top + height],
                "source": source,
            }
        )
    return tokens


def run_ocr_check(
    render_paths: list[Path],
    extraction: dict[str, Any],
    output_path: Path,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    settings = settings or get_settings()
    result: dict[str, Any] = {
        "engine": "tesseract",
        "status": "pass",
        "tokens": [],
        "dimension_crops": [],
        "warnings": [],
    }
    try:
        import pytesseract

        if settings.tesseract_cmd:
            pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
        elif shutil.which("tesseract") is None:
            raise FileNotFoundError("tesseract executable is not on PATH")
        pytesseract.get_tesseract_version()
    except (ImportError, OSError, FileNotFoundError) as exc:
        result["status"] = "skipped"
        result["warnings"].append(f"Tesseract unavailable: {exc}")
        atomic_write_json(output_path, result)
        return result

    dimensions = extraction.get("dimensions", [])
    dimensions_by_view: dict[str, list[dict[str, Any]]] = {}
    for dimension in dimensions:
        if not isinstance(dimension, dict):
            continue
        view_id = str(
            dimension.get("view_id")
            or dimension.get("source_view_id")
            or dimension.get("source_view")
            or ""
        )
        dimensions_by_view.setdefault(view_id, []).append(dimension)

    crop_dir = output_path.parent / "crops" / "ocr"
    crop_dir.mkdir(parents=True, exist_ok=True)
    for render_index, render_path in enumerate(render_paths):
        view_id = render_path.stem
        with Image.open(render_path) as source_image:
            image = source_image.convert("RGB")
            result["tokens"].extend(_tokens_for_image(image, source=f"render:{view_id}"))
            candidates = dimensions_by_view.get(view_id, []) + dimensions_by_view.get("", [])
            for dimension in candidates:
                box = _bbox_from_dimension(dimension, image.width, image.height)
                if box is None:
                    continue
                dim_id = str(
                    dimension.get("id") or dimension.get("dimension_id") or f"dim-{render_index}"
                )
                crop_path = crop_dir / f"{_safe_crop_id(view_id)}_{_safe_crop_id(dim_id)}.png"
                crop = image.crop(box)
                crop.save(crop_path)
                tokens = _tokens_for_image(crop, source=f"dimension:{dim_id}", offset=box[:2])
                result["tokens"].extend(tokens)
                result["dimension_crops"].append(
                    {
                        "dimension_id": dim_id,
                        "view_id": view_id,
                        "bbox_px": list(box),
                        "path": str(crop_path.relative_to(output_path.parent)),
                        "token_count": len(tokens),
                    }
                )

    # Stable ordering makes reviews and cache hashes repeatable.
    result["tokens"].sort(
        key=lambda item: (item["source"], item["bbox_px"][1], item["bbox_px"][0], item["text"])
    )
    atomic_write_json(output_path, result)
    return result


def load_ocr_tokens(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)
