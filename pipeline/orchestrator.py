"""End-to-end Draw2Part orchestration.

The stage modules deliberately remain usable on their own.  This module is the
small state machine that joins them, persists resumable state, and emits the
same event dictionaries consumed by the FastAPI SSE bridge.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from PIL import Image

from pipeline.arbitration import arbitrate_findings, retire_stale_amended_extraction
from pipeline.claude_extract import ExtractionSelection, select_extraction
from pipeline.codex_macrogen import MacroGenerationError, generate_macro_package
from pipeline.codex_review import review_extraction
from pipeline.config import Settings, get_settings
from pipeline.ingest import SUPPORTED_EXTENSIONS, validate_part_id
from pipeline.io_utils import atomic_write_json, atomic_write_text, content_hash, read_json
from pipeline.ocr_check import run_ocr_check
from pipeline.prevalidate import prevalidate_build
from pipeline.render import RENDER_PIPELINE_VERSION, render_inputs
from pipeline.resolver import resolve_pipeline
from pipeline.review import generate_engineering_review
from pipeline.schema import BuildPlan, DispositionRecord, DrawingExtraction, ResolutionResult
from pipeline.sequencer import deterministic_hash, make_build_plan
from pipeline.sw_build import (
    SolidWorksBuildError,
    bind_cad_artifact_provenance,
    bind_prevalidation_artifact_provenance,
    current_cad_artifact,
    mark_cad_artifact_verification,
    retire_prior_cad_artifacts,
    run_solidworks_build,
)
from pipeline.usage_log import summarize_usage
from pipeline.verify import verify_model

STAGES = tuple(f"S{number}" for number in range(8))


class PipelineRunError(RuntimeError):
    """A user-facing hard pipeline failure with persisted stage context."""


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _plain(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "as_dict"):
        return value.as_dict()
    return value


def _part_workspace(part_id: str, settings: Settings) -> tuple[Path, Path, Path, Path]:
    safe_id = validate_part_id(part_id)
    root = settings.parts_dir.resolve()
    part_dir = (root / safe_id).resolve()
    try:
        part_dir.relative_to(root)
    except ValueError as exc:  # defense in depth for non-HTTP callers
        raise PipelineRunError("Part path escapes the configured parts directory") from exc
    if part_dir.parent != root or not part_dir.is_dir():
        raise PipelineRunError(f"Part {safe_id!r} does not exist")
    input_dir = part_dir / "input"
    renders_dir = part_dir / "renders"
    output_dir = part_dir / "output"
    for directory in (input_dir, renders_dir, output_dir):
        directory.mkdir(parents=True, exist_ok=True)
    return part_dir, input_dir, renders_dir, output_dir


def _option_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    raise PipelineRunError(f"{name} must be a boolean")


def _configured(settings: Settings, options: Mapping[str, Any]) -> Settings:
    updates: dict[str, Any] = {}
    if "commit_mode" in options:
        updates["commit_mode"] = _option_bool(options["commit_mode"], "commit_mode")
    if "strict_gate" in options:
        updates["strict_gate"] = _option_bool(options["strict_gate"], "strict_gate")
    if "arbitration_rounds" in options:
        rounds = int(options["arbitration_rounds"])
        if not 0 <= rounds <= 5:
            raise PipelineRunError("arbitration_rounds must be between 0 and 5")
        updates["arbitration_max_rounds"] = rounds
    if "enable_solidworks_build" in options:
        updates["enable_solidworks_build"] = _option_bool(
            options["enable_solidworks_build"], "enable_solidworks_build"
        )
    return Settings.model_validate({**settings.model_dump(), **updates})


class _RunState:
    def __init__(
        self,
        part_id: str,
        output_dir: Path,
        options: Mapping[str, Any],
        emit: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        self.part_id = part_id
        self.output_dir = output_dir
        self.emit_callback = emit
        self.run_id = str(options.get("run_id") or uuid4().hex)
        self.started = time.monotonic()
        self.stage_started: dict[str, float] = {}
        self.document: dict[str, Any] = {
            "part_id": part_id,
            "run_id": self.run_id,
            "status": "running",
            "started_at": _utc_now(),
            "updated_at": _utc_now(),
            "options": dict(options),
            "stages": {
                stage: {"status": "queued", "message": "Waiting", "elapsed": 0.0}
                for stage in STAGES
            },
        }
        self._persist()

    @property
    def path(self) -> Path:
        return self.output_dir / "pipeline_state.json"

    def _persist(self) -> None:
        self.document["updated_at"] = _utc_now()
        atomic_write_json(self.path, self.document)

    def event(
        self,
        stage: str,
        status: str,
        message: str,
        *,
        substage: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        stage = stage.upper()
        if stage not in STAGES:
            raise ValueError(f"Unknown pipeline stage {stage}")
        now = time.monotonic()
        if status == "running":
            self.stage_started.setdefault(stage, now)
        elapsed = now - self.stage_started.get(stage, now)
        record = self.document["stages"][stage]
        record.update(
            {
                "status": status,
                "message": message,
                "elapsed": round(elapsed, 3),
                "updated_at": _utc_now(),
            }
        )
        if details:
            record.setdefault("details", {}).update(_plain(dict(details)))
        if substage:
            record.setdefault("substages", {})[substage] = {
                "status": status,
                "message": message,
            }
        self._persist()
        payload: dict[str, Any] = {
            "part_id": self.part_id,
            "run_id": self.run_id,
            "stage": stage,
            "status": status,
            "message": message,
            "elapsed": round(elapsed, 3),
        }
        if substage:
            payload["substage"] = substage
        if details:
            payload["details"] = _plain(dict(details))
        if self.emit_callback is not None:
            try:
                self.emit_callback(payload)
            except Exception:
                # Telemetry must never change the engineering result.
                pass

    def skip_remaining(self, after_stage: str, reason: str) -> None:
        start = STAGES.index(after_stage) + 1
        for stage in STAGES[start:]:
            if self.document["stages"][stage]["status"] == "queued":
                self.event(stage, "skipped", reason)

    def set_active_extraction(
        self,
        path: Path,
        kind: str,
        provenance: Mapping[str, Any] | None = None,
    ) -> None:
        """Persist the one extraction artifact downstream stages consume."""

        resolved = path.resolve()
        try:
            artifact = resolved.relative_to(self.output_dir.resolve()).as_posix()
        except ValueError as exc:
            raise PipelineRunError(
                "Active extraction must be inside the part output folder"
            ) from exc
        record = {"artifact": artifact, "kind": kind, "run_id": self.run_id}
        if provenance:
            record["provenance"] = _plain(dict(provenance))
        self.document["active_extraction_artifact"] = artifact
        self.document["active_extraction"] = record
        self._persist()

    def finish(self, status: str, result: Mapping[str, Any] | None = None) -> None:
        self.document["status"] = status
        self.document["finished_at"] = _utc_now()
        self.document["elapsed"] = round(time.monotonic() - self.started, 3)
        if result is not None:
            self.document["result"] = _plain(dict(result))
        self._persist()


def _input_files(input_dir: Path) -> list[Path]:
    return sorted(
        (
            item
            for item in input_dir.iterdir()
            if item.is_file() and item.suffix.lower() in SUPPORTED_EXTENSIONS
        ),
        key=lambda item: item.name.casefold(),
    )


def _safe_manifest_renders(part_dir: Path, payload: Mapping[str, Any]) -> list[Path]:
    result: list[Path] = []
    render_hashes = payload.get("render_sha256")
    if not isinstance(render_hashes, Mapping):
        return []
    for raw in payload.get("render_paths", []):
        relative = str(raw).replace("\\", "/")
        candidate = (part_dir / relative).resolve()
        try:
            candidate.relative_to(part_dir.resolve())
        except ValueError:
            return []
        if not candidate.is_file() or candidate.suffix.lower() != ".png":
            return []
        expected = str(render_hashes.get(relative) or "")
        if not expected or _file_sha256(candidate) != expected:
            return []
        result.append(candidate)
    evidence_hashes = payload.get("evidence_sha256", {})
    if not isinstance(evidence_hashes, Mapping):
        return []
    for raw in payload.get("evidence_paths", []):
        relative = str(raw).replace("\\", "/")
        candidate = (part_dir / relative).resolve()
        try:
            candidate.relative_to(part_dir.resolve())
        except ValueError:
            return []
        expected = str(evidence_hashes.get(relative) or "")
        if (
            not candidate.is_file()
            or candidate.suffix.lower() != ".json"
            or not expected
            or _file_sha256(candidate) != expected
        ):
            return []
    return result


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _render_stage(
    part_dir: Path,
    inputs: list[Path],
    renders_dir: Path,
    output_dir: Path,
    settings: Settings,
) -> tuple[list[Path], dict[str, Any], str]:
    input_digest = content_hash(
        *inputs,
        {
            "render_pipeline_version": RENDER_PIPELINE_VERSION,
            "max_image_long_edge": settings.max_image_long_edge,
            "cap_pdf_long_edge": settings.cap_pdf_long_edge,
            "max_pdf_pages": settings.max_pdf_pages,
            "oda_converter": str(settings.oda_converter),
        },
    )
    manifest_path = output_dir / "render_manifest.json"
    try:
        manifest = read_json(manifest_path, {})
    except (OSError, UnicodeError, TypeError, ValueError):
        manifest = {}
    if isinstance(manifest, Mapping) and manifest.get("input_hash") == input_digest:
        cached = _safe_manifest_renders(part_dir, manifest)
        if cached:
            return cached, dict(manifest), "cache"

    results = render_inputs(inputs, renders_dir, settings=settings)
    render_paths = [artifact.path for result in results for artifact in result.renders]
    evidence_paths = [
        result.vector_metadata_path for result in results if result.vector_metadata_path is not None
    ]
    relative_renders = [path.relative_to(part_dir).as_posix() for path in render_paths]
    relative_evidence = [path.relative_to(part_dir).as_posix() for path in evidence_paths]
    payload = {
        "input_hash": input_digest,
        "render_pipeline_version": RENDER_PIPELINE_VERSION,
        "inputs": [str(path.relative_to(part_dir)) for path in inputs],
        "render_paths": relative_renders,
        "render_sha256": {
            relative: _file_sha256(path)
            for relative, path in zip(relative_renders, render_paths, strict=True)
        },
        "evidence_paths": relative_evidence,
        "evidence_sha256": {
            relative: _file_sha256(path)
            for relative, path in zip(relative_evidence, evidence_paths, strict=True)
        },
        "results": [result.as_dict() for result in results],
        "manual_required": [
            result.manual_instructions for result in results if result.needs_manual_conversion
        ],
        "warnings": [warning for result in results for warning in result.warnings],
    }
    atomic_write_json(manifest_path, payload)
    return render_paths, payload, "rendered"


def _view_box(raw: Any, width: int, height: int) -> tuple[int, int, int, int] | None:
    if not isinstance(raw, Mapping):
        return None
    values = [raw.get(name) for name in ("x_min", "y_min", "x_max", "y_max")]
    if any(value is None for value in values):
        return None
    coords = [float(value) for value in values]
    if max(abs(value) for value in coords) <= 1.01:
        coords = [coords[0] * width, coords[1] * height, coords[2] * width, coords[3] * height]
    x0, y0, x1, y1 = coords
    box = (
        max(0, int(min(x0, x1))),
        max(0, int(min(y0, y1))),
        min(width, int(max(x0, x1))),
        min(height, int(max(y0, y1))),
    )
    return box if box[2] - box[0] >= 32 and box[3] - box[1] >= 32 else None


def _split_detected_views(
    render_paths: list[Path], extraction: Mapping[str, Any], renders_dir: Path
) -> list[Path]:
    """Compatibility wrapper returning review paths with logical-view crops."""

    review_paths, _, _ = _prepare_review_views(render_paths, extraction, renders_dir)
    return review_paths


def _remap_crop_region(raw: Any, frame: Mapping[str, Any]) -> dict[str, float] | None:
    """Map a source-sheet box into the normalized coordinate frame of a crop."""

    if isinstance(raw, Mapping):
        values = [raw.get(name) for name in ("x_min", "y_min", "x_max", "y_max")]
    elif isinstance(raw, (list, tuple)) and len(raw) == 4:
        values = list(raw)
    else:
        return None
    if any(value is None for value in values):
        return None
    try:
        coords = [float(value) for value in values]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in coords):
        return None
    width, height = frame["source_size"]
    if max(abs(value) for value in coords) > 1.01:
        coords = [coords[0] / width, coords[1] / height, coords[2] / width, coords[3] / height]
    x0, y0, x1, y1 = (
        min(coords[0], coords[2]),
        min(coords[1], coords[3]),
        max(coords[0], coords[2]),
        max(coords[1], coords[3]),
    )
    crop_x0, crop_y0, crop_x1, crop_y1 = frame["source_box_normalized"]
    x0, y0 = max(x0, crop_x0), max(y0, crop_y0)
    x1, y1 = min(x1, crop_x1), min(y1, crop_y1)
    if x1 <= x0 or y1 <= y0:
        return None
    crop_width, crop_height = crop_x1 - crop_x0, crop_y1 - crop_y0
    mapped = {
        "x_min": (x0 - crop_x0) / crop_width,
        "y_min": (y0 - crop_y0) / crop_height,
        "x_max": (x1 - crop_x0) / crop_width,
        "y_max": (y1 - crop_y0) / crop_height,
    }
    return {key: round(max(0.0, min(1.0, value)), 10) for key, value in mapped.items()}


def _review_extraction_for_crops(
    extraction: Mapping[str, Any], frames: Mapping[str, Mapping[str, Any]]
) -> dict[str, Any]:
    """Return a review-only extraction whose regions match generated crops.

    Claude's contract deliberately stores every region in the full source-sheet
    frame.  OCR and Codex inspect logical-view crops, so this deep copy remaps
    region-bearing records and their view references without mutating S1.
    """

    review = copy.deepcopy(dict(extraction))

    def remap_view_id(value: Any) -> Any:
        frame = frames.get(str(value))
        return frame["review_view_id"] if frame else value

    def visit(value: Any) -> None:
        if isinstance(value, list):
            for child in value:
                visit(child)
            return
        if not isinstance(value, dict):
            return

        original_source_id = value.get("source_view_id")
        source_frame = frames.get(str(original_source_id))
        if source_frame is not None:
            if "region" in value:
                mapped = _remap_crop_region(value.get("region"), source_frame)
                if mapped is None:
                    value.pop("region", None)
                else:
                    value["region"] = mapped
            value["source_view_id"] = source_frame["review_view_id"]

        original_view_id = value.get("view_id")
        view_frame = frames.get(str(original_view_id))
        if view_frame is not None and "bounding_box" in value:
            value["bounding_box"] = {
                "x_min": 0.0,
                "y_min": 0.0,
                "x_max": 1.0,
                "y_max": 1.0,
            }
            value["view_id"] = view_frame["review_view_id"]

        for prefix in ("from", "to"):
            id_key, region_key = f"{prefix}_view_id", f"{prefix}_region"
            original_id = value.get(id_key)
            frame = frames.get(str(original_id))
            if frame is not None:
                if region_key in value:
                    mapped = _remap_crop_region(value.get(region_key), frame)
                    if mapped is None:
                        value.pop(region_key, None)
                    else:
                        value[region_key] = mapped
                value[id_key] = frame["review_view_id"]

        if isinstance(value.get("source_view_ids"), list):
            value["source_view_ids"] = [
                remap_view_id(view_id) for view_id in value["source_view_ids"]
            ]

        for child in value.values():
            visit(child)

    visit(review)
    return review


def _prepare_review_views(
    render_paths: list[Path], extraction: Mapping[str, Any], renders_dir: Path
) -> tuple[list[Path], dict[str, Any], dict[str, dict[str, Any]]]:
    """Create view crops plus a coordinate-correct extraction for OCR/review."""

    views = extraction.get("views", [])
    if len(render_paths) != 1 or not isinstance(views, list) or len(views) < 2:
        return render_paths, copy.deepcopy(dict(extraction)), {}
    source = render_paths[0]
    split_paths: list[Path] = []
    frames: dict[str, dict[str, Any]] = {}
    used_stems: dict[str, str] = {}
    (renders_dir / "views").mkdir(parents=True, exist_ok=True)
    with Image.open(source) as opened:
        image = opened.convert("RGB")
        for index, view in enumerate(views, start=1):
            if not isinstance(view, Mapping):
                continue
            box = _view_box(view.get("bounding_box"), image.width, image.height)
            if box is None:
                continue
            original_view_id = str(view.get("view_id") or index)
            view_id = re.sub(r"[^A-Za-z0-9_-]+", "_", original_view_id)[:60] or str(index)
            prior = used_stems.get(view_id)
            if prior is not None and prior != original_view_id:
                view_id = f"{view_id[:50]}_{content_hash(original_view_id)[:8]}"
            used_stems[view_id] = original_view_id
            # Keep normalized S0 renders untouched. A subdirectory also permits
            # a logical view id to equal the full-sheet render stem.
            target = renders_dir / "views" / f"{view_id}.png"
            image.crop(box).save(target)
            split_paths.append(target)
            frames[original_view_id] = {
                "source_view_id": original_view_id,
                "review_view_id": view_id,
                "source_size": [image.width, image.height],
                "source_box_px": list(box),
                "source_box_normalized": [
                    box[0] / image.width,
                    box[1] / image.height,
                    box[2] / image.width,
                    box[3] / image.height,
                ],
                "path": target,
            }
        if not split_paths:
            return render_paths, copy.deepcopy(dict(extraction)), {}
        full_sheet = source
        if source.stem in {path.stem for path in split_paths}:
            alias = renders_dir / "views" / f"__full_sheet_{content_hash(source)[:10]}.png"
            image.save(alias)
            full_sheet = alias
    review_extraction = _review_extraction_for_crops(extraction, frames)
    crop_view_ids = {str(frame["review_view_id"]) for frame in frames.values()}
    for dimension in review_extraction.get("dimensions", []):
        if not isinstance(dimension, dict) or "region" not in dimension:
            continue
        source_view_id = str(dimension.get("source_view_id") or "")
        if source_view_id not in crop_view_ids:
            # An unassigned/unknown source id still carries source-sheet
            # coordinates. Bind it only to the retained full sheet so OCR does
            # not apply that box independently to every logical-view crop.
            dimension["source_view_id"] = full_sheet.stem
    return [full_sheet, *split_paths], review_extraction, frames


def _findings_for_crop_frames(
    findings: list[dict[str, Any]], frames: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Retain crop lookup ids while restoring canonical source-view provenance."""

    inverse = {str(frame["review_view_id"]): frame for frame in frames.values()}
    prepared = copy.deepcopy(findings)
    for finding in prepared:
        review_view_id = str(finding.get("view_id") or "")
        frame = inverse.get(review_view_id)
        if frame is not None:
            # arbitration._crop_findings selects by view_id; downstream audit
            # normalization prefers source_view_id and should retain Claude's
            # original logical view id.
            finding["source_view_id"] = frame["source_view_id"]
    return prepared


