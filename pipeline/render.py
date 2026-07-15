"""Normalize drawing inputs and retain available vector truth.

All heavyweight readers are imported lazily.  A web server can therefore start
and explain a missing optional converter instead of failing while importing its
route table.
"""

from __future__ import annotations

import importlib
import json
import math
import os
import platform
import re
import shutil
import statistics
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

RASTER_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg"})
EDRAWINGS_EXTENSIONS = frozenset({".edrw", ".eprt", ".easm"})
RENDER_PIPELINE_VERSION = "draw2part-render-v1.2"

_ROLE_PREFIX = {
    "full": "00",
    "overview": "00",
    "isometric": "00",
    "iso": "00",
    "front": "01",
    "side": "02",
    "right": "02",
    "left": "02",
    "top": "03",
    "bottom": "03",
    "section": "04",
    "detail": "05",
    "page": "00",
}
_PREFIX_ROLE = {
    "00": "full",
    "01": "front",
    "02": "side",
    "03": "top",
    "04": "section",
    "05": "detail",
}


class RenderError(RuntimeError):
    """Base class for user-visible rendering failures."""


class RenderDependencyError(RenderError):
    """Raised when a format-specific optional package is not installed."""


class ConversionError(RenderError):
    """Raised when an external converter exits unsuccessfully."""


@dataclass(frozen=True, slots=True)
class RenderSettings:
    max_image_long_edge: int = 2576
    pdf_dpi_steps: tuple[int, ...] = (300, 600, 900)
    target_median_line_width_px: float = 2.5
    cap_pdf_long_edge: bool = True
    max_pdf_pages: int = 25
    oda_converter: Path | None = None
    oda_output_version: str = "ACAD2018"
    converter_timeout_seconds: float = 180.0
    dxf_render_dpi: int = 180

    @classmethod
    def from_any(cls, value: Any = None, **overrides: Any) -> RenderSettings:
        if isinstance(value, cls):
            base = asdict(value)
        elif isinstance(value, Mapping):
            base = {key.lower(): item for key, item in value.items()}
        elif value is None:
            base = {}
        else:
            base = {
                name: getattr(value, name)
                for name in (
                    "max_image_long_edge",
                    "pdf_dpi_steps",
                    "target_median_line_width_px",
                    "cap_pdf_long_edge",
                    "max_pdf_pages",
                    "oda_converter",
                    "oda_output_version",
                    "converter_timeout_seconds",
                    "dxf_render_dpi",
                )
                if hasattr(value, name)
            }
            # Environment-style settings classes often use upper-case names.
            for name in ("MAX_IMAGE_LONG_EDGE", "ODA_CONVERTER"):
                if hasattr(value, name):
                    base[name.lower()] = getattr(value, name)
        base.update({key: item for key, item in overrides.items() if item is not None})
        if base.get("oda_converter"):
            base["oda_converter"] = Path(base["oda_converter"])
        if "pdf_dpi_steps" in base:
            base["pdf_dpi_steps"] = tuple(int(item) for item in base["pdf_dpi_steps"])
        allowed = set(cls.__dataclass_fields__)
        return cls(**{key: item for key, item in base.items() if key in allowed})


@dataclass(frozen=True, slots=True)
class RenderArtifact:
    path: Path
    role: str
    source_path: Path
    page_index: int | None = None
    width: int | None = None
    height: int | None = None
    dpi: float | None = None
    median_line_width_px: float | None = None

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["path"] = str(self.path)
        result["source_path"] = str(self.source_path)
        return result


@dataclass(frozen=True, slots=True)
class RenderResult:
    source_path: Path
    status: str
    renders: tuple[RenderArtifact, ...] = ()
    vector_metadata_path: Path | None = None
    intermediate_paths: tuple[Path, ...] = ()
    warnings: tuple[str, ...] = ()
    manual_instructions: str | None = None

    @property
    def needs_manual_conversion(self) -> bool:
        return self.status == "manual_required"

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_path": str(self.source_path),
            "status": self.status,
            "renders": [item.as_dict() for item in self.renders],
            "vector_metadata_path": (
                str(self.vector_metadata_path) if self.vector_metadata_path else None
            ),
            "intermediate_paths": [str(item) for item in self.intermediate_paths],
            "warnings": list(self.warnings),
            "manual_instructions": self.manual_instructions,
        }


