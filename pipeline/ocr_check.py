"""Deterministic Tesseract pass over complete renders and dimension crops."""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import time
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
    try:
        values = [float(v) for v in raw]
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(value) for value in values):
        return None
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
    image: Image.Image,
    *,
    source: str,
    psm: int,
    timeout_seconds: float,
    offset: tuple[int, int] = (0, 0),
) -> list[dict[str, Any]]:
    import pytesseract
    from pytesseract import Output

    data = pytesseract.image_to_data(
        image,
        config=f"--psm {psm}",
        output_type=Output.DICT,
        timeout=timeout_seconds,
    )
    tokens: list[dict[str, Any]] = []
    text_values = data.get("text", [])
    for index, text in enumerate(text_values if isinstance(text_values, list) else []):
        text = (text or "").strip()
        try:
            confidence = float(data["conf"][index])
            left = int(data["left"][index]) + offset[0]
            top = int(data["top"][index]) + offset[1]
            width = int(data["width"][index])
            height = int(data["height"][index])
        except (IndexError, KeyError, TypeError, ValueError, OverflowError):
            confidence = -1
        if not text or not math.isfinite(confidence) or confidence < 0:
            continue
        if width <= 0 or height <= 0:
            continue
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
        "version": None,
        "attempted_images": 0,
        "processed_images": 0,
        "failed_images": 0,
        "skipped_dimension_regions": 0,
        "processed_pixels": 0,
        "original_token_count": 0,
        "retained_token_count": 0,
        "tokens_truncated": 0,
        "config": {
            "full_render_psm": 11,
            "dimension_crop_psm": 6,
            "timeout_seconds": settings.ocr_timeout_seconds,
            "total_timeout_seconds": settings.ocr_total_timeout_seconds,
            "max_dimension_crops": settings.ocr_max_dimension_crops,
            "max_total_pixels": settings.ocr_max_total_pixels,
            "max_tokens": settings.ocr_max_tokens,
        },
    }
    try:
        import pytesseract

        if settings.tesseract_cmd:
            pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
        elif shutil.which("tesseract") is None:
            raise FileNotFoundError("tesseract executable is not on PATH")
        result["version"] = str(pytesseract.get_tesseract_version())
    except (ImportError, OSError, FileNotFoundError, RuntimeError) as exc:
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
    deadline = time.monotonic() + settings.ocr_total_timeout_seconds
    budget_reasons: set[str] = set()

    def allocate_budget(image: Image.Image) -> float | None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            budget_reasons.add("wall-time")
            return None
        pixels = int(image.width) * int(image.height)
        if result["processed_pixels"] + pixels > settings.ocr_max_total_pixels:
            budget_reasons.add("pixel")
            return None
        result["processed_pixels"] += pixels
        return max(0.001, min(settings.ocr_timeout_seconds, remaining))

    crop_count = 0
    crop_limit_reached = False
    readable_renders: list[tuple[int, Path, str]] = []

    # Scan every complete sheet before spending the remaining budget on
    # extraction-driven crops. This prevents one crop-heavy page from starving
    # later views of all OCR evidence.
    for render_index, render_path in enumerate(render_paths):
        view_id = render_path.stem
        try:
            with Image.open(render_path) as source_image:
                image = source_image.convert("RGB")
        except (OSError, ValueError) as exc:
            result["failed_images"] += 1
            result["warnings"].append(
                f"Could not read OCR render {render_path.name}: {type(exc).__name__}: {exc}"
            )
            continue

        readable_renders.append((render_index, render_path, view_id))
        timeout = allocate_budget(image)
        if timeout is None:
            continue
        result["attempted_images"] += 1
        try:
            result["tokens"].extend(
                _tokens_for_image(
                    image,
                    source=f"render:{view_id}",
                    psm=11,
                    timeout_seconds=timeout,
                )
            )
            result["processed_images"] += 1
        except (OSError, RuntimeError, ValueError) as exc:
            result["failed_images"] += 1
            result["warnings"].append(
                f"OCR failed for render {render_path.name}: {type(exc).__name__}: {exc}"
            )

    stop_crops = False
    for render_index, render_path, view_id in readable_renders:
        if stop_crops:
            break
        try:
            with Image.open(render_path) as source_image:
                image = source_image.convert("RGB")
        except (OSError, ValueError) as exc:
            result["failed_images"] += 1
            result["warnings"].append(
                f"Could not reopen OCR render {render_path.name}: {type(exc).__name__}: {exc}"
            )
            continue
        candidates = dimensions_by_view.get(view_id, []) + dimensions_by_view.get("", [])
        for dimension in candidates:
            if crop_count >= settings.ocr_max_dimension_crops:
                crop_limit_reached = True
                break
            box = _bbox_from_dimension(dimension, image.width, image.height)
            if box is None:
                result["skipped_dimension_regions"] += 1
                continue
            dim_id = str(
                dimension.get("id") or dimension.get("dimension_id") or f"dim-{render_index}"
            )
            crop_path = crop_dir / f"{_safe_crop_id(view_id)}_{_safe_crop_id(dim_id)}.png"
            crop = image.crop(box)
            timeout = allocate_budget(crop)
            if timeout is None:
                stop_crops = True
                break
            crop_count += 1
            result["attempted_images"] += 1
            tokens: list[dict[str, Any]] = []
            crop_status = "pass"
            try:
                crop.save(crop_path)
                tokens = _tokens_for_image(
                    crop,
                    source=f"dimension:{dim_id}",
                    psm=6,
                    timeout_seconds=timeout,
                    offset=box[:2],
                )
                result["tokens"].extend(tokens)
                result["processed_images"] += 1
            except (OSError, RuntimeError, ValueError) as exc:
                crop_status = "failed"
                result["failed_images"] += 1
                result["warnings"].append(
                    f"OCR failed for dimension {dim_id}: {type(exc).__name__}: {exc}"
                )
            result["dimension_crops"].append(
                {
                    "dimension_id": dim_id,
                    "view_id": view_id,
                    "bbox_px": list(box),
                    "path": str(crop_path.relative_to(output_path.parent)),
                    "token_count": len(tokens),
                    "status": crop_status,
                }
            )

    if crop_limit_reached:
        result["warnings"].append(
            "Dimension OCR crop limit reached; remaining extraction regions were not scanned "
            f"(limit={settings.ocr_max_dimension_crops})."
        )
    if budget_reasons:
        labels = ", ".join(sorted(budget_reasons))
        result["warnings"].append(
            f"OCR aggregate budget reached ({labels}); remaining images were not scanned."
        )

    if result["processed_images"] == 0:
        result["status"] = "failed"
        result["warnings"].append("OCR did not successfully process any render or crop.")
    elif result["failed_images"] or crop_limit_reached or budget_reasons:
        result["status"] = "partial"

    result["original_token_count"] = len(result["tokens"])
    if len(result["tokens"]) > settings.ocr_max_tokens:
        result["tokens"] = sorted(
            result["tokens"],
            key=lambda item: (
                0 if str(item.get("source", "")).startswith("dimension:") else 1,
                -float(item.get("confidence", 0)),
                str(item.get("source", "")),
                item.get("bbox_px", [0, 0])[1],
                item.get("bbox_px", [0, 0])[0],
            ),
        )[: settings.ocr_max_tokens]
        result["tokens_truncated"] = result["original_token_count"] - len(result["tokens"])
        result["warnings"].append(
            "OCR token evidence was compacted before model review "
            f"(retained={len(result['tokens'])}, original={result['original_token_count']})."
        )
        if result["status"] == "pass":
            result["status"] = "partial"
    result["retained_token_count"] = len(result["tokens"])

    # Stable ordering makes reviews and cache hashes repeatable.
    result["tokens"].sort(
        key=lambda item: (item["source"], item["bbox_px"][1], item["bbox_px"][0], item["text"])
    )
    atomic_write_json(output_path, result)
    return result


def load_ocr_tokens(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)