def _source_region_from_crop(raw: Any, frame: Mapping[str, Any]) -> list[float] | None:
    """Map a crop-relative finding region back to its full source render."""

    if isinstance(raw, Mapping):
        values = [raw.get(name) for name in ("x_min", "y_min", "x_max", "y_max")]
    elif isinstance(raw, (list, tuple)) and len(raw) == 4:
        values = list(raw)
    else:
        return None
    if any(value is None for value in values):
        return None
    try:
        coords = [float(value) for value in values]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in coords):
        return None
    if max(abs(value) for value in coords) > 1.01:
        box = frame["source_box_px"]
        crop_width, crop_height = box[2] - box[0], box[3] - box[1]
        coords = [
            coords[0] / crop_width,
            coords[1] / crop_height,
            coords[2] / crop_width,
            coords[3] / crop_height,
        ]
    x0, y0, x1, y1 = (
        min(coords[0], coords[2]),
        min(coords[1], coords[3]),
        max(coords[0], coords[2]),
        max(coords[1], coords[3]),
    )
    crop_x0, crop_y0, crop_x1, crop_y1 = frame["source_box_normalized"]
    crop_width, crop_height = crop_x1 - crop_x0, crop_y1 - crop_y0
    mapped = [
        crop_x0 + max(0.0, min(1.0, x0)) * crop_width,
        crop_y0 + max(0.0, min(1.0, y0)) * crop_height,
        crop_x0 + max(0.0, min(1.0, x1)) * crop_width,
        crop_y0 + max(0.0, min(1.0, y1)) * crop_height,
    ]
    return [round(value, 10) for value in mapped]


