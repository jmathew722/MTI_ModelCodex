"""Direct, deterministic SOLIDWORKS COM builder for stage S6.

The macro package remains the auditable source artifact, but a source-only
``.vba`` package cannot be passed to ``ISldWorks.RunMacro2``.  This module is
the unattended Windows path: it consumes the committed :class:`BuildPlan`,
creates the same supported geometry through the SOLIDWORKS 2026 COM API, and
exports both a native part and STL.

COM is deliberately imported only inside :func:`run_direct_solidworks_build`.
The default connection uses ``DispatchEx`` and proves that the returned
SOLIDWORKS process did not pre-exist before treating it as owned.  An attached
session is never modified or shut down.  A caller may inject an application
object for tests or controlled hosting; injected applications are never quit,
although the document created by this function is still closed.

Supported committed geometry is intentionally conservative:

* lower-left-origin rectangular base extrusion;
* plain circular through-all and top-down blind holes;
* through-all or blind rectangular/profile cuts and through-all edge notches;
* straight slots (the 14-argument ``CreateSketchSlot`` API);
* circular, rectangular, or closed-profile bosses on the base top surface.

Counterbores, countersinks, modeled threads, finishing features, patterns as
standalone features, and geometry on non-base faces are rejected explicitly;
they are never silently approximated.
"""

from __future__ import annotations

import csv
import importlib
import json
import math
import os
import platform
import re
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .coordinates import INCH_TO_METERS
from .prevalidate import extract_base_geometry, feature_positions
from .step_policy import is_buildable_step

# SOLIDWORKS enum values used at the late-bound COM boundary.  Keeping the
# values here avoids a runtime dependency on version-specific interop DLLs.
SW_DOC_PART = 1
SW_END_COND_BLIND = 0
SW_END_COND_THROUGH_ALL = 1
SW_START_SKETCH_PLANE = 0
SW_START_OFFSET = 3
SW_SAVE_AS_CURRENT_VERSION = 0
SW_SAVE_AS_OPTIONS_SILENT = 1


class DirectSolidWorksError(RuntimeError):
    """Raised only when ``raise_on_failure=True`` and S6 does not pass."""


@dataclass(frozen=True, slots=True)
class DirectSolidWorksSettings:
    """Runtime settings that do not weaken ownership or cleanup guarantees."""

    visible: bool = False
    part_template: Path | None = None
    overwrite_outputs: bool = True
    require_all_features: bool = True
    startup_timeout_seconds: float = 30.0

    @classmethod
    def from_any(cls, value: Any = None, **overrides: Any) -> DirectSolidWorksSettings:
        if isinstance(value, cls):
            data = asdict(value)
        elif isinstance(value, Mapping):
            data = {str(key).lower(): item for key, item in value.items()}
        elif value is None:
            data = {}
        else:
            data = {
                field: getattr(value, field)
                for field in cls.__dataclass_fields__
                if hasattr(value, field)
            }
        data.update({key: item for key, item in overrides.items() if item is not None})
        if data.get("part_template"):
            data["part_template"] = Path(data["part_template"]).expanduser().resolve()
        allowed = set(cls.__dataclass_fields__)
        return cls(**{key: item for key, item in data.items() if key in allowed})