def _import_optional(module_name: str, install_hint: str) -> Any:
    try:
        return importlib.import_module(module_name)
    except (ImportError, ModuleNotFoundError) as exc:
        raise RenderDependencyError(
            f"{module_name} is required for this conversion. Install {install_hint}."
        ) from exc


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "x") and hasattr(value, "y"):
        result = [float(value.x), float(value.y)]
        if hasattr(value, "z"):
            result.append(float(value.z))
        return result
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True, default=_json_default)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def detect_view_role(filename: str) -> str:
    """Detect established multi-view role keywords without guessing geometry."""

    stem = Path(filename).stem.lower()
    prefix = re.match(r"^(0[0-5])(?:[_ .-]|$)", stem)
    if prefix:
        return _PREFIX_ROLE[prefix.group(1)]
    tokens = set(re.findall(r"[a-z0-9]+", stem))
    # Context-only roles deliberately win over an incidental word like "front".
    for role in ("isometric", "iso", "overview", "full"):
        if role in tokens:
            return "isometric" if role == "iso" else role
    for role in ("front", "side", "right", "left", "top", "bottom", "section", "detail"):
        if role in tokens:
            return role
    return "full"


def _render_basename(role: str) -> str:
    canonical = role.lower().strip() or "full"
    prefix = _ROLE_PREFIX.get(canonical, "00")
    label = "isometric" if canonical == "iso" else canonical
    label = re.sub(r"[^a-z0-9]+", "_", label).strip("_") or "full"
    return f"{prefix}_{label}"


def _allocate_render_path(renders_dir: Path, role: str, *, tag: str | None = None) -> Path:
    stem = _render_basename(role)
    if tag:
        stem = f"{stem}_{re.sub(r'[^A-Za-z0-9_-]+', '_', tag).strip('_')}"
    candidate = renders_dir / f"{stem}.png"
    index = 2
    while candidate.exists():
        candidate = renders_dir / f"{stem}_{index:02d}.png"
        index += 1
    return candidate


def _normalize_pillow_image(source: Path, target: Path, max_long_edge: int) -> tuple[int, int]:
    image_module = _import_optional("PIL.Image", "Pillow")
    ops_module = _import_optional("PIL.ImageOps", "Pillow")
    target.parent.mkdir(parents=True, exist_ok=True)
    with image_module.open(source) as opened:
        image = ops_module.exif_transpose(opened)
        if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
            rgba = image.convert("RGBA")
            background = image_module.new("RGB", rgba.size, "white")
            background.paste(rgba, mask=rgba.getchannel("A"))
            image = background
        else:
            image = image.convert("RGB")
        if max(image.size) > max_long_edge:
            resampling = getattr(image_module, "Resampling", image_module)
            image.thumbnail((max_long_edge, max_long_edge), resampling.LANCZOS)
        image.save(target, format="PNG", optimize=True)
        return int(image.width), int(image.height)


def normalize_raster(
    source_path: str | os.PathLike[str],
    renders_dir: str | os.PathLike[str],
    *,
    role: str | None = None,
    settings: RenderSettings | Mapping[str, Any] | Any = None,
) -> RenderResult:
    source = Path(source_path).resolve()
    if source.suffix.lower() not in RASTER_EXTENSIONS:
        raise RenderError(f"Not a supported raster image: {source.name}")
    if not source.is_file():
        raise RenderError(f"Input image does not exist: {source}")
    config = RenderSettings.from_any(settings)
    renders = Path(renders_dir).resolve()
    renders.mkdir(parents=True, exist_ok=True)
    detected_role = role or detect_view_role(source.name)
    target = _allocate_render_path(renders, detected_role)
    width, height = _normalize_pillow_image(source, target, config.max_image_long_edge)
    metadata_path = target.with_name(f"{target.stem}_raster_hough.json")
    warnings: tuple[str, ...] = ()
    try:
        _write_json_atomic(metadata_path, _raster_hough_metadata(target))
    except RenderDependencyError as exc:
        metadata_path = None
        warnings = (str(exc),)
    return RenderResult(
        source,
        "ready" if not warnings else "ready_with_warnings",
        (RenderArtifact(target, detected_role, source, width=width, height=height),),
        metadata_path,
        warnings=warnings,
    )