def _canonicalize_review_findings(
    findings: list[dict[str, Any]],
    frames: Mapping[str, Mapping[str, Any]],
    *,
    source_render: Path,
    full_sheet_render: Path,
    render_lookup: Mapping[str, Path] | None = None,
) -> list[dict[str, Any]]:
    """Persist findings in the full-sheet frame used by the UI.

    Arbitration still receives the untouched crop-relative copy.  Persisted
    records name the actual normalized source render and retain logical/crop ids
    as provenance, so a consumer never applies crop coordinates to a full sheet.
    """

    inverse = {str(frame["review_view_id"]): frame for frame in frames.values()}
    lookup = dict(render_lookup or {})
    lookup[source_render.stem] = source_render
    lookup[full_sheet_render.stem] = source_render
    canonical = copy.deepcopy(findings)
    for finding in canonical:
        review_view_id = str(finding.get("view_id") or "")
        frame = inverse.get(review_view_id)
        owning_render = source_render
        if frame is not None:
            if "region" in finding:
                mapped = _source_region_from_crop(finding.get("region"), frame)
                if mapped is None:
                    finding.pop("region", None)
                else:
                    finding["region"] = mapped
            finding["logical_view_id"] = frame["source_view_id"]
            finding["crop_view_id"] = review_view_id
        elif review_view_id in lookup:
            owning_render = lookup[review_view_id]
        elif (frames or len(lookup) > 1) and review_view_id not in {
            source_render.stem,
            full_sheet_render.stem,
        }:
            # The model did not identify which supplied image owns this region;
            # suppress an unsafe thumbnail rather than misplace the rectangle.
            finding.pop("region", None)
            unresolved_id = review_view_id or "unresolved_view"
            finding["view_id"] = unresolved_id
            finding["source_view_id"] = unresolved_id
            finding["coordinate_frame"] = "unresolved_source_render"
            finding.pop("source_render", None)
            continue
        finding["view_id"] = owning_render.stem
        finding["source_view_id"] = owning_render.stem
        finding["coordinate_frame"] = "source_render_normalized"
        finding["source_render"] = owning_render.name
    return canonical