@dataclass(frozen=True, slots=True)
class DirectSolidWorksResult:
    status: str
    part_id: str
    automated: bool
    owned_session: bool
    process_id: int | None
    sldprt_path: Path | None
    stl_path: Path | None
    report_path: Path
    feature_results: tuple[dict[str, Any], ...] = ()
    measurements: Mapping[str, Any] | None = None
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def succeeded(self) -> bool:
        return self.status == "passed"

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable stage result."""

        value = asdict(self)
        for key in ("sldprt_path", "stl_path", "report_path"):
            value[key] = str(value[key]) if value[key] is not None else None
        return value


def _plain(value: Any) -> Any:
    if hasattr(value, "model_dump") and callable(value.model_dump):
        value = value.model_dump(mode="json")
    elif hasattr(value, "dict") and callable(value.dict) and not isinstance(value, dict):
        value = value.dict()
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _load_plan(value: Any) -> tuple[Mapping[str, Any], Path | None]:
    if isinstance(value, (str, os.PathLike)):
        path = Path(value).expanduser().resolve()
        try:
            loaded = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DirectSolidWorksError(f"Could not load build plan {path}: {exc}") from exc
        value = _plain(loaded)
        if not isinstance(value, Mapping):
            raise DirectSolidWorksError("Build plan JSON must contain an object")
        return value, path
    value = _plain(value)
    if not isinstance(value, Mapping):
        raise DirectSolidWorksError("Build plan must be a mapping, Pydantic model, or JSON path")
    return value, None


def _safe_id(value: Any, *, fallback: str = "part", limit: int = 80) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or fallback)).strip(" ._-")
    text = re.sub(r"\.{2,}", ".", text)[:limit].rstrip(" .")
    return text if text not in {"", ".", ".."} else fallback


def _part_id(plan: Mapping[str, Any], plan_path: Path | None) -> str:
    for key in ("part_id", "part_name", "name"):
        if plan.get(key):
            return _safe_id(plan[key])
    if plan_path is not None:
        return _safe_id(re.sub(r"_build_plan$", "", plan_path.stem, flags=re.IGNORECASE))
    return "part"


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
        return result if math.isfinite(result) else None
    if isinstance(value, Mapping):
        for key in ("resolved_value", "value", "nominal", "inches", "amount"):
            if key in value:
                result = _number(value[key])
                if result is not None:
                    return result
        return None
    if isinstance(value, str):
        text = value.strip()
        mixed = re.search(r"(-?\d+)\s+(\d+)\s*/\s*(\d+)", text)
        fraction = re.search(r"(?<![\d.])(-?\d+)\s*/\s*(\d+)", text)
        try:
            if mixed:
                whole, numerator, denominator = map(float, mixed.groups())
                sign = -1.0 if whole < 0 else 1.0
                return whole + sign * numerator / denominator
            if fraction:
                numerator, denominator = map(float, fraction.groups())
                return numerator / denominator
            match = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", text)
            return float(match.group(0)) if match else None
        except (ValueError, ZeroDivisionError):
            return None
    return None


def _layers(record: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    result: list[Mapping[str, Any]] = [record]
    for key in ("key_values", "placement", "verification_expectations", "parameters", "geometry"):
        nested = record.get(key)
        if isinstance(nested, Mapping):
            result.append(nested)
    return tuple(result)


def _value(record: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for layer in _layers(record):
        for key in keys:
            if key in layer and layer[key] is not None:
                return layer[key]
        for key in keys:
            leaf = key.rsplit(".", 1)[-1]
            for actual, value in layer.items():
                if str(actual).rsplit(".", 1)[-1] == leaf and value is not None:
                    return value
    return default


def _num(record: Mapping[str, Any], *keys: str, default: float | None = None) -> float | None:
    result = _number(_value(record, *keys))
    return default if result is None else result


def _exact_value(record: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    """Read only explicitly named fields, without dotted-leaf fallback."""

    for layer in _layers(record):
        for key in keys:
            if key in layer and layer[key] is not None:
                return layer[key]
    return default


def _boss_extrusion_height(record: Mapping[str, Any]) -> float | None:
    """Return an explicit Z height, never the rectangular footprint height."""

    return _number(
        _exact_value(
            record,
            "boss.height",
            "boss_height",
            "extrusion_height",
            "size.depth",
        )
    )


def _require_straight_slot(record: Mapping[str, Any]) -> None:
    raw = _value(record, "slot.slot_type", "slot_type", default="straight")
    if str(raw).strip().casefold() != "straight":
        raise DirectSolidWorksError(
            f"slot type {raw!r} is unsupported; direct S6 supports only straight slots"
        )


def _truth(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "1", "through", "thru", "through_all", "thru_all"}:
            return True
        if normalized in {"false", "no", "0", "blind"}:
            return False
    return default


def _steps(plan: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    for key in ("build_order", "steps", "build_steps", "operations", "features"):
        candidate = plan.get(key)
        if isinstance(candidate, Sequence) and not isinstance(candidate, (str, bytes)):
            return [item for item in candidate if isinstance(item, Mapping)]
    return []


def _feature_kind(step: Mapping[str, Any]) -> str:
    feature_type = str(step.get("feature_type") or step.get("type") or "").lower()
    operation = str(step.get("operation") or "").lower()
    if feature_type in {"reference_geometry", "datum", "non_geometric", "unknown"}:
        return "record"
    if feature_type in {"base_profile", "base"} or "base" in operation:
        return "base"
    if feature_type in {"hole", "thread"} or "hole" in operation:
        return "hole"
    if feature_type == "slot" or "slot" in operation:
        return "slot"
    if feature_type == "notch" or "notch" in operation:
        return "notch"
    if feature_type == "boss" or "boss" in operation:
        return "boss"
    if feature_type == "cut" or "cut" in operation:
        return "cut"
    return "unsupported"


def _profile_points(step: Mapping[str, Any]) -> tuple[tuple[float, float], ...]:
    raw = _value(step, "profile", "points", "vertices")
    if isinstance(raw, Mapping):
        declared_units = next(
            (
                raw[key]
                for key in ("coordinate_units", "source_units", "units")
                if key in raw and raw[key] is not None
            ),
            None,
        )
        if declared_units is not None and str(declared_units).strip().casefold() not in {
            "in",
            "inch",
            "inches",
            '"',
        }:
            raise DirectSolidWorksError(
                f"profile coordinates declare non-inch units {declared_units!r}, but "
                "Profile2D has no reliable coordinate-units field; refusing to guess a scale"
            )
        raw = raw.get("points") or raw.get("vertices")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    points: list[tuple[float, float]] = []
    for item in raw:
        if isinstance(item, Mapping):
            x, y = _number(item.get("x")), _number(item.get("y"))
        elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)) and len(item) >= 2:
            x, y = _number(item[0]), _number(item[1])
        else:
            continue
        if x is not None and y is not None:
            points.append((x, y))
    if len(points) > 2 and points[0] == points[-1]:
        points.pop()
    return tuple(points) if len(points) >= 3 else ()


def _solidworks_process_ids() -> set[int]:
    """Snapshot SOLIDWORKS PIDs without third-party process dependencies."""

    if platform.system() != "Windows":
        return set()
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe", "/FO", "CSV", "/NH"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DirectSolidWorksError(
            f"Could not establish the pre-existing SOLIDWORKS process set: {exc}"
        ) from exc
    if completed.returncode != 0:
        raise DirectSolidWorksError(
            "Could not establish the pre-existing SOLIDWORKS process set: "
            f"tasklist exited {completed.returncode}"
        )
    result: set[int] = set()
    for row in csv.reader(completed.stdout.splitlines()):
        if len(row) >= 2 and row[0].strip().lower() == "sldworks.exe":
            try:
                result.add(int(row[1].replace(",", "")))
            except ValueError:
                pass
    return result


def _process_id(sw_app: Any) -> int | None:
    try:
        # With a generated makepy wrapper this is exposed as a method; with
        # late-bound CDispatch it is exposed as an integer property.
        accessor = sw_app.GetProcessID
        return int(accessor() if callable(accessor) else accessor)
    except Exception:
        return None


def _wait_until_ready(sw_app: Any, timeout_seconds: float) -> None:
    """Honor the 2026 StartupProcessCompleted guidance for out-of-proc clients."""

    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while time.monotonic() < deadline:
        try:
            if bool(sw_app.StartupProcessCompleted):
                return
        except Exception as exc:
            raise DirectSolidWorksError(
                f"Could not verify that SOLIDWORKS completed startup: {exc}"
            ) from exc
        time.sleep(0.2)
    raise DirectSolidWorksError("SOLIDWORKS did not finish startup before the configured timeout")


def _select_front_plane(model: Any) -> None:
    try:
        model.ClearSelection2(True)
    except Exception:
        pass
    try:
        selected = model.Extension.SelectByID2(
            "Front Plane", "PLANE", 0.0, 0.0, 0.0, False, 0, None, 0
        )
        if bool(selected):
            return
    except Exception:
        pass

    # Locale-independent fallback: the first RefPlane in a new part is the
    # front plane.  Select the feature object directly instead of guessing a
    # translated display name.
    try:
        feature = model.FirstFeature()
        while feature is not None:
            try:
                if str(feature.GetTypeName2()).casefold() == "refplane":
                    if bool(feature.Select2(False, 0)):
                        return
            except Exception:
                pass
            feature = feature.GetNextFeature()
    except Exception:
        pass
    raise DirectSolidWorksError("Could not select the Front Plane in the new part")


def _draw_in_front_sketch(model: Any, drawer: Callable[[Any], None]) -> None:
    _select_front_plane(model)
    sketch = model.SketchManager
    entered = False
    add_to_db_set = False
    display_set = False
    try:
        sketch.InsertSketch(True)
        entered = True
        try:
            sketch.AddToDB = True
            add_to_db_set = True
        except Exception:
            pass
        try:
            sketch.DisplayWhenAdded = False
            display_set = True
        except Exception:
            pass
        drawer(sketch)
    finally:
        if add_to_db_set:
            try:
                sketch.AddToDB = False
            except Exception:
                pass
        if display_set:
            try:
                sketch.DisplayWhenAdded = True
            except Exception:
                pass
        if entered:
            try:
                sketch.InsertSketch(True)
            except Exception:
                pass


def _require_created(value: Any, description: str) -> Any:
    if value is None or value is False:
        raise DirectSolidWorksError(f"SOLIDWORKS did not create {description}")
    if isinstance(value, tuple):
        value = value[0] if value else None
        if value is None or value is False:
            raise DirectSolidWorksError(f"SOLIDWORKS did not create {description}")
    return value


def _draw_lines(sketch: Any, points_in: Sequence[tuple[float, float]]) -> None:
    if len(points_in) < 3:
        raise DirectSolidWorksError("A closed profile needs at least three points")
    for index, (x1, y1) in enumerate(points_in):
        x2, y2 = points_in[(index + 1) % len(points_in)]
        segment = sketch.CreateLine(
            x1 * INCH_TO_METERS,
            y1 * INCH_TO_METERS,
            0.0,
            x2 * INCH_TO_METERS,
            y2 * INCH_TO_METERS,
            0.0,
        )
        _require_created(segment, "profile line")


def _draw_rectangle(sketch: Any, x_min: float, y_min: float, width: float, height: float) -> None:
    if width <= 0 or height <= 0:
        raise DirectSolidWorksError("Rectangle width and height must be positive")
    _draw_lines(
        sketch,
        (
            (x_min, y_min),
            (x_min + width, y_min),
            (x_min + width, y_min + height),
            (x_min, y_min + height),
        ),
    )


def _draw_circle(sketch: Any, x: float, y: float, diameter: float) -> None:
    if diameter <= 0:
        raise DirectSolidWorksError("Circle diameter must be positive")
    segment = sketch.CreateCircleByRadius(
        x * INCH_TO_METERS,
        y * INCH_TO_METERS,
        0.0,
        diameter * 0.5 * INCH_TO_METERS,
    )
    _require_created(segment, "circle")


def _draw_slot(
    sketch: Any,
    x: float,
    y: float,
    length: float,
    width: float,
    angle_degrees: float,
) -> None:
    if length <= 0 or width <= 0 or length < width:
        raise DirectSolidWorksError("Straight slot needs positive length >= width")
    angle = math.radians(angle_degrees)
    dx = 0.5 * length * math.cos(angle)
    dy = 0.5 * length * math.sin(angle)
    # 2026 ISketchManager::CreateSketchSlot has exactly 14 parameters:
    # creation type, length type, width, two axis points, dimension point,
    # arc direction, and AddDimension.  Type 0 is a straight slot and length
    # type 1 represents full slot length.
    segments = sketch.CreateSketchSlot(
        0,
        1,
        width * INCH_TO_METERS,
        (x - dx) * INCH_TO_METERS,
        (y - dy) * INCH_TO_METERS,
        0.0,
        (x + dx) * INCH_TO_METERS,
        (y + dy) * INCH_TO_METERS,
        0.0,
        0.0,
        0.0,
        0.0,
        1,
        False,
    )
    _require_created(segments, "straight slot")


def _extrude_boss(model: Any, depth_in: float) -> Any:
    if depth_in <= 0:
        raise DirectSolidWorksError("Boss extrusion depth must be positive")
    # 2026 IFeatureManager::FeatureExtrusion3: 23 arguments.
    feature = model.FeatureManager.FeatureExtrusion3(
        True,  # Sd: single ended
        False,  # Flip
        False,  # Dir: boss default is along sketch normal (+Z)
        SW_END_COND_BLIND,
        SW_END_COND_BLIND,
        depth_in * INCH_TO_METERS,
        0.0,
        False,
        False,
        False,
        False,
        0.0,
        0.0,
        False,
        False,
        False,
        False,
        True,  # Merge
        True,  # UseFeatScope
        True,  # UseAutoSelect
        SW_START_SKETCH_PLANE,
        0.0,
        False,
    )
    return _require_created(feature, "boss extrusion")


def _cut_feature(
    model: Any,
    *,
    through_all: bool,
    depth_in: float | None,
    start_offset_in: float,
) -> Any:
    if not through_all and (depth_in is None or depth_in <= 0):
        raise DirectSolidWorksError("Blind cut depth must be positive")
    # A cut defaults opposite the sketch normal.  A through cut sketched on
    # the Front Plane is reversed into +Z.  A blind cut starts on a +Z offset
    # plane (normally the base top) and uses the default -Z direction.
    direction_reversed = bool(through_all)
    end_condition = SW_END_COND_THROUGH_ALL if through_all else SW_END_COND_BLIND
    start_condition = SW_START_SKETCH_PLANE if through_all else SW_START_OFFSET
    nominal_depth = 0.01 if through_all else float(depth_in) * INCH_TO_METERS
    feature = model.FeatureManager.FeatureCut4(
        True,  # Sd
        False,  # Flip
        direction_reversed,  # Dir
        end_condition,
        SW_END_COND_BLIND,
        nominal_depth,
        0.0,
        False,
        False,
        False,
        False,
        0.0,
        0.0,
        False,
        False,
        False,
        False,
        False,  # NormalCut
        True,  # UseFeatScope
        True,  # UseAutoSelect
        True,  # AssemblyFeatureScope
        True,  # AutoSelectComponents
        False,  # PropagateFeatureToParts
        start_condition,
        0.0 if through_all else start_offset_in * INCH_TO_METERS,
        False,  # FlipStartOffset
        False,  # OptimizeGeometry
    )
    return _require_created(feature, "cut extrusion")


def _set_feature_name(feature: Any, desired: str) -> str:
    name = _safe_id(desired, fallback="D2P_FEATURE", limit=60)
    try:
        feature.Name = name
        actual = str(feature.Name)
        return actual or name
    except Exception as exc:
        raise DirectSolidWorksError(
            f"Could not deterministically name feature {name!r}: {exc}"
        ) from exc


def _position(step: Mapping[str, Any]) -> tuple[float, float]:
    positions = feature_positions(step)
    if not positions:
        center = _value(step, "center")
        if isinstance(center, Mapping):
            x, y = _number(center.get("x")), _number(center.get("y"))
            if x is not None and y is not None:
                return x, y
        raise DirectSolidWorksError("Feature has no resolved X/Y placement")
    return float(positions[0][0]), float(positions[0][1])


def _through_and_depth(
    step: Mapping[str, Any],
    *,
    default_through: bool,
) -> tuple[bool, float | None]:
    end_condition = str(_value(step, "end_condition", default="")).strip().lower()
    depth = _num(step, "hole.depth", "slot.depth", "cut.depth", "size.depth", "depth")
    if end_condition in {"thru_all", "through_all", "through", "thru", "up_to_next"}:
        return True, depth
    if end_condition == "blind":
        return False, depth
    explicit = _value(step, "through", "thru", "is_through")
    if explicit is not None:
        return _truth(explicit), depth
    if depth is not None:
        return False, depth
    return default_through, None


def _rectangle(step: Mapping[str, Any]) -> tuple[float, float, float, float]:
    x_min = _num(step, "x_min")
    y_min = _num(step, "y_min")
    x_max = _num(step, "x_max")
    y_max = _num(step, "y_max")
    if None not in (x_min, y_min, x_max, y_max):
        width, height = float(x_max) - float(x_min), float(y_max) - float(y_min)
        if width <= 0 or height <= 0:
            raise DirectSolidWorksError("Cut/notch bounds must have positive area")
        return float(x_min), float(y_min), width, height

    width = _num(step, "notch.span", "cut.width", "size.width", "width", "length")
    height = _num(step, "notch.depth", "cut.height", "size.height", "height")
    if width is None or height is None or width <= 0 or height <= 0:
        raise DirectSolidWorksError("Rectangular feature lacks positive width and height")
    x, y = _position(step)
    reference = str(_value(step, "reference", "anchor", "position_basis", default="center")).lower()
    if reference in {"lower_left", "lower-left", "bottom_left", "origin", "corner"}:
        return x, y, width, height
    return x - width / 2.0, y - height / 2.0, width, height


def _is_excluded(step: Mapping[str, Any]) -> bool:
    return not is_buildable_step(step)


def _create_document(sw_app: Any, settings: DirectSolidWorksSettings) -> Any:
    template = str(settings.part_template) if settings.part_template else ""
    if not template:
        try:
            template = str(sw_app.GetDocumentTemplate(SW_DOC_PART, "", 0, 0.0, 0.0) or "")
        except Exception:
            template = ""
    if template:
        model = sw_app.NewDocument(template, 0, 0.0, 0.0)
    else:
        # NewPart uses the user's configured default part template and is the
        # safest fallback when GetDocumentTemplate returns an empty string.
        model = sw_app.NewPart()
    model = _require_created(model, "new part document")
    try:
        accessor = model.GetType
        value = accessor() if callable(accessor) else accessor
        if isinstance(value, tuple):
            value = value[0] if value else None
        document_type = int(value)
    except Exception as exc:
        raise DirectSolidWorksError(f"Could not verify the new document type: {exc}") from exc
    if document_type != SW_DOC_PART:
        raise DirectSolidWorksError(
            f"SOLIDWORKS created document type {document_type}; a part document was required"
        )
    return model


def _save_as(model: Any, path: Path) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = model.SaveAs3(str(path), SW_SAVE_AS_CURRENT_VERSION, SW_SAVE_AS_OPTIONS_SILENT)
        if bool(result) and path.is_file() and path.stat().st_size > 0:
            return True
    except Exception:
        pass
    try:
        result = model.Extension.SaveAs(
            str(path),
            SW_SAVE_AS_CURRENT_VERSION,
            SW_SAVE_AS_OPTIONS_SILENT,
            None,
            0,
            0,
        )
        success = bool(result[0] if isinstance(result, tuple) else result)
        return success and path.is_file() and path.stat().st_size > 0
    except Exception:
        return path.is_file() and path.stat().st_size > 0


def _measurements(model: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"units": "meters"}
    try:
        bounds = list(model.GetPartBox(True))
        if len(bounds) >= 6:
            result["bounding_box"] = {
                "min": [float(item) for item in bounds[:3]],
                "max": [float(item) for item in bounds[3:6]],
                "size": [float(bounds[index + 3] - bounds[index]) for index in range(3)],
            }
    except Exception as exc:
        result["bounding_box_error"] = str(exc)
    try:
        bodies = model.GetBodies2(0, True)
        result["solid_body_count"] = len(bodies) if bodies is not None else 0
    except Exception as exc:
        result["solid_body_count_error"] = str(exc)
    return result


def _document_title(model: Any) -> str | None:
    try:
        return str(model.GetTitle())
    except Exception:
        return None


def _document_count(sw_app: Any) -> int:
    try:
        accessor = sw_app.GetDocumentCount
        value = accessor() if callable(accessor) else accessor
        if isinstance(value, tuple):
            value = value[0] if value else None
        count = int(value)
    except Exception as exc:
        raise DirectSolidWorksError(f"Could not inspect open SOLIDWORKS documents: {exc}") from exc
    if count < 0:
        raise DirectSolidWorksError("SOLIDWORKS returned a negative open-document count")
    return count


def _require_same_document(sw_app: Any, expected: Any, actual: Any, *, context: str) -> None:
    try:
        equality = int(sw_app.IsSame(expected, actual))
    except Exception as exc:
        raise DirectSolidWorksError(f"Could not verify {context}: {exc}") from exc
    if equality != 1:
        raise DirectSolidWorksError(
            f"SOLIDWORKS could not prove {context} (swObjectEquality={equality})"
        )


def _write_report(result: DirectSolidWorksResult) -> None:
    _atomic_json(result.report_path, {"stage": "S6-direct", **result.as_dict()})


def run_direct_solidworks_build(
    build_plan: Any,
    output_dir: str | os.PathLike[str] | None = None,
    *,
    settings: DirectSolidWorksSettings | Mapping[str, Any] | Any = None,
    platform_name: str | None = None,
    sw_app: Any = None,
    com_factory: Callable[[str], Any] | None = None,
    pythoncom_module: Any = None,
    process_snapshot: Callable[[], set[int]] | None = None,
    raise_on_failure: bool = False,
) -> DirectSolidWorksResult:
    """Build a supported committed plan through a private SOLIDWORKS session.

    ``sw_app`` is an explicitly injected, non-owned application.  With no
    injected app, the builder starts via ``DispatchEx`` and compares
    ``ISldWorks.GetProcessID`` with a pre-call process snapshot.  If COM returns
    a pre-existing session, the function refuses to create a document.
    """

    plan, plan_path = _load_plan(build_plan)
    part_id = _part_id(plan, plan_path)
    if output_dir is None:
        if plan_path is None:
            raise DirectSolidWorksError("output_dir is required when build_plan is not a file path")
        output = plan_path.parent
    else:
        output = Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    report_path = output / f"{part_id}_solidworks_direct.json"
    part_path = output / f"{part_id}.SLDPRT"
    stl_path = output / f"{part_id}.STL"
    config = DirectSolidWorksSettings.from_any(settings)

    def finish(
        status: str,
        *,
        automated: bool = False,
        owned: bool = False,
        process_id: int | None = None,
        features: Sequence[Mapping[str, Any]] = (),
        measurements: Mapping[str, Any] | None = None,
        errors: Sequence[str] = (),
        warnings: Sequence[str] = (),
        part: Path | None = None,
        stl: Path | None = None,
    ) -> DirectSolidWorksResult:
        result = DirectSolidWorksResult(
            status=status,
            part_id=part_id,
            automated=automated,
            owned_session=owned,
            process_id=process_id,
            sldprt_path=part,
            stl_path=stl,
            report_path=report_path,
            feature_results=tuple(dict(item) for item in features),
            measurements=measurements,
            errors=tuple(str(item) for item in errors),
            warnings=tuple(str(item) for item in warnings),
        )
        _write_report(result)
        if raise_on_failure and status != "passed":
            detail = "; ".join(result.errors or result.warnings) or status
            raise DirectSolidWorksError(detail)
        return result

    current_platform = platform_name or platform.system()
    if current_platform != "Windows":
        return finish(
            "unavailable",
            warnings=(
                f"Direct SOLIDWORKS COM is Windows-only; current platform is {current_platform}.",
            ),
        )

    if not config.overwrite_outputs and (part_path.exists() or stl_path.exists()):
        return finish(
            "blocked_existing_outputs",
            errors=("Output exists and overwrite_outputs is disabled.",),
        )

    try:
        base = extract_base_geometry(plan)
    except Exception as exc:
        return finish("failed", errors=(f"Invalid base envelope: {exc}",))

    snapshot = process_snapshot or _solidworks_process_ids
    try:
        before_pids = snapshot() if sw_app is None else set()
    except Exception as exc:
        return finish(
            "failed",
            errors=(
                "Direct COM startup was refused because session ownership could not be checked: "
                f"{exc}",
            ),
        )
    app = sw_app
    owns_app = False
    initialized_com = False
    process_id: int | None = None
    model = None
    model_title: str | None = None
    features: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    automated = False
    command_flag_set = False

    try:
        if app is None:
            if com_factory is None:
                pythoncom = pythoncom_module
                if pythoncom is None:
                    pythoncom = importlib.import_module("pythoncom")
                pythoncom.CoInitialize()
                initialized_com = True
                win32_client = importlib.import_module("win32com.client")
                com_factory = win32_client.DispatchEx
            app = com_factory("SldWorks.Application")
            process_id = _process_id(app)
            # The process set was captured successfully before COM activation.
            # A reported PID absent from that complete snapshot is therefore a
            # session created for this call and safe to close.
            owns_app = process_id is not None and process_id not in before_pids
            if not owns_app:
                warnings.append(
                    "COM returned a pre-existing or ownership-ambiguous SOLIDWORKS session; "
                    "the direct builder refused to modify it."
                )
                return finish(
                    "existing_session_refused",
                    process_id=process_id,
                    warnings=warnings,
                )
        else:
            process_id = _process_id(app)

        _wait_until_ready(app, config.startup_timeout_seconds)
        if owns_app:
            existing_count = _document_count(app)
            if existing_count:
                warnings.append(
                    "The newly started SOLIDWORKS process already contains "
                    f"{existing_count} document(s); direct execution was refused before mutation."
                )
                return finish(
                    "existing_session_refused",
                    process_id=process_id,
                    owned=owns_app,
                    warnings=warnings,
                )
        try:
            app.Visible = bool(config.visible)
        except Exception:
            pass
        try:
            app.UserControl = False
        except Exception:
            pass
        try:
            app.CommandInProgress = True
            command_flag_set = True
        except Exception:
            pass

        model = _create_document(app, config)
        model_title = _document_title(model)
        active_model = getattr(app, "ActiveDoc", None)
        if active_model is None:
            raise DirectSolidWorksError("The new SOLIDWORKS part document is not active")
        _require_same_document(
            app,
            model,
            active_model,
            context="that the created part is the active direct-build target",
        )
        automated = True

        # The base always uses the canonical lower-left origin and +Z
        # thickness.  Use the committed closed profile when one exists;
        # otherwise the resolved envelope is the exact rectangular profile.
        if base.profile:
            _draw_in_front_sketch(
                model,
                lambda sketch, points=base.profile: _draw_lines(sketch, points),
            )
        else:
            _draw_in_front_sketch(
                model,
                lambda sketch: _draw_rectangle(sketch, 0.0, 0.0, base.width, base.height),
            )
        base_feature = _extrude_boss(model, base.thickness)
        base_steps = [step for step in _steps(plan) if _feature_kind(step) == "base"]
        base_fid = str(base_steps[0].get("feature_id") or "BASE") if base_steps else "BASE"
        base_name = _set_feature_name(base_feature, base_fid)
        features.append(
            {
                "feature_id": base_fid,
                "solidworks_feature_name": base_name,
                "operation": "base_rectangle",
                "status": "PASS",
            }
        )

        for index, step in enumerate(_steps(plan), start=1):
            kind = _feature_kind(step)
            fid = str(step.get("feature_id") or step.get("id") or f"feature_{index:03d}")
            if kind == "base":
                continue
            if _is_excluded(step):
                features.append(
                    {
                        "feature_id": fid,
                        "operation": kind,
                        "status": "SKIPPED",
                        "message": "build plan disposition excludes automatic geometry",
                    }
                )
                continue
            if kind == "record":
                features.append(
                    {
                        "feature_id": fid,
                        "operation": kind,
                        "status": "RECORDED",
                        "message": "non-geometric/reference step needs no feature body operation",
                    }
                )
                continue
            if kind == "unsupported":
                message = f"{fid}: unsupported committed feature type/operation"
                (errors if config.require_all_features else warnings).append(message)
                features.append(
                    {"feature_id": fid, "operation": kind, "status": "FAIL", "message": message}
                )
                continue

            try:
                if kind == "hole":
                    operation = str(step.get("operation") or "").lower()
                    if any(
                        token in operation
                        for token in ("counterbore", "countersink", "tapped", "spotface")
                    ):
                        raise DirectSolidWorksError(
                            "Only plain circular holes are supported by the direct builder"
                        )
                    diameter = _num(step, "hole.diameter", "size.diameter", "diameter")
                    if diameter is None or diameter <= 0:
                        raise DirectSolidWorksError("Plain hole has no positive resolved diameter")
                    positions = feature_positions(step)
                    if not positions:
                        raise DirectSolidWorksError("Plain hole has no resolved center")
                    through, depth = _through_and_depth(step, default_through=False)
                    if not through and depth is None:
                        raise DirectSolidWorksError(
                            "Hole end condition is unresolved (neither through-all nor positive blind depth)"
                        )
                    top_z = _num(
                        step, "surface_z", "top_z", "placement.z", "z", default=base.thickness
                    )
                    for position_index, (x, y) in enumerate(positions, start=1):
                        _draw_in_front_sketch(
                            model,
                            lambda sketch, px=float(x), py=float(y), hole_diameter=diameter: (
                                _draw_circle(sketch, px, py, hole_diameter)
                            ),
                        )
                        feature = _cut_feature(
                            model,
                            through_all=through,
                            depth_in=depth,
                            start_offset_in=float(top_z or base.thickness),
                        )
                        instance_id = (
                            fid if len(positions) == 1 else f"{fid}__p{position_index:02d}"
                        )
                        name = _set_feature_name(feature, instance_id)
                        features.append(
                            {
                                "feature_id": fid,
                                "instance": position_index,
                                "solidworks_feature_name": name,
                                "operation": "hole_through" if through else "hole_blind",
                                "status": "PASS",
                            }
                        )
                elif kind in {"cut", "notch"}:
                    profile = _profile_points(step)
                    if profile:
                        _draw_in_front_sketch(
                            model,
                            lambda sketch, points=profile: _draw_lines(sketch, points),
                        )
                    else:
                        x_min, y_min, width, height = _rectangle(step)
                        _draw_in_front_sketch(
                            model,
                            lambda sketch, left=x_min, bottom=y_min, rect_width=width, rect_height=height: (
                                _draw_rectangle(sketch, left, bottom, rect_width, rect_height)
                            ),
                        )
                    if kind == "notch":
                        # ``notch.depth`` is the already-resolved XY edge
                        # penetration.  A notch is always a through-all cut.
                        through, depth = True, None
                    else:
                        through, depth = _through_and_depth(step, default_through=False)
                    if not through and depth is None:
                        raise DirectSolidWorksError(
                            "Cut end condition is unresolved (neither through-all nor positive blind depth)"
                        )
                    top_z = _num(
                        step, "surface_z", "top_z", "placement.z", "z", default=base.thickness
                    )
                    feature = _cut_feature(
                        model,
                        through_all=through,
                        depth_in=depth,
                        start_offset_in=float(top_z or base.thickness),
                    )
                    name = _set_feature_name(feature, fid)
                    features.append(
                        {
                            "feature_id": fid,
                            "solidworks_feature_name": name,
                            "operation": "notch" if kind == "notch" else "profile_cut",
                            "status": "PASS",
                        }
                    )
                elif kind == "slot":
                    _require_straight_slot(step)
                    x, y = _position(step)
                    length = _num(step, "slot.length", "size.length", "length")
                    width = _num(step, "slot.width", "size.width", "width", "diameter")
                    angle = _num(step, "slot.angle", "size.angle", "angle", default=0.0) or 0.0
                    if length is None or width is None:
                        raise DirectSolidWorksError("Slot lacks resolved length or width")
                    _draw_in_front_sketch(
                        model,
                        lambda sketch, cx=x, cy=y, slot_length=length, slot_width=width, slot_angle=angle: (
                            _draw_slot(sketch, cx, cy, slot_length, slot_width, slot_angle)
                        ),
                    )
                    through, depth = _through_and_depth(step, default_through=False)
                    if not through and depth is None:
                        raise DirectSolidWorksError(
                            "Slot end condition is unresolved (neither through-all nor positive blind depth)"
                        )
                    top_z = _num(
                        step, "surface_z", "top_z", "placement.z", "z", default=base.thickness
                    )
                    feature = _cut_feature(
                        model,
                        through_all=through,
                        depth_in=depth,
                        start_offset_in=float(top_z or base.thickness),
                    )
                    name = _set_feature_name(feature, fid)
                    features.append(
                        {
                            "feature_id": fid,
                            "solidworks_feature_name": name,
                            "operation": "slot_cut",
                            "status": "PASS",
                        }
                    )
                elif kind == "boss":
                    height = _boss_extrusion_height(step)
                    if height is None or height <= 0:
                        raise DirectSolidWorksError(
                            "Boss has no positive explicit Z height (size.depth or boss.height)"
                        )
                    surface_z = _num(
                        step, "surface_z", "base_z", "placement.z", "z", default=base.thickness
                    )
                    if not math.isclose(
                        float(surface_z or base.thickness), base.thickness, abs_tol=1e-9
                    ):
                        raise DirectSolidWorksError(
                            "Bosses are supported only on the base top surface"
                        )
                    profile = _profile_points(step)
                    diameter = _num(step, "boss.diameter", "size.diameter", "diameter")
                    if profile:
                        _draw_in_front_sketch(
                            model,
                            lambda sketch, points=profile: _draw_lines(sketch, points),
                        )
                    elif diameter is not None and diameter > 0:
                        x, y = _position(step)
                        _draw_in_front_sketch(
                            model,
                            lambda sketch, cx=x, cy=y, boss_diameter=diameter: _draw_circle(
                                sketch, cx, cy, boss_diameter
                            ),
                        )
                    else:
                        x_min, y_min, width, rectangle_height = _rectangle(step)
                        _draw_in_front_sketch(
                            model,
                            lambda sketch, left=x_min, bottom=y_min, rect_width=width, rect_height=rectangle_height: (
                                _draw_rectangle(sketch, left, bottom, rect_width, rect_height)
                            ),
                        )
                    # Because the sketch is on z=0, the deterministic boss
                    # depth includes the already resolved base thickness.  No
                    # new dimension is invented and the visible boss height is
                    # exactly ``height`` above the base.
                    feature = _extrude_boss(model, base.thickness + height)
                    name = _set_feature_name(feature, fid)
                    features.append(
                        {
                            "feature_id": fid,
                            "solidworks_feature_name": name,
                            "operation": "boss",
                            "status": "PASS",
                        }
                    )
            except Exception as exc:
                message = f"{fid}: {type(exc).__name__}: {exc}"
                errors.append(message)
                features.append(
                    {"feature_id": fid, "operation": kind, "status": "FAIL", "message": str(exc)}
                )

        if errors:
            # Do not bless or export a known-incomplete native model.  The
            # partial document is still closed in the finally block.
            return finish(
                "failed",
                automated=automated,
                owned=owns_app,
                process_id=process_id,
                features=features,
                errors=errors,
                warnings=warnings,
            )

        active_model = getattr(app, "ActiveDoc", None)
        if active_model is None:
            raise DirectSolidWorksError("SOLIDWORKS has no active part after feature creation")
        _require_same_document(
            app,
            model,
            active_model,
            context="that the direct build left the created part active",
        )
        try:
            rebuild_result = model.EditRebuild3()
            if isinstance(rebuild_result, tuple):
                rebuild_result = rebuild_result[0] if rebuild_result else False
            if not bool(rebuild_result):
                errors.append("SOLIDWORKS reported rebuild errors after feature creation")
        except Exception as exc:
            errors.append(f"Could not confirm a clean SOLIDWORKS rebuild: {exc}")
        measurements = _measurements(model)
        if measurements.get("solid_body_count") not in (None, 1):
            errors.append(
                f"Expected one solid body; SOLIDWORKS reported {measurements['solid_body_count']}"
            )
        if errors:
            return finish(
                "failed",
                automated=automated,
                owned=owns_app,
                process_id=process_id,
                features=features,
                measurements=measurements,
                errors=errors,
                warnings=warnings,
            )

        if not _save_as(model, part_path):
            errors.append(f"SOLIDWORKS did not save {part_path.name}")
        if not errors and not _save_as(model, stl_path):
            errors.append(f"SOLIDWORKS did not export {stl_path.name}")
        if errors:
            return finish(
                "failed",
                automated=automated,
                owned=owns_app,
                process_id=process_id,
                features=features,
                measurements=measurements,
                errors=errors,
                warnings=warnings,
                part=part_path if part_path.is_file() else None,
                stl=stl_path if stl_path.is_file() else None,
            )
        return finish(
            "passed",
            automated=True,
            owned=owns_app,
            process_id=process_id,
            features=features,
            measurements=measurements,
            warnings=warnings,
            part=part_path,
            stl=stl_path,
        )
    except (ImportError, ModuleNotFoundError) as exc:
        return finish(
            "unavailable",
            owned=owns_app,
            process_id=process_id,
            errors=(f"pywin32 is unavailable: {exc}",),
        )
    except Exception as exc:
        return finish(
            "failed",
            automated=automated,
            owned=owns_app,
            process_id=process_id,
            features=features,
            errors=(*errors, f"{type(exc).__name__}: {exc}"),
            warnings=warnings,
        )
    finally:
        if command_flag_set and app is not None:
            try:
                app.CommandInProgress = False
            except Exception:
                pass
        if model is not None and app is not None:
            try:
                title = model_title or _document_title(model)
                if title:
                    app.CloseDoc(title)
            except Exception:
                pass
        # Never let ExitApp close an auto-recovered or add-in-created document.
        # Injected and attached apps are never shut down.
        if owns_app and app is not None:
            try:
                if _document_count(app) == 0:
                    app.ExitApp()
            except Exception:
                pass
        model = None
        app = None
        if initialized_com:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


# Compact aliases for callers that use the stage name rather than the module.
build_direct = run_direct_solidworks_build
run_direct_build = run_direct_solidworks_build


__all__ = [
    "DirectSolidWorksError",
    "DirectSolidWorksResult",
    "DirectSolidWorksSettings",
    "build_direct",
    "run_direct_build",
    "run_direct_solidworks_build",
]