def _raster_hough_metadata(path: Path) -> dict[str, Any]:
    """Detect circle candidates without assigning any engineering meaning."""

    cv2 = _import_optional("cv2", "opencv-python-headless")
    image = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise RenderError(f"OpenCV could not read normalized raster {path.name}")
    height, width = image.shape[:2]
    blurred = cv2.medianBlur(image, 5)
    min_distance = max(12.0, min(width, height) / 60.0)
    max_radius = max(4, int(min(width, height) / 3))
    circles = cv2.HoughCircles(
        blurred,
        cv2.HOUGH_GRADIENT,
        dp=1.2,
        minDist=min_distance,
        param1=120,
        param2=30,
        minRadius=3,
        maxRadius=max_radius,
    )
    candidates: list[dict[str, float]] = []
    if circles is not None:
        for x, y, radius in circles[0][:512]:
            candidates.append(
                {
                    "center_x_px": round(float(x), 4),
                    "center_y_px": round(float(y), 4),
                    "radius_px": round(float(radius), 4),
                    "center_x_normalized": round(float(x) / width, 8),
                    "center_y_normalized": round(float(y) / height, 8),
                    "radius_normalized": round(float(radius) / max(width, height), 8),
                }
            )
    return {
        "format": "raster_hough",
        "source_render": path.name,
        "width_px": width,
        "height_px": height,
        "algorithm": "opencv.HoughCircles(HOUGH_GRADIENT)",
        "candidate_count": len(candidates),
        "circle_candidates": candidates,
        "warning": "Candidates are image evidence only; text symbols and arcs can be false positives.",
    }


def _pdf_vector_widths(page: Any, dpi: float) -> list[float]:
    try:
        drawings = page.get_drawings()
    except Exception:
        return []
    values: list[float] = []
    for drawing in drawings:
        width = drawing.get("width")
        try:
            numeric = float(width)
        except (TypeError, ValueError):
            continue
        if numeric > 0:
            values.append(numeric * dpi / 72.0)
    return values


