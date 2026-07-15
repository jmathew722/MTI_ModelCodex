"""Headless CadQuery reconstruction of the deterministic build plan (stage S5).

CadQuery is optional at installation time and imported only when this stage is
run.  When unavailable, a structured report is still written and the caller is
told explicitly that S6 must not auto-start.
"""

from __future__ import annotations

import importlib
import json
import math
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .step_policy import is_buildable_step, step_exclusion_reason


class PrevalidationError(RuntimeError):
    """Raised only for an unusable build plan or explicitly requested strict mode."""


@dataclass(frozen=True, slots=True)
class BaseGeometry:
    width: float
    height: float
    thickness: float
    profile: tuple[tuple[float, float], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PrevalidationResult:
    status: str
    can_continue_to_s6: bool
    stl_path: Path | None
    report_path: Path
    watertight: bool | None
    volume: float | None
    solid_count: int | None
    expected_hole_count: int
    built_hole_count: int
    built_feature_count: int
    skipped_feature_count: int
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["stl_path"] = str(self.stl_path) if self.stl_path else None
        result["report_path"] = str(self.report_path)
        return result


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


def _load_jsonish(value: Any) -> tuple[Any, Path | None]:
    if isinstance(value, (str, os.PathLike)):
        path = Path(value).expanduser().resolve()
        try:
            with path.open("r", encoding="utf-8-sig") as stream:
                return _plain(json.load(stream)), path
        except (OSError, json.JSONDecodeError) as exc:
            raise PrevalidationError(f"Could not load build plan {path}: {exc}") from exc
    return _plain(value), None


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _number(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else default
    if isinstance(value, Mapping):
        for key in (
            "resolved_value",
            "value",
            "nominal",
            "inches",
            "amount",
            "diameter",
            "radius",
        ):
            if key in value:
                result = _number(value[key], None)
                if result is not None:
                    return result
        return default
    if isinstance(value, str):
        text = value.strip()
        fraction = re.search(r"(?<![\d.])(-?\d+)\s*/\s*(\d+)", text)
        mixed = re.search(r"(-?\d+)\s+(\d+)\s*/\s*(\d+)", text)
        try:
            if mixed:
                whole, numerator, denominator = map(float, mixed.groups())
                sign = -1.0 if whole < 0 else 1.0
                return whole + sign * numerator / denominator
            if fraction:
                numerator, denominator = map(float, fraction.groups())
                return numerator / denominator
            match = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", text)
            if match:
                return float(match.group(0))
        except (ValueError, ZeroDivisionError):
            pass
    return default


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {
            "true",
            "yes",
            "y",
            "1",
            "through",
            "thru",
            "thru_all",
            "through_all",
            "all",
            "up_to_next",
        }:
            return True
        if normalized in {"false", "no", "n", "0", "blind"}:
            return False
    return default


def _layers(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Return nested geometry/parameter records in precedence order."""

    result: list[Mapping[str, Any]] = [record]
    for key in (
        "key_values",
        "parameters",
        "geometry",
        "dimensions",
        "feature",
        "resolved",
        "payload",
        "placement",
        "verification_expectations",
    ):
        nested = record.get(key)
        if isinstance(nested, Mapping):
            result.append(nested)
    return result


def _value(record: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for layer in _layers(record):
        for key in keys:
            if key in layer and layer[key] is not None:
                return layer[key]
        # BuildStep.key_values intentionally uses auditable dotted paths such as
        # ``hole.diameter`` and ``slot.length``.  Match a requested leaf only
        # after exact keys have had priority.
        for key in keys:
            if "." in key:
                continue
            for actual, value in layer.items():
                if str(actual).rsplit(".", 1)[-1] == key and value is not None:
                    return value
    return default


def _num(record: Mapping[str, Any], *keys: str, default: float | None = None) -> float | None:
    return _number(_value(record, *keys), default)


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


def _is_slot(record: Mapping[str, Any]) -> bool:
    feature_type = str(record.get("feature_type") or record.get("type") or "").strip().lower()
    operation = str(record.get("operation") or "").strip().lower()
    return feature_type == "slot" or "slot" in operation


def _is_notch(record: Mapping[str, Any]) -> bool:
    feature_type = str(record.get("feature_type") or record.get("type") or "").strip().lower()
    operation = str(record.get("operation") or "").strip().lower()
    return feature_type == "notch" or "notch" in operation


def _require_straight_slot(record: Mapping[str, Any]) -> None:
    raw = _value(record, "slot.slot_type", "slot_type", default="straight")
    slot_type = str(raw).strip().casefold()
    if slot_type != "straight":
        raise PrevalidationError(
            f"slot type {raw!r} is unsupported; S5 supports only straight slots"
        )


def _feature_id(record: Mapping[str, Any], index: int) -> str:
    return str(_value(record, "feature_id", "id", "fid", "name", default=f"feature_{index:03d}"))


def _steps(plan: Any) -> list[Mapping[str, Any]]:
    if isinstance(plan, list):
        return [item for item in plan if isinstance(item, Mapping)]
    if not isinstance(plan, Mapping):
        return []
    raw: Any = None
    for key in ("steps", "build_steps", "build_order", "operations", "features"):
        candidate = plan.get(key)
        if isinstance(candidate, (list, tuple)):
            raw = candidate
            break
    if raw is None:
        return []
    feature_lookup: dict[str, Mapping[str, Any]] = {}
    features = plan.get("features")
    if isinstance(features, Mapping):
        feature_lookup = {
            str(key): value for key, value in features.items() if isinstance(value, Mapping)
        }
    elif isinstance(features, list):
        for index, feature in enumerate(features):
            if isinstance(feature, Mapping):
                feature_lookup[_feature_id(feature, index)] = feature
    result: list[Mapping[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            result.append(item)
        elif str(item) in feature_lookup:
            result.append(feature_lookup[str(item)])
    return result


def _operation(record: Mapping[str, Any]) -> str:
    labels = " ".join(
        str(_value(record, key, default=""))
        for key in ("operation", "feature_type", "type", "kind", "stage", "name")
    ).lower()
    if any(token in labels for token in ("base solid", "base_profile", "base profile", "stock")):
        return "base"
    if any(
        token in labels
        for token in ("hole", "drill", "counterbore", "countersink", "cbore", "csk", "tap")
    ):
        return "hole"
    if any(
        token in labels
        for token in ("boss", "protrusion", "additive", "pad", "extrude_add", "extrude add")
    ):
        return "boss"
    if any(token in labels for token in ("cut", "notch", "slot", "pocket", "remove")):
        return "cut"
    if labels.strip() in {"base", "plate"}:
        return "base"
    return "unsupported"


def _unsupported_is_required_geometry(record: Mapping[str, Any]) -> bool:
    disposition = str(_value(record, "disposition", default="")).upper()
    if disposition in {"EXCLUDED_INCOMPLETE", "PHANTOM_RECLASSIFIED"}:
        return False
    feature_type = str(_value(record, "feature_type", "type", default="")).lower()
    return feature_type not in {
        "",
        "reference_geometry",
        "datum",
        "non_geometric",
        "unknown",
    }


def _profile_points(value: Any) -> tuple[tuple[float, float], ...]:
    if isinstance(value, Mapping):
        declared_units = next(
            (
                value[key]
                for key in ("coordinate_units", "source_units", "units")
                if key in value and value[key] is not None
            ),
            None,
        )
        if declared_units is not None and str(declared_units).strip().casefold() not in {
            "in",
            "inch",
            "inches",
            '"',
        }:
            raise PrevalidationError(
                f"profile coordinates declare non-inch units {declared_units!r}, but "
                "Profile2D has no reliable coordinate-units field; refusing to guess a scale"
            )
        value = value.get("points") or value.get("vertices")
    if not isinstance(value, (list, tuple)):
        return ()
    result: list[tuple[float, float]] = []
    for item in value:
        if isinstance(item, Mapping):
            x, y = _number(item.get("x")), _number(item.get("y"))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            x, y = _number(item[0]), _number(item[1])
        else:
            continue
        if x is not None and y is not None:
            result.append((x, y))
    if len(result) >= 2 and result[0] == result[-1]:
        result.pop()
    return tuple(result) if len(result) >= 3 else ()


def extract_base_geometry(plan: Any) -> BaseGeometry:
    if not isinstance(plan, Mapping):
        raise PrevalidationError("Build plan must be a mapping")
    candidates: list[Mapping[str, Any]] = []
    for key in ("base", "base_profile", "stock", "envelope", "part_envelope", "dimensions"):
        candidate = plan.get(key)
        if isinstance(candidate, Mapping):
            candidates.append(candidate)
    candidates.extend(step for step in _steps(plan) if _operation(step) == "base")
    candidates.append(plan)

    width = height = thickness = None
    profile: tuple[tuple[float, float], ...] = ()
    for candidate in candidates:
        width = width or _num(candidate, "width", "overall_width", "x_size", "size_x", "length")
        height = height or _num(candidate, "height", "overall_height", "y_size", "size_y")
        thickness = thickness or _num(
            candidate, "thickness", "depth", "z_size", "size_z", "plate_thickness"
        )
        profile = profile or _profile_points(_value(candidate, "profile", "points", "vertices"))
    if profile and (width is None or height is None):
        xs, ys = [item[0] for item in profile], [item[1] for item in profile]
        width = width or max(xs) - min(xs)
        height = height or max(ys) - min(ys)
    missing = [
        name
        for name, value in (("width", width), ("height", height), ("thickness", thickness))
        if value is None or value <= 0
    ]
    if missing:
        raise PrevalidationError(
            "No closed, positive base solid can be built; missing/invalid: " + ", ".join(missing)
        )
    return BaseGeometry(float(width), float(height), float(thickness), profile)


def _raw_position(value: Any) -> tuple[float, float] | None:
    if isinstance(value, Mapping):
        if "center" in value:
            nested = _raw_position(value["center"])
            if nested is not None:
                return nested
        x = _number(value.get("x", value.get("center_x")))
        y = _number(value.get("y", value.get("center_y")))
    elif isinstance(value, (list, tuple)) and len(value) >= 2:
        x, y = _number(value[0]), _number(value[1])
    else:
        return None
    return (float(x), float(y)) if x is not None and y is not None else None


def feature_positions(record: Mapping[str, Any]) -> list[tuple[float, float]]:
    """Return explicit or deterministically expanded linear/circular positions."""

    result: list[tuple[float, float]] = []
    for key in ("positions", "centers", "instances", "points"):
        raw = _value(record, key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                position = _raw_position(item)
                if position is not None:
                    result.append(position)
            if result:
                return result
    position = _raw_position(_value(record, "position", "center", "location"))
    if position is None:
        x, y = _num(record, "x", "center_x"), _num(record, "y", "center_y")
        if x is not None and y is not None:
            position = (x, y)

    # Resolver-flattened pattern instance paths in BuildStep.key_values.
    key_values = record.get("key_values")
    if isinstance(key_values, Mapping):
        flattened: dict[int, dict[str, float]] = {}
        for key, value in key_values.items():
            match = re.search(
                r"instance_positions(?:\[(?P<bracket>\d+)\]|\.(?P<dot>\d+))\."
                r"(?:placement\.)?(?P<axis>x|y)$",
                str(key),
            )
            number = _number(value)
            if match and number is not None:
                position_index = int(match.group("bracket") or match.group("dot"))
                flattened.setdefault(position_index, {})[match.group("axis")] = number
        expanded = [
            (axes["x"], axes["y"])
            for _, axes in sorted(flattened.items())
            if "x" in axes and "y" in axes
        ]
        if expanded:
            return expanded

    pattern = _value(record, "pattern")
    if isinstance(pattern, Mapping):
        count = int(_num(pattern, "count", "quantity", "qty", default=0) or 0)
        kind = str(_value(pattern, "type", "kind", default="")).lower()
        center = _raw_position(_value(pattern, "center", "position")) or position
        bolt_diameter = _num(pattern, "bolt_circle_diameter", "pitch_circle_diameter", "pcd")
        radius = _num(pattern, "radius", "bolt_circle_radius")
        if (
            count > 0
            and center
            and (radius or bolt_diameter)
            and any(token in kind for token in ("circular", "radial", "bolt", "polar"))
        ):
            radius = radius or (bolt_diameter / 2 if bolt_diameter else None)
            start = math.radians(_num(pattern, "start_angle", "angle", default=0.0) or 0.0)
            return [
                (
                    center[0] + float(radius) * math.cos(start + 2 * math.pi * index / count),
                    center[1] + float(radius) * math.sin(start + 2 * math.pi * index / count),
                )
                for index in range(count)
            ]
        spacing = _num(pattern, "spacing", "pitch")
        if (
            count > 0
            and position
            and spacing is not None
            and any(token in kind for token in ("linear", "row", "array"))
        ):
            dx = _num(pattern, "dx", "x_spacing", default=spacing) or 0.0
            dy = _num(pattern, "dy", "y_spacing", default=0.0) or 0.0
            return [(position[0] + index * dx, position[1] + index * dy) for index in range(count)]
    return [position] if position is not None else []


def _expected_quantity(record: Mapping[str, Any], positions: Sequence[Any]) -> int:
    pattern = _value(record, "pattern")
    if isinstance(pattern, Mapping):
        count = _num(pattern, "count", "quantity", "qty")
        if count is not None:
            return max(0, int(count))
    quantity = _num(record, "quantity", "qty", "count")
    if quantity is not None:
        return max(0, int(quantity))
    return len(positions)


def summarize_build_plan(build_plan: Any) -> dict[str, Any]:
    plan, _ = _load_jsonish(build_plan)
    base = extract_base_geometry(plan)
    steps = _steps(plan)
    counts = {"base": 0, "hole": 0, "cut": 0, "boss": 0, "unsupported": 0}
    expected_holes = 0
    excluded_steps = 0
    for step in steps:
        if not is_buildable_step(step):
            excluded_steps += 1
            continue
        operation = _operation(step)
        counts[operation] += 1
        if operation == "hole":
            positions = feature_positions(step)
            expected_holes += _expected_quantity(step, positions)
    return {
        "base": base.as_dict(),
        "step_count": len(steps),
        "operation_counts": counts,
        "expected_hole_count": expected_holes,
        "excluded_step_count": excluded_steps,
    }


def _cq_profile(cq: Any, points: Sequence[tuple[float, float]], z: float = 0.0) -> Any:
    workplane = cq.Workplane("XY", origin=(0.0, 0.0, z))
    return workplane.polyline(list(points)).close()


def _cq_rect(
    cq: Any, x: float, y: float, z: float, width: float, height: float, *, centered: bool
) -> Any:
    return cq.Workplane("XY", origin=(x, y, z)).rect(width, height, centered=centered)


def _top_z(record: Mapping[str, Any], base: BaseGeometry) -> float:
    return float(_num(record, "surface_z", "top_z", "z", default=base.thickness) or base.thickness)


def _hole_tool(
    cq: Any, record: Mapping[str, Any], x: float, y: float, base: BaseGeometry, max_z: float
) -> tuple[Any, list[str]]:
    warnings: list[str] = []
    diameter = _num(record, "diameter", "hole_diameter", "drill_diameter", "minor_diameter")
    radius = _num(record, "radius")
    if diameter is None and radius is not None:
        diameter = radius * 2
    if diameter is None or diameter <= 0:
        raise PrevalidationError("hole has no positive resolved diameter")
    labels = " ".join(
        str(_value(record, key, default=""))
        for key in ("type", "feature_type", "operation", "kind")
    ).lower()
    if "tap" in labels and _num(record, "minor_diameter", "tap_drill_diameter") is None:
        warnings.append(
            "Tapped hole modeled at resolved nominal diameter; thread form is non-geometric"
        )
    through = _bool(
        _value(record, "through", "thru", "is_through", "end_condition"),
        "through" in labels or "thru" in labels,
    )
    top = _top_z(record, base)
    depth = _num(record, "depth", "hole_depth")
    margin = max(base.width, base.height, base.thickness, max_z, 1.0) * 0.02 + 1e-4
    if through:
        start_z = -margin
        length = max_z + 2 * margin
    else:
        if depth is None or depth <= 0:
            raise PrevalidationError("blind hole has no positive resolved depth")
        start_z = top
        length = -depth
    tool = cq.Workplane("XY", origin=(x, y, start_z)).circle(diameter / 2).extrude(length)

    cbore_diameter = _num(record, "counterbore_diameter", "cbore_diameter", "head_diameter")
    cbore_depth = _num(record, "counterbore_depth", "cbore_depth", "head_depth")
    if cbore_diameter and cbore_depth and cbore_diameter > diameter and cbore_depth > 0:
        cbore = (
            cq.Workplane("XY", origin=(x, y, top)).circle(cbore_diameter / 2).extrude(-cbore_depth)
        )
        tool = tool.union(cbore)

    csk_diameter = _num(record, "countersink_diameter", "csk_diameter", "head_diameter")
    csk_angle = _num(record, "countersink_angle", "csk_angle", default=82.0) or 82.0
    if csk_diameter and csk_diameter > diameter:
        half_angle = math.radians(max(1.0, min(179.0, csk_angle)) / 2)
        csk_depth = (csk_diameter - diameter) / (2 * math.tan(half_angle))
        countersink = (
            cq.Workplane("XY", origin=(x, y, top))
            .circle(csk_diameter / 2)
            .workplane(offset=-csk_depth)
            .circle(diameter / 2)
            .loft(combine=True)
        )
        tool = tool.union(countersink)
    return tool, warnings


def _rect_origin(record: Mapping[str, Any], x: float, y: float) -> tuple[float, float, bool]:
    anchor = str(_value(record, "anchor", "position_basis", default="center")).lower()
    centered = anchor not in {"lower_left", "lower-left", "bottom_left", "origin", "corner"}
    return x, y, centered


def _profile_tool(cq: Any, record: Mapping[str, Any], z: float, extrusion: float) -> Any:
    points = _profile_points(_value(record, "profile", "points", "vertices"))
    if points:
        return _cq_profile(cq, points, z).extrude(extrusion)
    x_min = _num(record, "x_min")
    y_min = _num(record, "y_min")
    x_max = _num(record, "x_max")
    y_max = _num(record, "y_max")
    if None not in (x_min, y_min, x_max, y_max):
        width = float(x_max) - float(x_min)
        height = float(y_max) - float(y_min)
        if width <= 0 or height <= 0:
            raise PrevalidationError("canonical notch/cut rectangle is not positive")
        return _cq_rect(cq, float(x_min), float(y_min), z, width, height, centered=False).extrude(
            extrusion
        )
    positions = feature_positions(record)
    if not positions:
        raise PrevalidationError("feature has no resolved position")
    x, y = positions[0]
    shape = str(_value(record, "shape", "profile_type", "type", default="rectangle")).lower()
    diameter = _num(record, "diameter", "outer_diameter")
    radius = _num(record, "radius")
    if diameter is None and radius is not None:
        diameter = radius * 2
    if diameter and (
        any(token in shape for token in ("circle", "round", "cyl"))
        or _num(record, "width", "x_size") is None
    ):
        return cq.Workplane("XY", origin=(x, y, z)).circle(diameter / 2).extrude(extrusion)
    width = _num(record, "width", "x_size", "length")
    height = _num(record, "height", "y_size", "slot_width")
    if "slot" in shape or "slot" in str(_value(record, "feature_type", default="")).lower():
        length = _num(record, "length", "slot_length")
        slot_width = _num(record, "width", "slot_width", "diameter")
        if length and slot_width:
            angle = _num(record, "angle", default=0.0) or 0.0
            return (
                cq.Workplane("XY", origin=(x, y, z))
                .slot2D(length, slot_width, angle)
                .extrude(extrusion)
            )
    if width is None or height is None or width <= 0 or height <= 0:
        raise PrevalidationError("rectangular feature lacks positive width/height")
    ox, oy, centered = _rect_origin(record, x, y)
    return _cq_rect(cq, ox, oy, z, width, height, centered=centered).extrude(extrusion)


def build_cadquery_model(build_plan: Any, *, cq_module: Any) -> tuple[Any, dict[str, Any]]:
    """Build supported base/hole/cut/boss geometry and return a trace report."""

    plan = _plain(build_plan)
    base = extract_base_geometry(plan)
    if base.profile:
        model = _cq_profile(cq_module, base.profile).extrude(base.thickness)
    else:
        model = _cq_rect(cq_module, 0.0, 0.0, 0.0, base.width, base.height, centered=False).extrude(
            base.thickness
        )

    steps = _steps(plan)
    trace: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    built_holes = expected_holes = built_features = skipped_features = 0
    max_z = base.thickness + sum(
        max(0.0, _boss_extrusion_height(step) or 0.0)
        for step in steps
        if is_buildable_step(step) and _operation(step) == "boss"
    )
    for index, step in enumerate(steps):
        feature_id = _feature_id(step, index)
        exclusion_reason = step_exclusion_reason(step)
        if exclusion_reason is not None:
            skipped_features += 1
            message = f"{feature_id}: excluded from automatic geometry because {exclusion_reason}"
            warnings.append(message)
            trace.append(
                {
                    "feature_id": feature_id,
                    "operation": "excluded",
                    "status": "skipped",
                    "message": message,
                }
            )
            continue
        operation = _operation(step)
        if operation == "base":
            trace.append(
                {
                    "feature_id": feature_id,
                    "operation": operation,
                    "status": "built_as_initial_solid",
                }
            )
            continue
        if operation == "unsupported":
            skipped_features += 1
            message = f"{feature_id}: feature type is outside the S5 CadQuery subset"
            if _unsupported_is_required_geometry(step):
                errors.append(message)
                trace_status = "failed"
            else:
                warnings.append(message)
                trace_status = "skipped"
            trace.append(
                {
                    "feature_id": feature_id,
                    "operation": operation,
                    "status": trace_status,
                    "message": message,
                }
            )
            continue
        try:
            if _is_slot(step):
                _require_straight_slot(step)
            if operation == "hole":
                positions = feature_positions(step)
                expected = _expected_quantity(step, positions)
                expected_holes += expected
                if not positions:
                    raise PrevalidationError("hole has no explicit or derivable positions")
                feature_warnings: list[str] = []
                for x, y in positions:
                    tool, item_warnings = _hole_tool(cq_module, step, x, y, base, max_z)
                    model = model.cut(tool)
                    built_holes += 1
                    feature_warnings.extend(item_warnings)
                warnings.extend(f"{feature_id}: {item}" for item in dict.fromkeys(feature_warnings))
                if expected != len(positions):
                    errors.append(
                        f"{feature_id}: expected {expected} hole instances but only {len(positions)} positions were buildable"
                    )
                trace.append(
                    {
                        "feature_id": feature_id,
                        "operation": operation,
                        "status": "built",
                        "instances": len(positions),
                        "expected_instances": expected,
                    }
                )
            elif operation == "cut":
                # Notch depth is the XY edge penetration already represented
                # by the committed rectangle.  Notches are always through-all
                # and may never consume that value as a blind Z depth.
                through = _is_notch(step) or _bool(
                    _value(step, "through", "thru", "is_through", "end_condition"),
                    "through" in str(_value(step, "operation", default="")).lower(),
                )
                top = _top_z(step, base)
                depth = None if _is_notch(step) else _num(step, "depth", "cut_depth")
                if through:
                    margin = max(base.thickness, 1.0) * 0.02 + 1e-4
                    z, extrusion = -margin, max_z + 2 * margin
                else:
                    if depth is None or depth <= 0:
                        raise PrevalidationError("blind cut has no positive resolved depth")
                    z, extrusion = top, -depth
                tool = _profile_tool(cq_module, step, z, extrusion)
                model = model.cut(tool)
                trace.append({"feature_id": feature_id, "operation": operation, "status": "built"})
            elif operation == "boss":
                height = _boss_extrusion_height(step)
                if height is None or height <= 0:
                    raise PrevalidationError(
                        "boss has no positive explicit Z height (size.depth or boss.height)"
                    )
                z = _num(step, "base_z", "surface_z", "z", default=base.thickness) or base.thickness
                tool = _profile_tool(cq_module, step, z, height)
                model = model.union(tool)
                trace.append({"feature_id": feature_id, "operation": operation, "status": "built"})
            built_features += 1
        except Exception as exc:
            skipped_features += 1
            message = f"{feature_id}: {exc}"
            errors.append(message)
            trace.append(
                {
                    "feature_id": feature_id,
                    "operation": operation,
                    "status": "failed",
                    "message": str(exc),
                }
            )

    trace_report = {
        "base": base.as_dict(),
        "features": trace,
        "expected_hole_count": expected_holes,
        "built_hole_count": built_holes,
        "built_feature_count": built_features,
        "skipped_feature_count": skipped_features,
        "errors": errors,
        "warnings": warnings,
    }
    return model, trace_report


def _mesh_watertight(stl_path: Path, trimesh_module: Any = None) -> tuple[bool | None, str]:
    if trimesh_module is False:
        return None, "cadquery_topology_only"
    try:
        trimesh = trimesh_module or importlib.import_module("trimesh")
    except (ImportError, ModuleNotFoundError):
        return None, "cadquery_topology_only"
    try:
        # CadQuery's STL exporter writes triangle-local vertices.  Trimesh must
        # merge/process those vertices before edge topology can meaningfully be
        # classified as watertight; process=False produces a false negative.
        loaded = trimesh.load(str(stl_path), force="mesh", process=True)
        if hasattr(loaded, "geometry"):
            geometries = tuple(loaded.geometry.values())
            loaded = trimesh.util.concatenate(geometries) if geometries else None
        return (bool(loaded.is_watertight) if loaded is not None else False), "trimesh"
    except Exception:
        return None, "cadquery_topology_only"


def prevalidate_build(
    build_plan: Any,
    output_dir: str | os.PathLike[str] | None = None,
    *,
    stl_path: str | os.PathLike[str] | None = None,
    report_path: str | os.PathLike[str] | None = None,
    cq_module: Any = None,
    trimesh_module: Any = None,
    raise_on_failure: bool = False,
) -> PrevalidationResult:
    plan, plan_path = _load_jsonish(build_plan)
    if output_dir is None:
        if plan_path is None:
            raise PrevalidationError("output_dir is required when build_plan is not a file path")
        output = plan_path.parent
    else:
        output = Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    target_stl = Path(stl_path).expanduser().resolve() if stl_path else output / "prevalidation.stl"
    target_report = (
        Path(report_path).expanduser().resolve()
        if report_path
        else output / "prevalidation_report.json"
    )

    if cq_module is False:
        cadquery = None
    elif cq_module is not None:
        cadquery = cq_module
    else:
        try:
            cadquery = importlib.import_module("cadquery")
        except (ImportError, ModuleNotFoundError):
            cadquery = None
    if cadquery is None:
        message = "CadQuery is not installed; S5 cannot create prevalidation.stl and S6 must remain queued/manual."
        payload = {
            "stage": "S5",
            "status": "unavailable",
            "can_continue_to_s6": False,
            "stl_path": None,
            "watertight": None,
            "errors": [message],
            "warnings": [],
            "expected_hole_count": 0,
            "built_hole_count": 0,
            "built_feature_count": 0,
            "skipped_feature_count": 0,
        }
        try:
            summary = summarize_build_plan(plan)
            payload["expected_hole_count"] = summary["expected_hole_count"]
            payload["base"] = summary["base"]
        except PrevalidationError as exc:
            payload["errors"].append(str(exc))
        _atomic_json(target_report, payload)
        result = PrevalidationResult(
            "unavailable",
            False,
            None,
            target_report,
            None,
            None,
            None,
            int(payload["expected_hole_count"]),
            0,
            0,
            0,
            tuple(payload["errors"]),
            (),
        )
        if raise_on_failure:
            raise PrevalidationError(message)
        return result

    errors: list[str] = []
    warnings: list[str] = []
    stl_written = False
    volume: float | None = None
    solid_count: int | None = None
    watertight: bool | None = None
    bbox: dict[str, list[float]] | None = None
    trace: dict[str, Any]
    try:
        model, trace = build_cadquery_model(plan, cq_module=cadquery)
        errors.extend(trace["errors"])
        warnings.extend(trace["warnings"])
        shape = model.val()
        valid = bool(shape.isValid())
        solids = list(shape.Solids())
        solid_count = len(solids)
        volume = float(shape.Volume())
        bounds = shape.BoundingBox()
        bbox = {
            "min": [float(bounds.xmin), float(bounds.ymin), float(bounds.zmin)],
            "max": [float(bounds.xmax), float(bounds.ymax), float(bounds.zmax)],
            "size": [float(bounds.xlen), float(bounds.ylen), float(bounds.zlen)],
        }
        if not valid:
            errors.append("CadQuery topology validity check failed")
        if solid_count != 1:
            errors.append(f"Expected one connected solid; CadQuery found {solid_count}")
        if volume <= 0:
            errors.append(f"Expected positive volume; measured {volume:g}")

        target_stl.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=".prevalidation-", suffix=".stl", dir=target_stl.parent
        )
        os.close(fd)
        temp_stl = Path(temp_name)
        try:
            try:
                cadquery.exporters.export(model, str(temp_stl), exportType="STL")
            except TypeError:
                cadquery.exporters.export(model, str(temp_stl))
            if not temp_stl.is_file() or temp_stl.stat().st_size <= 0:
                raise PrevalidationError("CadQuery exporter produced an empty STL")
            os.replace(temp_stl, target_stl)
            stl_written = True
        finally:
            temp_stl.unlink(missing_ok=True)
        mesh_watertight, method = _mesh_watertight(target_stl, trimesh_module)
        watertight = (
            mesh_watertight if mesh_watertight is not None else (valid and solid_count == 1)
        )
        if not watertight:
            errors.append(f"STL is not watertight ({method})")
        watertight_method = (
            method if mesh_watertight is not None else "cadquery_valid_single_solid_proxy"
        )
    except Exception as exc:
        trace = {
            "expected_hole_count": 0,
            "built_hole_count": 0,
            "built_feature_count": 0,
            "skipped_feature_count": 0,
            "features": [],
        }
        errors.append(f"CadQuery build failed: {exc}")
        watertight_method = "not_run"

    expected_holes = int(trace.get("expected_hole_count", 0))
    built_holes = int(trace.get("built_hole_count", 0))
    if expected_holes != built_holes and not any(
        "expected" in item and "hole" in item for item in errors
    ):
        errors.append(f"Expected {expected_holes} holes but built {built_holes}")
    status = "failed" if errors else ("flagged" if warnings else "passed")
    can_continue = not errors and bool(stl_written and watertight)
    payload = {
        "stage": "S5",
        "status": status,
        "can_continue_to_s6": can_continue,
        "stl_path": str(target_stl) if stl_written else None,
        "watertight": watertight,
        "watertight_method": watertight_method,
        "volume": volume,
        "solid_count": solid_count,
        "bounding_box": bbox,
        "expected_hole_count": expected_holes,
        "built_hole_count": built_holes,
        "built_feature_count": int(trace.get("built_feature_count", 0)),
        "skipped_feature_count": int(trace.get("skipped_feature_count", 0)),
        "feature_trace": trace.get("features", []),
        "errors": errors,
        "warnings": warnings,
    }
    _atomic_json(target_report, payload)
    result = PrevalidationResult(
        status,
        can_continue,
        target_stl if stl_written else None,
        target_report,
        watertight,
        volume,
        solid_count,
        expected_holes,
        built_holes,
        int(trace.get("built_feature_count", 0)),
        int(trace.get("skipped_feature_count", 0)),
        tuple(errors),
        tuple(warnings),
    )
    if raise_on_failure and not can_continue:
        raise PrevalidationError("; ".join(errors) or "Prevalidation did not produce a usable STL")
    return result


# Concise stage-name aliases used by different orchestrator styles.
prevalidate = prevalidate_build
run_prevalidation = prevalidate_build


__all__ = [
    "BaseGeometry",
    "PrevalidationError",
    "PrevalidationResult",
    "build_cadquery_model",
    "extract_base_geometry",
    "feature_positions",
    "prevalidate",
    "prevalidate_build",
    "run_prevalidation",
    "summarize_build_plan",
]