def _parse_structured_spec(text: str, supplied: Any = None) -> dict[str, Any]:
    if isinstance(supplied, Mapping):
        return dict(supplied)
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    result: dict[str, Any] = {}
    pattern = re.compile(
        r"^\s*(?P<key>[A-Za-z][A-Za-z0-9_.:-]*)\s*(?:=|:)\s*"
        r"(?P<value>[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*$"
    )
    for line in text.splitlines():
        match = pattern.fullmatch(line)
        if match:
            result[match.group("key")] = float(match.group("value"))
    return result


def _normalize_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    severity = {
        "info": "INFO",
        "warning": "MEDIUM",
        "error": "HIGH",
        "critical": "CRITICAL",
    }
    normalized: list[dict[str, Any]] = []
    for index, item in enumerate(findings, start=1):
        region = item.get("region")
        if isinstance(region, (list, tuple)) and len(region) == 4:
            try:
                x0, y0, x1, y1 = (float(value) for value in region)
                if all(math.isfinite(value) for value in (x0, y0, x1, y1)):
                    region = {
                        "x_min": min(x0, x1),
                        "y_min": min(y0, y1),
                        "x_max": max(x0, x1),
                        "y_max": max(y0, y1),
                    }
                else:
                    region = None
            except (TypeError, ValueError):
                region = None
        payload: dict[str, Any] = {
            "finding_id": str(item.get("finding_id") or item.get("id") or f"RV-{index:03d}"),
            "kind": str(item.get("kind") or "other"),
            "claude_said": item.get("claude_said"),
            "evidence": str(item.get("evidence") or "Unresolved model-review discrepancy"),
            "source_view_id": item.get("source_view_id") or item.get("view_id"),
            "target_id": item.get("target_id"),
            "severity": severity.get(str(item.get("severity") or "warning").lower(), "MEDIUM"),
        }
        if (
            isinstance(region, Mapping)
            and region.get("x_max") != region.get("x_min")
            and region.get("y_max") != region.get("y_min")
        ):
            payload["region"] = dict(region)
        normalized.append(payload)
    return normalized


def _resolution(
    extraction: Mapping[str, Any],
    output_dir: Path,
    part_id: str,
    *,
    structured_spec: Mapping[str, Any],
    arithmetic_chains: Mapping[str, Any],
    residual_findings: list[dict[str, Any]],
    commit_mode: bool,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], bool]:
    cache_key = content_hash(
        extraction,
        structured_spec,
        arithmetic_chains,
        residual_findings,
        {"commit_mode": commit_mode},
    )
    cache_path = output_dir / ".resolution_cache.json"
    resolved_path = output_dir / f"{part_id}_resolved.json"
    plan_path = output_dir / f"{part_id}_build_plan.json"
    dispositions_path = output_dir / f"{part_id}_dispositions.json"
    try:
        cache = read_json(cache_path, {})
    except (OSError, UnicodeError, TypeError, ValueError):
        cache = {}
    if (
        isinstance(cache, Mapping)
        and cache.get("key") == cache_key
        and isinstance(cache.get("artifacts"), Mapping)
        and resolved_path.is_file()
        and plan_path.is_file()
        and dispositions_path.is_file()
    ):
        expected_hashes = cache["artifacts"]
        paths = {
            "resolved": resolved_path,
            "build_plan": plan_path,
            "dispositions": dispositions_path,
        }
        hashes_match = all(
            isinstance(expected_hashes.get(name), str)
            and _file_sha256(path) == expected_hashes[name]
            for name, path in paths.items()
        )
        if hashes_match:
            try:
                resolved_model = ResolutionResult.model_validate(read_json(resolved_path))
                plan_model = BuildPlan.model_validate(read_json(plan_path))
                disposition_models = [
                    DispositionRecord.model_validate(item)
                    for item in read_json(dispositions_path, [])
                ]
                rebuilt_plan = make_build_plan(resolved_model)
                plan_hash = deterministic_hash(plan_model)
                plan_is_consistent = (
                    bool(plan_model.deterministic_hash)
                    and plan_model.deterministic_hash == plan_hash
                    and plan_model.model_dump(mode="json") == rebuilt_plan.model_dump(mode="json")
                    and cache.get("build_plan_hash") == plan_hash
                )
            except (TypeError, ValueError):
                plan_is_consistent = False
            if plan_is_consistent:
                resolved = resolved_model.model_dump(mode="json")
                plan = plan_model.model_dump(mode="json")
                dispositions = [item.model_dump(mode="json") for item in disposition_models]
                return resolved, plan, dispositions, True

    bundle = resolve_pipeline(
        extraction,
        structured_spec=structured_spec,
        arithmetic_chains=arithmetic_chains,
        residual_findings=_normalize_findings(residual_findings),
        commit_mode=commit_mode,
    )
    resolved = bundle.resolved.model_dump(mode="json")
    plan = bundle.build_plan.model_dump(mode="json")
    dispositions = [item.model_dump(mode="json") for item in bundle.dispositions]
    atomic_write_json(resolved_path, resolved)
    atomic_write_json(plan_path, plan)
    atomic_write_json(dispositions_path, dispositions)
    atomic_write_json(
        cache_path,
        {
            "key": cache_key,
            "build_plan_hash": plan.get("deterministic_hash"),
            "artifacts": {
                "resolved": _file_sha256(resolved_path),
                "build_plan": _file_sha256(plan_path),
                "dispositions": _file_sha256(dispositions_path),
            },
        },
    )
    return resolved, plan, dispositions, False