def _pixmap_dark_run_widths(pixmap: Any, *, max_samples: int = 120_000) -> list[int]:
    """Estimate stroke widths from short dark runs in both scan directions."""

    width, height, channels = int(pixmap.width), int(pixmap.height), int(pixmap.n)
    if not width or not height or channels < 1:
        return []
    samples = memoryview(pixmap.samples)

    def dark(x: int, y: int) -> bool:
        offset = (y * width + x) * channels
        if channels == 1:
            return samples[offset] < 165
        return (
            int(samples[offset]) + int(samples[offset + 1]) + int(samples[offset + 2])
        ) / 3 < 165

    # Sample at most a few hundred rows/columns; long runs are geometry length,
    # while 1..16px runs are plausible pen thickness crossings.
    row_step = max(1, height // 300)
    col_step = max(1, width // 300)
    runs: list[int] = []
    for y in range(0, height, row_step):
        run = 0
        for x in range(width):
            if dark(x, y):
                run += 1
            else:
                if 1 <= run <= 16:
                    runs.append(run)
                run = 0
        if 1 <= run <= 16:
            runs.append(run)
        if len(runs) >= max_samples:
            return runs[:max_samples]
    for x in range(0, width, col_step):
        run = 0
        for y in range(height):
            if dark(x, y):
                run += 1
            else:
                if 1 <= run <= 16:
                    runs.append(run)
                run = 0
        if 1 <= run <= 16:
            runs.append(run)
        if len(runs) >= max_samples:
            break
    return runs[:max_samples]


def _pdf_bezier_metadata(page: Any, page_index: int) -> dict[str, Any]:
    circles: list[dict[str, Any]] = []
    line_segments: list[dict[str, Any]] = []
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    for drawing_index, drawing in enumerate(drawings):
        rect = drawing.get("rect")
        items = drawing.get("items") or []
        curve_count = sum(1 for item in items if item and item[0] == "c")
        if rect is not None and curve_count >= 4:
            width = float(rect.x1 - rect.x0)
            height = float(rect.y1 - rect.y0)
            scale = max(abs(width), abs(height), 1e-12)
            if abs(width - height) / scale <= 0.03:
                circles.append(
                    {
                        "drawing_index": drawing_index,
                        "center": [float((rect.x0 + rect.x1) / 2), float((rect.y0 + rect.y1) / 2)],
                        "radius": float((abs(width) + abs(height)) / 4),
                        "bbox": [float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)],
                        "basis": "closed_bezier_near_square_bbox",
                    }
                )
        for item in items:
            if item and item[0] == "l" and len(item) >= 3:
                line_segments.append(
                    {
                        "start": [float(item[1].x), float(item[1].y)],
                        "end": [float(item[2].x), float(item[2].y)],
                    }
                )
    native_words: list[dict[str, Any]] = []
    native_word_count = 0
    try:
        raw_words = page.get_text("words", sort=True)
    except Exception:
        raw_words = []
    page_width = max(float(page.rect.width), 1e-12)
    page_height = max(float(page.rect.height), 1e-12)
    page_x0 = float(page.rect.x0)
    page_y0 = float(page.rect.y0)
    for raw in raw_words:
        if not isinstance(raw, (list, tuple)) or len(raw) < 5:
            continue
        text = str(raw[4] or "").replace("\x00", "").strip()
        if not text:
            continue
        try:
            x0, y0, x1, y1 = (float(raw[index]) for index in range(4))
        except (TypeError, ValueError, OverflowError):
            continue
        if not all(math.isfinite(value) for value in (x0, y0, x1, y1)):
            continue
        native_word_count += 1
        if len(native_words) >= 10_000:
            continue
        native_words.append(
            {
                "text": text[:512],
                "bbox_points": [x0, y0, x1, y1],
                "bbox_normalized": [
                    round((x0 - page_x0) / page_width, 8),
                    round((y0 - page_y0) / page_height, 8),
                    round((x1 - page_x0) / page_width, 8),
                    round((y1 - page_y0) / page_height, 8),
                ],
                "block": int(raw[5]) if len(raw) > 5 else None,
                "line": int(raw[6]) if len(raw) > 6 else None,
                "word": int(raw[7]) if len(raw) > 7 else None,
                "source": "pdf_native_text",
            }
        )
    return {
        "page_index": page_index,
        "width_points": float(page.rect.width),
        "height_points": float(page.rect.height),
        "bezier_circles": circles,
        "lines": line_segments,
        "native_text_word_count": native_word_count,
        "native_text_words": native_words,
        "native_text_words_truncated": max(0, native_word_count - len(native_words)),
    }


def render_pdf(
    source_path: str | os.PathLike[str],
    renders_dir: str | os.PathLike[str],
    *,
    role: str | None = None,
    settings: RenderSettings | Mapping[str, Any] | Any = None,
) -> RenderResult:
    fitz = _import_optional("fitz", "PyMuPDF")
    source = Path(source_path).resolve()
    if not source.is_file():
        raise RenderError(f"PDF input does not exist: {source}")
    config = RenderSettings.from_any(settings)
    if not config.pdf_dpi_steps:
        raise RenderError("pdf_dpi_steps must contain at least one DPI")
    target_dir = Path(renders_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    artifacts: list[RenderArtifact] = []
    warnings: list[str] = []
    metadata_pages: list[dict[str, Any]] = []
    document = fitz.open(str(source))
    try:
        if document.page_count < 1:
            raise RenderError(f"PDF contains no pages: {source.name}")
        if document.page_count > config.max_pdf_pages:
            raise RenderError(
                f"PDF has {document.page_count} pages; the configured safety limit is "
                f"{config.max_pdf_pages}"
            )
        for page_index in range(document.page_count):
            page = document.load_page(page_index)
            metadata_pages.append(_pdf_bezier_metadata(page, page_index))
            selected_dpi = float(config.pdf_dpi_steps[-1])
            median_width: float | None = None
            pixmap = None
            effective_dpi_steps: list[float] = []
            for dpi in config.pdf_dpi_steps:
                effective_dpi = float(dpi)
                if config.cap_pdf_long_edge:
                    longest_points = max(float(page.rect.width), float(page.rect.height))
                    effective_dpi = min(
                        effective_dpi,
                        config.max_image_long_edge * 72.0 / max(longest_points, 1.0),
                    )
                if any(
                    math.isclose(effective_dpi, item, abs_tol=0.01) for item in effective_dpi_steps
                ):
                    continue
                effective_dpi_steps.append(effective_dpi)
            for effective_dpi in effective_dpi_steps:
                vector_widths = _pdf_vector_widths(page, effective_dpi)
                if vector_widths:
                    median_width = statistics.median(vector_widths)
                    selected_dpi = effective_dpi
                    if median_width >= config.target_median_line_width_px:
                        break
                    continue

                matrix = fitz.Matrix(effective_dpi / 72.0, effective_dpi / 72.0)
                candidate = page.get_pixmap(matrix=matrix, alpha=False, colorspace=fitz.csRGB)
                run_widths = _pixmap_dark_run_widths(candidate)
                median_width = statistics.median(run_widths) if run_widths else None
                pixmap = candidate
                selected_dpi = effective_dpi
                if median_width is not None and median_width >= config.target_median_line_width_px:
                    break

            if pixmap is None or abs(72.0 * pixmap.width / page.rect.width - selected_dpi) > 2:
                matrix = fitz.Matrix(selected_dpi / 72.0, selected_dpi / 72.0)
                pixmap = page.get_pixmap(matrix=matrix, alpha=False, colorspace=fitz.csRGB)
            page_role = role or detect_view_role(source.name)
            tag = f"p{page_index + 1:02d}" if document.page_count > 1 else None
            target = _allocate_render_path(target_dir, page_role, tag=tag)
            pixmap.save(str(target))
            if median_width is None or median_width < config.target_median_line_width_px:
                warnings.append(
                    f"Page {page_index + 1}: median line width did not reach "
                    f"{config.target_median_line_width_px:g}px at {selected_dpi} DPI"
                )
            artifacts.append(
                RenderArtifact(
                    target,
                    page_role,
                    source,
                    page_index=page_index,
                    width=int(pixmap.width),
                    height=int(pixmap.height),
                    dpi=float(selected_dpi),
                    median_line_width_px=(
                        float(median_width) if median_width is not None else None
                    ),
                )
            )
    finally:
        document.close()

    metadata_path = target_dir / f"{source.stem}_pdf_vector.json"
    _write_json_atomic(
        metadata_path,
        {
            "format": "pdf",
            "source": str(source),
            "coordinate_units": "points",
            "coordinate_origin": "pdf_top_left",
            "pages": metadata_pages,
        },
    )
    return RenderResult(
        source,
        "ready" if not warnings else "ready_with_warnings",
        tuple(artifacts),
        metadata_path,
        warnings=tuple(warnings),
    )


_DXF_UNITS = {
    0: "unitless",
    1: "inches",
    2: "feet",
    3: "miles",
    4: "millimeters",
    5: "centimeters",
    6: "meters",
    7: "kilometers",
    8: "microinches",
    9: "mils",
    10: "yards",
    11: "angstroms",
    12: "nanometers",
    13: "microns",
    14: "decimeters",
}


def _point(value: Any) -> list[float]:
    if hasattr(value, "x"):
        return [float(value.x), float(value.y), float(getattr(value, "z", 0.0))]
    values = list(value)
    return [float(values[0]), float(values[1]), float(values[2] if len(values) > 2 else 0.0)]


def extract_dxf_metadata(document: Any, source: Path) -> dict[str, Any]:
    modelspace = document.modelspace()
    entities: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for entity in modelspace:
        kind = entity.dxftype().upper()
        counts[kind] = counts.get(kind, 0) + 1
        base: dict[str, Any] = {
            "type": kind,
            "handle": getattr(entity.dxf, "handle", None),
            "layer": getattr(entity.dxf, "layer", "0"),
        }
        try:
            if kind == "CIRCLE":
                base.update(center=_point(entity.dxf.center), radius=float(entity.dxf.radius))
            elif kind == "ARC":
                base.update(
                    center=_point(entity.dxf.center),
                    radius=float(entity.dxf.radius),
                    start_angle=float(entity.dxf.start_angle),
                    end_angle=float(entity.dxf.end_angle),
                )
            elif kind == "LINE":
                base.update(start=_point(entity.dxf.start), end=_point(entity.dxf.end))
            elif kind == "LWPOLYLINE":
                base.update(
                    closed=bool(entity.closed),
                    vertices=[
                        {
                            "x": float(x),
                            "y": float(y),
                            "start_width": float(sw),
                            "end_width": float(ew),
                            "bulge": float(bulge),
                        }
                        for x, y, sw, ew, bulge in entity.get_points("xyseb")
                    ],
                )
            elif kind == "POLYLINE":
                base.update(
                    closed=bool(entity.is_closed),
                    vertices=[_point(v.dxf.location) for v in entity.vertices],
                )
            elif kind == "ELLIPSE":
                base.update(
                    center=_point(entity.dxf.center),
                    major_axis=_point(entity.dxf.major_axis),
                    ratio=float(entity.dxf.ratio),
                    start_param=float(entity.dxf.start_param),
                    end_param=float(entity.dxf.end_param),
                )
            elif kind in {"TEXT", "MTEXT"}:
                text = entity.plain_text() if hasattr(entity, "plain_text") else entity.dxf.text
                base.update(text=str(text), insert=_point(entity.dxf.insert))
            else:
                # Entity counts still retain truth about types that this compact
                # metadata schema does not expand.
                continue
        except (AttributeError, TypeError, ValueError):
            base["metadata_error"] = "entity fields could not be normalized"
        entities.append(base)

    extents: list[list[float]] | None = None
    try:
        bbox_module = importlib.import_module("ezdxf.bbox")
        bounds = bbox_module.extents(modelspace, fast=True)
        if bounds.has_data:
            extents = [_point(bounds.extmin), _point(bounds.extmax)]
    except Exception:
        pass
    unit_code = int(document.header.get("$INSUNITS", 0) or 0)
    return {
        "format": "dxf",
        "source": str(source),
        "coordinate_units": _DXF_UNITS.get(unit_code, f"dxf_unit_{unit_code}"),
        "insunits_code": unit_code,
        "entity_counts": counts,
        "extents": extents,
        "entities": entities,
    }


def _render_dxf_matplotlib(
    document: Any, target: Path, settings: RenderSettings
) -> tuple[int | None, int | None]:
    _import_optional("matplotlib", "matplotlib")
    pyplot = _import_optional("matplotlib.pyplot", "matplotlib")
    drawing = _import_optional("ezdxf.addons.drawing", "ezdxf[draw]")
    backend_module = _import_optional("ezdxf.addons.drawing.matplotlib", "ezdxf[draw]")
    figure = pyplot.figure(figsize=(12, 9), dpi=settings.dxf_render_dpi, facecolor="white")
    axis = figure.add_axes((0, 0, 1, 1))
    axis.set_aspect("equal", adjustable="datalim")
    axis.axis("off")
    try:
        context = drawing.RenderContext(document)
        backend = backend_module.MatplotlibBackend(axis)
        drawing.Frontend(context, backend).draw_layout(document.modelspace(), finalize=True)
        axis.autoscale(enable=True)
        fd, temp_name = tempfile.mkstemp(suffix=".png", dir=target.parent)
        os.close(fd)
        temp: Path | None = Path(temp_name)
        try:
            figure.savefig(
                temp,
                format="png",
                dpi=settings.dxf_render_dpi,
                bbox_inches="tight",
                pad_inches=0.03,
                facecolor="white",
            )
            try:
                width, height = _normalize_pillow_image(temp, target, settings.max_image_long_edge)
            except RenderDependencyError:
                os.replace(temp, target)
                temp = None
                width = height = None
            return width, height
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
    finally:
        pyplot.close(figure)


def render_dxf(
    source_path: str | os.PathLike[str],
    renders_dir: str | os.PathLike[str],
    *,
    role: str | None = None,
    settings: RenderSettings | Mapping[str, Any] | Any = None,
) -> RenderResult:
    ezdxf = _import_optional("ezdxf", "ezdxf[draw]")
    source = Path(source_path).resolve()
    if not source.is_file():
        raise RenderError(f"DXF input does not exist: {source}")
    config = RenderSettings.from_any(settings)
    target_dir = Path(renders_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        document = ezdxf.readfile(source)
        auditor = document.audit()
    except Exception as exc:
        raise RenderError(f"Unable to read DXF {source.name}: {exc}") from exc
    errors = [str(error) for error in getattr(auditor, "errors", [])]
    metadata = extract_dxf_metadata(document, source)
    metadata["audit_errors"] = errors
    metadata_path = target_dir / f"{source.stem}_dxf_vector.json"
    _write_json_atomic(metadata_path, metadata)
    detected_role = role or detect_view_role(source.name)
    target = _allocate_render_path(target_dir, detected_role)
    width, height = _render_dxf_matplotlib(document, target, config)
    warnings = tuple(f"DXF audit: {item}" for item in errors)
    return RenderResult(
        source,
        "ready" if not warnings else "ready_with_warnings",
        (
            RenderArtifact(
                target,
                detected_role,
                source,
                width=width,
                height=height,
                dpi=float(config.dxf_render_dpi),
            ),
        ),
        metadata_path,
        warnings=warnings,
    )


def convert_dwg_to_dxf(
    source_path: str | os.PathLike[str],
    target_path: str | os.PathLike[str],
    *,
    oda_converter: str | os.PathLike[str],
    output_version: str = "ACAD2018",
    timeout_seconds: float = 180.0,
    runner: Callable[..., Any] = subprocess.run,
) -> Path:
    """Run ODA File Converter with an argument vector (never through a shell)."""

    source = Path(source_path).resolve()
    target = Path(target_path).resolve()
    executable = Path(oda_converter).expanduser().resolve()
    if not source.is_file() or source.suffix.lower() != ".dwg":
        raise ConversionError(f"DWG source does not exist: {source}")
    if not executable.is_file():
        raise ConversionError(
            "ODA File Converter is not configured or does not exist at "
            f"{executable}. Set ODA_CONVERTER to ODAFileConverter.exe."
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="draw2part-oda-") as raw_temp:
        temp = Path(raw_temp)
        input_dir = temp / "input"
        output_dir = temp / "output"
        input_dir.mkdir()
        output_dir.mkdir()
        isolated_source = input_dir / source.name
        shutil.copyfile(source, isolated_source)
        command = [
            str(executable),
            str(input_dir),
            str(output_dir),
            output_version,
            "DXF",
            "0",  # do not recurse
            "1",  # audit converted files
            source.name,
        ]
        try:
            completed = runner(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                shell=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ConversionError(
                f"ODA conversion exceeded {timeout_seconds:g} seconds for {source.name}"
            ) from exc
        except OSError as exc:
            raise ConversionError(f"Could not start ODA File Converter: {exc}") from exc
        if int(getattr(completed, "returncode", 1)) != 0:
            stderr = (getattr(completed, "stderr", "") or "").strip()
            stdout = (getattr(completed, "stdout", "") or "").strip()
            detail = stderr or stdout or "no converter output"
            raise ConversionError(
                f"ODA File Converter exited with code {completed.returncode}: {detail[-1200:]}"
            )
        candidates = [
            item
            for item in output_dir.rglob("*")
            if item.is_file() and item.suffix.lower() == ".dxf"
        ]
        if not candidates:
            raise ConversionError(
                "ODA reported success but produced no DXF. Check converter version/output permissions."
            )
        preferred = next(
            (item for item in candidates if item.stem.casefold() == source.stem.casefold()),
            candidates[0],
        )
        shutil.copyfile(preferred, target)
    return target


def render_dwg(
    source_path: str | os.PathLike[str],
    renders_dir: str | os.PathLike[str],
    *,
    role: str | None = None,
    settings: RenderSettings | Mapping[str, Any] | Any = None,
    runner: Callable[..., Any] = subprocess.run,
) -> RenderResult:
    source = Path(source_path).resolve()
    config = RenderSettings.from_any(settings)
    if config.oda_converter is None:
        raise ConversionError(
            "DWG conversion requires ODA_CONVERTER. Configure the path to ODAFileConverter.exe."
        )
    target_dir = Path(renders_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    converted = target_dir / f"{source.stem}.dxf"
    convert_dwg_to_dxf(
        source,
        converted,
        oda_converter=config.oda_converter,
        output_version=config.oda_output_version,
        timeout_seconds=config.converter_timeout_seconds,
        runner=runner,
    )
    result = render_dxf(converted, target_dir, role=role, settings=config)
    return RenderResult(
        source,
        result.status,
        tuple(
            RenderArtifact(
                item.path,
                item.role,
                source,
                page_index=item.page_index,
                width=item.width,
                height=item.height,
                dpi=item.dpi,
                median_line_width_px=item.median_line_width_px,
            )
            for item in result.renders
        ),
        result.vector_metadata_path,
        (converted,),
        result.warnings,
    )


_EDRAWINGS_GUIDANCE = (
    "eDrawings conversion requires Windows with the eDrawings ActiveX API installed. "
    "Open this file in eDrawings, use File > Save As or Print to export a PDF, then upload "
    "that PDF. The original eDrawings upload remains saved in the part/input folder."
)


def render_edrawings(
    source_path: str | os.PathLike[str],
    renders_dir: str | os.PathLike[str],
    *,
    role: str | None = None,
    settings: RenderSettings | Mapping[str, Any] | Any = None,
    platform_name: str | None = None,
    dispatch: Callable[[str], Any] | None = None,
) -> RenderResult:
    """Attempt eDrawings ActiveX image export, otherwise return a manual state."""

    source = Path(source_path).resolve()
    target_dir = Path(renders_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    current_platform = platform_name or platform.system()
    if current_platform != "Windows":
        return RenderResult(source, "manual_required", manual_instructions=_EDRAWINGS_GUIDANCE)

    try:
        if dispatch is None:
            win32_client = importlib.import_module("win32com.client")
            dispatch = win32_client.Dispatch
        control = None
        dispatch_errors: list[str] = []
        for progid in ("EModelView.EModelViewControl", "EModelView.EModelViewControl.1"):
            try:
                control = dispatch(progid)
                break
            except Exception as exc:
                dispatch_errors.append(f"{progid}: {exc}")
        if control is None:
            raise RuntimeError("; ".join(dispatch_errors))

        # OpenDoc is the stable EModelViewControl entry point.  Image-export
        # methods vary by installed eDrawings version, so try the documented COM
        # surface exposed by that installation and verify an actual file appears.
        opened = control.OpenDoc(str(source), False, False, True, "")
        if opened is False:
            raise RuntimeError("EModelViewControl.OpenDoc returned false")
        detected_role = role or detect_view_role(source.name)
        target = _allocate_render_path(target_dir, detected_role)
        exported = False
        for method_name in ("SaveAs", "ExportToImage", "CaptureToFile"):
            method = getattr(control, method_name, None)
            if not callable(method):
                continue
            try:
                method(str(target))
                if target.is_file() and target.stat().st_size > 0:
                    exported = True
                    break
            except Exception:
                continue
        close = getattr(control, "CloseActiveDoc", None)
        if callable(close):
            try:
                close("")
            except Exception:
                pass
        if not exported:
            raise RuntimeError(
                "The installed EModelViewControl opened the file but exposes no working image-export method"
            )
        config = RenderSettings.from_any(settings)
        # Re-open and normalize the captured image in place through a temporary.
        temp = target.with_name(f".{target.name}.capture")
        os.replace(target, temp)
        try:
            width, height = _normalize_pillow_image(temp, target, config.max_image_long_edge)
        finally:
            temp.unlink(missing_ok=True)
        return RenderResult(
            source,
            "ready",
            (RenderArtifact(target, detected_role, source, width=width, height=height),),
        )
    except Exception as exc:
        return RenderResult(
            source,
            "manual_required",
            warnings=(f"Automatic eDrawings conversion failed: {exc}",),
            manual_instructions=_EDRAWINGS_GUIDANCE,
        )


def render_input(
    source_path: str | os.PathLike[str],
    renders_dir: str | os.PathLike[str],
    *,
    role: str | None = None,
    settings: RenderSettings | Mapping[str, Any] | Any = None,
) -> RenderResult:
    """Dispatch one verbatim input to its format-specific normalization path."""

    source = Path(source_path)
    extension = source.suffix.lower()
    if extension in RASTER_EXTENSIONS:
        return normalize_raster(source, renders_dir, role=role, settings=settings)
    if extension == ".pdf":
        return render_pdf(source, renders_dir, role=role, settings=settings)
    if extension == ".dxf":
        return render_dxf(source, renders_dir, role=role, settings=settings)
    if extension == ".dwg":
        return render_dwg(source, renders_dir, role=role, settings=settings)
    if extension in EDRAWINGS_EXTENSIONS:
        return render_edrawings(source, renders_dir, role=role, settings=settings)
    raise RenderError(f"Unsupported render input: {source.name}")


def render_inputs(
    source_paths: Iterable[str | os.PathLike[str]],
    renders_dir: str | os.PathLike[str],
    *,
    settings: RenderSettings | Mapping[str, Any] | Any = None,
) -> tuple[RenderResult, ...]:
    return tuple(render_input(path, renders_dir, settings=settings) for path in source_paths)


__all__ = [
    "ConversionError",
    "EDRAWINGS_EXTENSIONS",
    "RASTER_EXTENSIONS",
    "RENDER_PIPELINE_VERSION",
    "RenderArtifact",
    "RenderDependencyError",
    "RenderError",
    "RenderResult",
    "RenderSettings",
    "convert_dwg_to_dxf",
    "detect_view_role",
    "extract_dxf_metadata",
    "normalize_raster",
    "render_dwg",
    "render_dxf",
    "render_edrawings",
    "render_input",
    "render_inputs",
    "render_pdf",
]