def _failure_review(
    part_id: str,
    output_dir: Path,
    *,
    message: str,
    stage: str,
    review_findings: Any = None,
    arbitration_log: Any = None,
) -> None:
    generate_engineering_review(
        part_id,
        output_dir,
        verification={"status": "failed", "errors": [f"{stage}: {message}"], "checks": []},
        review_findings=review_findings,
        arbitration_log=arbitration_log,
    )


def _write_direct_s6_compatibility(
    part_id: str, output_dir: Path, payload: Mapping[str, Any]
) -> None:
    """Mirror direct-COM results to the architecture's standard S6 artifacts."""

    macro_result = {
        "stage": "S6",
        "status": payload.get("status"),
        "automated": payload.get("automated", True),
        "feature_results": payload.get("feature_results", []),
        "measurements": payload.get("measurements"),
        "sldprt_path": payload.get("sldprt_path"),
        "stl_path": payload.get("stl_path"),
        "errors": payload.get("errors", []),
        "warnings": payload.get("warnings", []),
        "manual_instructions": payload.get("manual_instructions"),
        "direct_status": payload.get("direct_status"),
        "macro_archive": payload.get("macro_archive"),
    }
    atomic_write_json(output_dir / "macros" / "logs" / "macro_result.json", macro_result)
    lines = [
        "DRAW2PART SOLIDWORKS MODEL CHECK",
        f"PART: {part_id}",
        f"STATUS: {str(payload.get('status') or 'unknown').upper()}",
        f"SLDPRT: {payload.get('sldprt_path') or '(not written)'}",
        f"STL: {payload.get('stl_path') or '(not written)'}",
        f"FEATURE RESULTS: {len(payload.get('feature_results') or [])}",
    ]
    for error in payload.get("errors") or []:
        lines.append(f"ERROR: {error}")
    for warning in payload.get("warnings") or []:
        lines.append(f"WARNING: {warning}")
    if payload.get("manual_instructions"):
        lines.extend(("", "MANUAL HANDOFF:", str(payload["manual_instructions"])))
    atomic_write_text(output_dir / f"{part_id}_model_check.txt", "\n".join(lines) + "\n")


def _manualize_existing_session_refusal(
    part_id: str,
    output_dir: Path,
    direct_result: Mapping[str, Any],
    macro_result: Mapping[str, Any],
) -> dict[str, Any]:
    """Turn a safe ownership refusal into an explicit manual S6 handoff."""

    archive = macro_result.get("archive") if macro_result.get("status") == "pass" else None
    run_all = output_dir / "macros" / "RUN_ALL.vba"
    if archive:
        instructions = (
            "Draw2Part left the existing SOLIDWORKS session untouched because it could not "
            "prove ownership. Close that session and rerun S6 for safe automation, or open "
            f"the intended part session and run {run_all}. Macro package: {archive}"
        )
    else:
        instructions = (
            "Draw2Part left the existing SOLIDWORKS session untouched because it could not "
            "prove ownership. No mechanically approved macro package is available; repair S4, "
            "close the existing session, and rerun S6."
        )
    warnings = [str(item) for item in direct_result.get("warnings") or []]
    warnings.extend(f"Direct builder detail: {item}" for item in direct_result.get("errors") or [])
    handoff_notice = (
        "Existing SOLIDWORKS session was not modified; manual macro handoff is required."
    )
    if handoff_notice not in warnings:
        warnings.append(handoff_notice)
    return {
        **dict(direct_result),
        "status": "manual_required",
        "direct_status": "existing_session_refused",
        "automated": False,
        "errors": [],
        "warnings": warnings,
        "manual_instructions": instructions,
        "macro_archive": archive,
        "part_id": part_id,
    }


def run_part(
    part_id: str,
    options: Mapping[str, Any] | None = None,
    emit: Callable[[dict[str, Any]], None] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Run S0-S7 synchronously for one existing part workspace.

    Model calls are naturally skipped or blocked according to their adapter
    contracts.  Hard engineering failures are persisted and then raised so an
    API background task can mark the run failed instead of falsely completing.
    """

    options = dict(options or {})
    config = _configured(settings or get_settings(), options)
    part_dir, input_dir, renders_dir, output_dir = _part_workspace(part_id, config)
    state = _RunState(part_id, output_dir, options, emit)
    stale_amended_removed = False
    current_stage = "S0"
    findings: list[dict[str, Any]] = []
    canonical_findings: list[dict[str, Any]] = []
    arbitration_log: dict[str, Any] = {}
    dispositions: list[dict[str, Any]] = []
    prevalidation: Any = None
    sw_result: Any = None
    verification: Any = None
    cad_context: dict[str, Any] | None = None
    try:
        retirement = retire_prior_cad_artifacts(output_dir, state.run_id)
        artifact_epoch_ns = time.time_ns()
        state.document["cad_artifact_retirement"] = retirement
        state.document["cad_artifact_epoch_ns"] = artifact_epoch_ns
        stale_amended_removed = retire_stale_amended_extraction(part_dir)
        state.document["stale_amended_extraction_removed"] = stale_amended_removed
        state._persist()
        # S0: files are already verbatim in input/ because upload creates the
        # workspace before a run.  Here we normalize them idempotently.
        state.event("S0", "running", "Normalizing drawing inputs")
        inputs = _input_files(input_dir)
        if not inputs:
            raise PipelineRunError("No supported drawing exists in the part input folder")
        render_paths, render_manifest, render_source = _render_stage(
            part_dir, inputs, renders_dir, output_dir, config
        )
        if not render_paths:
            guidance = "; ".join(render_manifest.get("manual_required", []))
            raise PipelineRunError(guidance or "No normalized render could be produced")
        s0_status = (
            "flagged"
            if render_manifest.get("warnings") or render_manifest.get("manual_required")
            else "pass"
        )
        state.event(
            "S0",
            s0_status,
            f"{len(render_paths)} render(s) ready ({render_source})",
            details={"render_count": len(render_paths), "cache": render_source == "cache"},
        )

        # S1: the first raw JSON is immutable. Non-reuse runs select an
        # input/spec/prompt/model-keyed version without overwriting that file.
        current_stage = "S1"
        state.event("S1", "running", "Extracting views, dimensions, and features with Claude")
        must_meet_path = part_dir / "must_meet_spec.txt"
        must_meet_text = (
            must_meet_path.read_text(encoding="utf-8-sig") if must_meet_path.is_file() else ""
        )
        source_path = output_dir / "extraction_source.json"
        try:
            source_record = read_json(source_path, {})
        except (OSError, UnicodeError, TypeError, ValueError):
            source_record = {}
        render_hash = str(render_manifest["input_hash"])
        raw_extraction_path = output_dir / f"{part_id}_extraction.json"
        raw_preexisted = raw_extraction_path.is_file()
        reuse_raw = options.get("reuse_extraction", options.get("from_json", False))
        reuse_existing = _option_bool(reuse_raw, "reuse_extraction")
        canonical_record = (
            source_record.get("canonical", {}) if isinstance(source_record, Mapping) else {}
        )
        canonical_record_is_trusted = bool(
            isinstance(canonical_record, Mapping)
            and canonical_record.get("artifact") == raw_extraction_path.name
            and canonical_record.get("provenance_status") != "legacy_artifact_assumed_current"
        )
        canonical_input_hash = (
            canonical_record.get("input_hash") if canonical_record_is_trusted else None
        )
        if reuse_existing and raw_preexisted and canonical_input_hash not in {None, render_hash}:
            raise PipelineRunError(
                "reuse_extraction cannot consume the canonical S1 artifact because its input hash "
                "differs; disable reuse to create/select a versioned extraction for these inputs"
            )
        selection: ExtractionSelection = select_extraction(
            part_dir,
            render_paths,
            must_meet_spec=must_meet_text,
            reuse_existing=reuse_existing,
            settings=config,
            run_id=state.run_id,
            input_hash=render_hash,
            allow_unbound_reuse=_option_bool(
                options.get("allow_unbound_extraction_reuse", False),
                "allow_unbound_extraction_reuse",
            ),
        )
        extraction = DrawingExtraction.model_validate(selection.extraction).model_dump(mode="json")
        active_s1_path = selection.artifact_path
        active_s1_artifact = active_s1_path.resolve().relative_to(output_dir.resolve()).as_posix()

        # Preserve legacy top-level input_hash while recording complete
        # canonical/version/active provenance for newer readers.
        source_document = dict(source_record) if isinstance(source_record, Mapping) else {}
        binding_raw = selection.provenance.get("canonical_binding")
        canonical_binding = dict(binding_raw) if isinstance(binding_raw, Mapping) else {}
        if not raw_preexisted:
            canonical_input_hash = render_hash
        elif selection.artifact_path == raw_extraction_path and canonical_binding:
            canonical_input_hash = str(canonical_binding.get("input_hash") or "") or None

        if canonical_input_hash is not None:
            source_document["input_hash"] = canonical_input_hash
            canonical = dict(canonical_record) if canonical_record_is_trusted else {}
            canonical.update(
                {
                    "artifact": raw_extraction_path.name,
                    "input_hash": canonical_input_hash,
                }
            )
            if not raw_preexisted:
                canonical.update(
                    {
                        "created_run_id": state.run_id,
                        "source": selection.source,
                        **selection.provenance,
                    }
                )
            elif canonical_binding:
                canonical.update(
                    {
                        "binding_source": canonical_binding.get("binding_source"),
                        "cache_key": canonical_binding.get("cache_key"),
                        "artifact_sha256": canonical_binding.get("artifact_sha256"),
                    }
                )
                canonical.pop("provenance_status", None)
            source_document["canonical"] = canonical
        else:
            source_document.pop("input_hash", None)
            source_document.pop("canonical", None)
        versions_raw = source_document.get("versions", {})
        versions = dict(versions_raw) if isinstance(versions_raw, Mapping) else {}
        if selection.cache_key:
            versions[selection.cache_key] = {
                "artifact": active_s1_artifact,
                "kind": selection.kind,
                "source": selection.source,
                "run_id": state.run_id,
                **selection.provenance,
            }
        source_document["versions"] = versions
        active_provenance = {
            "artifact": active_s1_artifact,
            "kind": selection.kind,
            "source": selection.source,
            "run_id": state.run_id,
            **selection.provenance,
        }
        source_document["active"] = active_provenance
        atomic_write_json(source_path, source_document)
        state.set_active_extraction(active_s1_path, selection.kind, active_provenance)
        review_renders, crop_extraction, crop_frames = _prepare_review_views(
            render_paths, extraction, renders_dir
        )
        crop_extraction = DrawingExtraction.model_validate(crop_extraction).model_dump(mode="json")
        state.event(
            "S1",
            "flagged" if extraction.get("extraction_warnings") else "pass",
            f"Extracted {len(extraction.get('features', []))} features and {len(extraction.get('dimensions', []))} dimensions",
            details={
                "feature_count": len(extraction.get("features", [])),
                "dimension_count": len(extraction.get("dimensions", [])),
                "view_count": len(extraction.get("views", [])),
                "active_extraction_artifact": active_s1_artifact,
                "extraction_kind": selection.kind,
                "extraction_source": selection.source,
                "request_cache_key": selection.cache_key,
                "view_crop_count": len(crop_frames),
            },
        )

        # S2a-S2c: each substage reports into the parent S2 row.
        current_stage = "S2"
        state.event("S2", "running", "Running deterministic OCR", substage="S2a")
        ocr = run_ocr_check(
            review_renders, crop_extraction, output_dir / "ocr_tokens.json", settings=config
        )
        state.event(
            "S2",
            "flagged" if ocr.get("status") != "pass" else "running",
            f"OCR found {len(ocr.get('tokens', []))} tokens",
            substage="S2a",
            details={"ocr_tokens": len(ocr.get("tokens", []))},
        )
        try:
            state.event(
                "S2", "running", "Codex is checking extraction discrepancies", substage="S2b"
            )
            review = review_extraction(
                part_dir,
                review_renders,
                crop_extraction,
                ocr,
                settings=config,
                run_id=state.run_id,
            )
            raw_findings = list(review.get("findings", []))
            findings = _findings_for_crop_frames(raw_findings, crop_frames)
            canonical_findings = _canonicalize_review_findings(
                raw_findings,
                crop_frames,
                source_render=render_paths[0],
                full_sheet_render=review_renders[0],
                render_lookup={path.stem: path for path in review_renders},
            )
            atomic_write_json(output_dir / "review_findings.json", canonical_findings)
            state.event(
                "S2",
                "flagged" if findings or review.get("status") == "skipped" else "running",
                f"Codex reported {len(findings)} discrepancy finding(s)",
                substage="S2b",
                details={"finding_count": len(findings), "codex_status": review.get("status")},
            )
        except Exception as exc:
            if config.strict_gate:
                raise
            review = {"status": "failed", "findings": [], "reason": str(exc)}
            canonical_findings = []
            atomic_write_json(output_dir / "review_findings.json", [])
            atomic_write_json(output_dir / "codex_review_status.json", review)
            state.event("S2", "flagged", f"Codex review unavailable: {exc}", substage="S2b")

        amended = extraction
        if findings:
            state.event(
                "S2", "running", "Claude is arbitrating focused discrepancies", substage="S2c"
            )
        try:
            amended, arbitration_log = arbitrate_findings(
                part_dir,
                review_renders,
                extraction,
                findings,
                max_rounds=config.arbitration_max_rounds,
                settings=config,
                run_id=state.run_id,
            )
        except Exception as exc:
            if config.strict_gate:
                raise
            arbitration_log = {
                "status": "failed",
                "rounds": [],
                "residual_findings": [dict(item, resolution="unresolved") for item in findings],
                "error": str(exc),
                "run_id": state.run_id,
                "active_extraction_artifact": active_s1_artifact,
                "amended_extraction_artifact": None,
                "stale_amended_removed": stale_amended_removed,
            }
            atomic_write_json(output_dir / "arbitration_log.json", arbitration_log)
        if stale_amended_removed and not arbitration_log.get("stale_amended_removed"):
            arbitration_log["stale_amended_removed"] = True
            atomic_write_json(output_dir / "arbitration_log.json", arbitration_log)
        amended_path = output_dir / f"{part_id}_extraction_amended.json"
        amended_is_active = (
            amended != extraction
            and amended_path.is_file()
            and arbitration_log.get("active_extraction_artifact") == amended_path.name
        )
        active_extraction_path = amended_path if amended_is_active else active_s1_path
        active_extraction_artifact = (
            active_extraction_path.resolve().relative_to(output_dir.resolve()).as_posix()
        )
        arbitration_log["base_extraction_artifact"] = active_s1_artifact
        arbitration_log["active_extraction_artifact"] = active_extraction_artifact
        residual = _canonicalize_review_findings(
            list(arbitration_log.get("residual_findings", [])),
            crop_frames,
            source_render=render_paths[0],
            full_sheet_render=review_renders[0],
            render_lookup={path.stem: path for path in review_renders},
        )
        arbitration_log["residual_findings"] = residual
        atomic_write_json(output_dir / "arbitration_log.json", arbitration_log)
        if amended_is_active:
            final_extraction_provenance = {
                "artifact": active_extraction_artifact,
                "kind": "amended",
                "source": "arbitration",
                "run_id": state.run_id,
                "base_artifact": active_s1_artifact,
                "base_cache_key": selection.cache_key,
                "input_hash": render_hash,
            }
        else:
            final_extraction_provenance = active_provenance
        state.set_active_extraction(
            active_extraction_path,
            "amended" if amended_is_active else selection.kind,
            final_extraction_provenance,
        )
        source_document["active"] = final_extraction_provenance
        atomic_write_json(source_path, source_document)
        s2_flagged = bool(
            residual or review.get("status") in {"skipped", "failed"} or ocr.get("status") != "pass"
        )
        state.event(
            "S2",
            "flagged" if s2_flagged else "pass",
            f"Review gate complete: {len(findings)} challenged, {len(residual)} unresolved",
            substage="S2c",
            details={
                "finding_count": len(findings),
                "residual_count": len(residual),
                "active_extraction_artifact": active_extraction_artifact,
            },
        )

        # S3: no model calls and no invented numeric values.
        current_stage = "S3"
        state.event("S3", "running", "Resolving extracted candidates deterministically")
        structured_spec = _parse_structured_spec(must_meet_text, options.get("structured_spec"))
        arithmetic = options.get("arithmetic_chains")
        if not isinstance(arithmetic, Mapping):
            arithmetic = {}
        resolved, build_plan, dispositions, resolution_cached = _resolution(
            amended,
            output_dir,
            part_id,
            structured_spec=structured_spec,
            arithmetic_chains=arithmetic,
            residual_findings=residual,
            commit_mode=config.commit_mode,
        )
        cad_context = {
            "run_id": state.run_id,
            "input_hash": render_hash,
            "build_plan_hash": str(
                build_plan.get("deterministic_hash") or content_hash(build_plan)
            ),
            "artifact_epoch_ns": artifact_epoch_ns,
        }
        state.document["cad_provenance_context"] = cad_context
        state._persist()
        critical_flags = list(resolved.get("critical_flags", []))
        state.event(
            "S3",
            "flagged" if critical_flags else "pass",
            f"Build plan committed with {len(build_plan.get('build_order', []))} ordered steps",
            details={"critical_flags": len(critical_flags), "cache": resolution_cached},
        )

        # S4: a failed mechanical macro gate is never represented as a valid
        # macro package, though a non-strict run may still prevalidate geometry.
        current_stage = "S4"
        state.event("S4", "running", "Assembling and mechanically auditing SolidWorks macros")
        macro_result: dict[str, Any]
        try:
            macro_result = generate_macro_package(
                part_dir, build_plan, settings=config, run_id=state.run_id
            )
            macro_flag = macro_result.get("codex_review", {}).get("status") != "pass"
            state.event(
                "S4",
                "flagged" if macro_flag else "pass",
                f"Macro package passed deterministic gates ({macro_result.get('file_count', 0)} modules)",
                details={"archive": macro_result.get("archive")},
            )
        except MacroGenerationError as exc:
            macro_result = {"status": "failed", "error": str(exc)}
            state.event("S4", "failed", f"Macro gates rejected the package: {exc}")
            if config.strict_gate:
                raise

        # S5: the independent CAD model is the prerequisite for any live COM
        # build and the immediate web preview.
        current_stage = "S5"
        state.event("S5", "running", "Building headless CadQuery prevalidation model")
        prevalidation = prevalidate_build(build_plan, output_dir)
        prevalidation_data = prevalidation.as_dict()
        pre_status = str(prevalidation_data.get("status"))
        if prevalidation.can_continue_to_s6 and prevalidation.stl_path is not None:
            if cad_context is None:
                raise PipelineRunError("S5 has no active CAD provenance context")
            bind_prevalidation_artifact_provenance(
                output_dir,
                context=cad_context,
                stl_path=prevalidation.stl_path,
            )
        state.event(
            "S5",
            "failed"
            if not prevalidation.can_continue_to_s6
            else ("flagged" if pre_status == "flagged" else "pass"),
            (
                "Prevalidation STL is watertight"
                if prevalidation.can_continue_to_s6
                else "Prevalidation failed; SolidWorks build is blocked"
            ),
            details={
                "watertight": prevalidation_data.get("watertight"),
                "errors": len(prevalidation_data.get("errors", [])),
                "warnings": len(prevalidation_data.get("warnings", [])),
            },
        )

        # S6: sw_build supports compiled macro projects and explicit manual
        # handoff.  A direct-COM builder, when installed, is preferred.
        current_stage = "S6"
        if not prevalidation.can_continue_to_s6:
            state.event("S6", "skipped", "Blocked because S5 did not pass")
        elif not config.enable_solidworks_build:
            state.event(
                "S6", "skipped", "SolidWorks automation is disabled; macro package is ready"
            )
        else:
            state.event("S6", "running", "Building the final SolidWorks part through COM")
            direct_error: str | None = None
            try:
                from pipeline.sw_direct import run_direct_solidworks_build

                sw_result = run_direct_solidworks_build(build_plan, output_dir, settings=config)
            except (ImportError, AttributeError) as exc:
                direct_error = str(exc)
            except Exception as exc:
                direct_error = str(exc)
                if config.strict_gate:
                    raise
            direct_data = _plain(sw_result) if sw_result is not None else {}
            direct_status = (
                str(direct_data.get("status", "failed"))
                if isinstance(direct_data, Mapping)
                else "failed"
            )
            can_use_macro_fallback = macro_result.get("status") == "pass"
            if sw_result is not None and direct_status == "existing_session_refused":
                sw_result = _manualize_existing_session_refusal(
                    part_id, output_dir, direct_data, macro_result
                )
            elif can_use_macro_fallback and (
                sw_result is None or direct_status in {"failed", "unsupported", "unavailable"}
            ):
                sw_result = run_solidworks_build(
                    build_plan,
                    output_dir / "macros",
                    output_dir,
                    settings=config,
                    prevalidation=prevalidation_data,
                    provenance=cad_context,
                )
            sw_data = (
                _plain(sw_result)
                if sw_result is not None
                else {
                    "status": "failed",
                    "automated": False,
                    "errors": [direct_error or "No safe SolidWorks execution path was available"],
                    "warnings": [],
                    "sldprt_path": None,
                    "stl_path": None,
                }
            )
            sw_status = str(sw_data.get("status", "failed"))
            if sw_status in {"passed", "completed_external"}:
                try:
                    if cad_context is None:
                        raise SolidWorksBuildError("S6 has no active CAD provenance context")
                    bind_cad_artifact_provenance(
                        output_dir,
                        context=cad_context,
                        sldprt_path=str(sw_data.get("sldprt_path") or ""),
                        stl_path=str(sw_data.get("stl_path") or ""),
                        source=(
                            "external_manual"
                            if sw_status == "completed_external"
                            else "direct_com"
                            if direct_status == "passed"
                            else "compiled_macro"
                        ),
                    )
                except (OSError, SolidWorksBuildError) as exc:
                    sw_data = {
                        **dict(sw_data),
                        "status": "failed",
                        "sldprt_path": None,
                        "stl_path": None,
                        "errors": [
                            *[str(item) for item in sw_data.get("errors") or []],
                            f"CAD provenance binding failed: {exc}",
                        ],
                    }
                    sw_status = "failed"
            if (sw_status == "passed" and sw_data.get("automated")) or sw_data.get(
                "direct_status"
            ) == "existing_session_refused":
                _write_direct_s6_compatibility(part_id, output_dir, sw_data)
            if sw_status in {"passed", "completed_external"}:
                stage_status = "pass"
            elif sw_status in {
                "manual_required",
                "disabled",
                "unavailable",
                "existing_session_refused",
            }:
                stage_status = "flagged"
            else:
                stage_status = "failed"
            # Retain the provenance-sanitized mapping for S7 and the final
            # persisted result instead of re-reading the adapter object.
            sw_result = sw_data
            state.event(
                "S6",
                stage_status,
                (
                    "SolidWorks SLDPRT and STL saved"
                    if stage_status == "pass"
                    else "Existing SolidWorks session left untouched; manual macro handoff is ready"
                    if sw_data.get("direct_status") == "existing_session_refused"
                    else f"SolidWorks result: {sw_status}"
                ),
                details={
                    "status": sw_status,
                    "direct_status": sw_data.get("direct_status"),
                    "direct_error": direct_error,
                    "manual_instructions": sw_data.get("manual_instructions"),
                    "macro_archive": sw_data.get("macro_archive"),
                },
            )

        # S7: when S6 is manual/unavailable, verify the independent S5 STL and
        # label it provisional in the result instead of suppressing QA.
        current_stage = "S7"
        state.event("S7", "running", "Measuring STL against every committed expectation")
        sw_data = _plain(sw_result) if sw_result is not None else {}
        sw_stl = (
            current_cad_artifact(output_dir, context=cad_context, kind="stl")
            if cad_context is not None
            else None
        )
        selected_stl = sw_stl if sw_stl is not None else prevalidation.stl_path
        provisional = sw_stl is None
        if selected_stl is not None and Path(selected_stl).is_file():
            verification = verify_model(
                build_plan,
                selected_stl,
                output_dir,
                must_meet_spec=must_meet_text,
            )
            verification_data = verification.as_dict()
            if not provisional and cad_context is not None:
                promotion = mark_cad_artifact_verification(
                    output_dir,
                    context=cad_context,
                    status=str(verification_data.get("status") or "unknown"),
                    verification_report=verification.report_path,
                )
                if promotion is None:
                    verification_data = {
                        **verification_data,
                        "status": "failed",
                        "errors": [
                            *list(verification_data.get("errors") or []),
                            "Verified CAD geometry could not be bound to the active run provenance",
                        ],
                    }
        else:
            verification_data = {
                "status": "unavailable",
                "checks": [],
                "errors": ["No STL was available for S7 verification"],
            }
        review_result = generate_engineering_review(
            part_id,
            output_dir,
            verification=verification_data,
            prevalidation=prevalidation_data,
            review_findings=canonical_findings,
            arbitration_log=arbitration_log,
            dispositions=dispositions,
            sw_build=sw_data,
        )
        verification_status = str(verification_data.get("status"))
        s7_status = "pass" if verification_status == "passed" and not provisional else "flagged"
        if verification_status in {"failed", "unavailable"}:
            s7_status = "failed"
        state.event(
            "S7",
            s7_status,
            (
                "Final SolidWorks STL verified"
                if s7_status == "pass"
                else "Engineering review written with open items"
            ),
            details={
                "verification_status": verification_status,
                "provisional_prevalidation_stl": provisional,
                "engineering_status": review_result.status,
            },
        )

        usage = summarize_usage(output_dir / "usage_log.txt", run_id=state.run_id)
        usage_history = summarize_usage(output_dir / "usage_log.txt")
        stage_values = [item["status"] for item in state.document["stages"].values()]
        overall = (
            "FAILED"
            if "failed" in stage_values
            else (
                "READY_WITH_OPEN_ITEMS"
                if "flagged" in stage_values or "skipped" in stage_values
                else "READY"
            )
        )
        final_stl = (
            current_cad_artifact(
                output_dir,
                context=cad_context,
                kind="stl",
                require_verified=True,
            )
            if cad_context is not None
            else None
        )
        final_sldprt = (
            current_cad_artifact(output_dir, context=cad_context, kind="sldprt")
            if final_stl is not None and cad_context is not None
            else None
        )
        result = {
            "part_id": part_id,
            "run_id": state.run_id,
            "status": overall,
            "active_extraction_artifact": state.document.get("active_extraction_artifact"),
            "active_extraction": state.document.get("active_extraction"),
            "build_plan": str(output_dir / f"{part_id}_build_plan.json"),
            "prevalidation_stl": str(prevalidation.stl_path) if prevalidation.stl_path else None,
            "sldprt": str(final_sldprt) if final_sldprt else None,
            "stl": str(final_stl) if final_stl else None,
            "cad_provenance": str(output_dir / "cad_artifact_provenance.json")
            if (output_dir / "cad_artifact_provenance.json").is_file()
            else None,
            "engineering_review": str(review_result.engineering_review_path),
            "usage": usage,
            "usage_history": usage_history,
            "stages": state.document["stages"],
        }
        state.finish(overall, result)
        return result
    except Exception as exc:
        message = str(exc) or type(exc).__name__
        if state.document["stages"][current_stage]["status"] != "failed":
            state.event(current_stage, "failed", message)
        state.skip_remaining(current_stage, f"Skipped after {current_stage} failure")
        try:
            _failure_review(
                part_id,
                output_dir,
                message=message,
                stage=current_stage,
                review_findings=canonical_findings,
                arbitration_log=arbitration_log,
            )
        except Exception:
            pass
        state.finish("FAILED", {"error": message, "failed_stage": current_stage})
        if isinstance(exc, PipelineRunError):
            raise
        raise PipelineRunError(f"{current_stage} failed: {message}") from exc


__all__ = ["PipelineRunError", "STAGES", "run_part"]
