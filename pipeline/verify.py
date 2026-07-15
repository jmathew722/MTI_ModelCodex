"""Trimesh-based model verification for stage S7.

The verifier measures what STL geometry can establish reliably and labels the
rest ``UNMEASURABLE`` instead of treating absence of evidence as a pass.
"""

from __future__ import annotations

import importlib
import json
import math
import os
import re
import statistics
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .prevalidate import (
    PrevalidationError,
    extract_base_geometry,
    feature_positions,
)
from .step_policy import step_exclusion_reason

VERDICTS = frozenset({"OK", "MISSING", "MISPLACED", "WRONG_SIZE", "EXTRA", "UNMEASURABLE"})
_STL_UNIT_SCALES_TO_INCHES: tuple[tuple[str, float], ...] = (
    ("inches", 1.0),
    ("millimeters", 1.0 / 25.4),
    ("centimeters", 1.0 / 2.54),
    ("meters", 1.0 / 0.0254),
    ("feet", 12.0),
)


class VerificationError(RuntimeError):
    """Raised for invalid invocation; geometry failures are returned in reports."""


@dataclass(frozen=True, slots=True)
class VerificationSettings:
    absolute_tolerance: float = 0.005
    relative_tolerance: float = 0.02
    position_tolerance: float = 0.01
    diameter_tolerance: float = 0.01
    circularity_tolerance: float = 0.12

    @classmethod
    def from_any(cls, value: Any = None, **overrides: Any) -> VerificationSettings:
        if isinstance(value, cls):
            data = asdict(value)
        elif isinstance(value, Mapping):
            data = {str(key).lower(): item for key, item in value.items()}
        elif value is None:
            data = {}
        else:
            data = {
                name: getattr(value, name)
                for name in cls.__dataclass_fields__
                if hasattr(value, name)
            }
        data.update({key: item for key, item in overrides.items() if item is not None})
        allowed = set(cls.__dataclass_fields__)
        return cls(**{key: float(item) for key, item in data.items() if key in allowed})


@dataclass(frozen=True, slots=True)
class VerificationResult:
    status: str
    report_path: Path
    stl_path: Path
    watertight: bool | None
    checks: tuple[dict[str, Any], ...]
    verdict_counts: Mapping[str, int]
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.status == "passed"

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["report_path"] = str(self.report_path)
        result["stl_path"] = str(self.stl_path)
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
            raise VerificationError(f"Could not load build plan {path}: {exc}") from exc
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
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    if isinstance(value, Mapping):
        for key in ("resolved_value", "value", "nominal", "inches", "amount"):
            if key in value:
                result = _number(value[key])
                if result is not None:
                    return result
        return default
    if isinstance(value, str):
        mixed = re.search(r"(-?\d+)\s+(\d+)\s*/\s*(\d+)", value)
        fraction = re.search(r"(?<![\d.])(-?\d+)\s*/\s*(\d+)", value)
        try:
            if mixed:
                whole, numerator, denominator = map(float, mixed.groups())
                return whole + (-1 if whole < 0 else 1) * numerator / denominator
            if fraction:
                numerator, denominator = map(float, fraction.groups())
                return numerator / denominator
            match = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", value)
            return float(match.group(0)) if match else default
        except (ValueError, ZeroDivisionError):
            return default
    return default


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        if value.lower().strip() in {
            "true",
            "yes",
            "1",
            "through",
            "thru",
            "thru_all",
            "through_all",
            "up_to_next",
        }:
            return True
        if value.lower().strip() in {"false", "no", "0", "blind"}:
            return False
    return default


def _layers(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    result = [record]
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
        for key in keys:
            if "." in key:
                continue
            for actual, value in layer.items():
                if str(actual).rsplit(".", 1)[-1] == key and value is not None:
                    return value
    return default


def _num(record: Mapping[str, Any], *keys: str, default: float | None = None) -> float | None:
    return _number(_value(record, *keys), default)


def _steps(plan: Any) -> list[Mapping[str, Any]]:
    if isinstance(plan, list):
        return [item for item in plan if isinstance(item, Mapping)]
    if not isinstance(plan, Mapping):
        return []
    for key in ("steps", "build_steps", "build_order", "operations", "features"):
        raw = plan.get(key)
        if isinstance(raw, list):
            mapped = [item for item in raw if isinstance(item, Mapping)]
            if mapped or key != "build_order":
                return mapped
    if isinstance(plan.get("build_order"), list):
        features = plan.get("features")
        lookup: dict[str, Mapping[str, Any]] = {}
        if isinstance(features, Mapping):
            lookup = {str(key): item for key, item in features.items() if isinstance(item, Mapping)}
        return [lookup[str(item)] for item in plan["build_order"] if str(item) in lookup]
    return []


def _operation(record: Mapping[str, Any]) -> str:
    labels = " ".join(
        str(_value(record, key, default=""))
        for key in ("operation", "feature_type", "type", "kind", "name")
    ).lower()
    if any(
        token in labels
        for token in ("hole", "drill", "counterbore", "countersink", "cbore", "csk", "tap")
    ):
        return "hole"
    if any(token in labels for token in ("boss", "protrusion", "additive", "pad")):
        return "boss"
    if any(token in labels for token in ("cut", "notch", "slot", "pocket", "remove")):
        return "cut"
    if any(
        token in labels for token in ("base solid", "base_profile", "base profile", "stock")
    ) or labels.strip() in {"base", "plate"}:
        return "base"
    return "non_geometric"


def _feature_id(record: Mapping[str, Any], index: int) -> str:
    return str(_value(record, "feature_id", "id", "fid", "name", default=f"feature_{index:03d}"))


def _part_id(plan: Any, plan_path: Path | None) -> str:
    if isinstance(plan, Mapping):
        raw = plan.get("part_id") or plan.get("part_name") or plan.get("name")
        if raw:
            return re.sub(r"[^A-Za-z0-9._-]+", "_", str(raw)).strip("._-") or "part"
    if plan_path:
        return re.sub(r"_build_plan$", "", plan_path.stem, flags=re.IGNORECASE)
    return "part"


def _tolerance(
    expected: float, settings: VerificationSettings, specific: float | None = None
) -> float:
    return max(specific or settings.absolute_tolerance, abs(expected) * settings.relative_tolerance)


def compare_measurement(
    expected: float,
    measured: float,
    *,
    settings: VerificationSettings | Mapping[str, Any] | Any = None,
    tolerance: float | None = None,
) -> tuple[bool, float]:
    config = VerificationSettings.from_any(settings)
    allowed = _tolerance(expected, config, tolerance)
    return abs(float(measured) - float(expected)) <= allowed, allowed


def _infer_stl_scale_to_inches(
    raw_extents: Sequence[float],
    expected_width: float,
    expected_height: float,
    settings: VerificationSettings,
) -> tuple[float, str | None, str]:
    """Select one known STL unit conversion from the committed XY envelope."""

    candidates: list[tuple[float, str, float]] = []
    for unit_name, scale in _STL_UNIT_SCALES_TO_INCHES:
        measured_width = float(raw_extents[0]) * scale
        measured_height = float(raw_extents[1]) * scale
        width_ok, _ = compare_measurement(expected_width, measured_width, settings=settings)
        height_ok, _ = compare_measurement(expected_height, measured_height, settings=settings)
        if width_ok and height_ok:
            score = (
                abs(measured_width - expected_width) / expected_width
                + abs(measured_height - expected_height) / expected_height
            )
            candidates.append((score, unit_name, scale))
    if len(candidates) == 1:
        _, unit_name, scale = candidates[0]
        return scale, unit_name, "matched committed base width and height"
    if len(candidates) > 1:
        candidates.sort(key=lambda item: (item[0], item[1]))
        best = candidates[0]
        if not math.isclose(best[0], candidates[1][0], rel_tol=0.0, abs_tol=1e-12):
            return best[2], best[1], "uniquely best known-unit match to base width and height"
        return 1.0, None, "ambiguous known-unit matches; STL coordinates left unchanged"
    return 1.0, None, "no known-unit conversion matched the committed base envelope"


def _apply_mesh_scale(mesh: Any, scale: float) -> None:
    if math.isclose(scale, 1.0, rel_tol=0.0, abs_tol=1e-15):
        return
    apply_scale = getattr(mesh, "apply_scale", None)
    if not callable(apply_scale):
        raise VerificationError("Loaded STL mesh cannot apply the inferred unit scale")
    apply_scale(scale)


def _load_mesh(trimesh: Any, path: Path) -> Any:
    loaded = trimesh.load(str(path), force="mesh", process=True)
    if hasattr(loaded, "geometry"):
        geometries = tuple(loaded.geometry.values())
        if not geometries:
            raise VerificationError("STL scene contains no geometry")
        loaded = trimesh.util.concatenate(geometries)
    if not hasattr(loaded, "vertices") or len(loaded.vertices) == 0:
        raise VerificationError("STL contains no mesh vertices")
    return loaded


def _xyz(value: Any) -> list[float]:
    values = list(value)
    return [float(values[0]), float(values[1]), float(values[2])]


def _section_loops(
    mesh: Any, z: float, circularity_tolerance: float
) -> list[dict[str, Any]] | None:
    try:
        section = mesh.section(plane_origin=[0.0, 0.0, float(z)], plane_normal=[0.0, 0.0, 1.0])
    except Exception:
        return None
    if section is None:
        return []
    try:
        paths = section.discrete
    except Exception:
        return None
    loops: list[dict[str, Any]] = []
    for path in paths:
        points = [_xyz(point) for point in path]
        if len(points) < 6:
            continue
        closure = math.dist(points[0][:2], points[-1][:2])
        if closure > 1e-4:
            continue
        core = points[:-1] if points[0] == points[-1] else points
        cx = statistics.fmean(point[0] for point in core)
        cy = statistics.fmean(point[1] for point in core)
        radii = [math.hypot(point[0] - cx, point[1] - cy) for point in core]
        radius = statistics.median(radii)
        if radius <= 0:
            continue
        circularity = statistics.pstdev(radii) / radius if len(radii) > 1 else 1.0
        if circularity <= circularity_tolerance:
            loops.append(
                {
                    "center": [cx, cy],
                    "diameter": radius * 2,
                    "circularity_error": circularity,
                    "point_count": len(core),
                }
            )
    return loops


def _nearest_loop(
    loops: Sequence[Mapping[str, Any]], position: tuple[float, float]
) -> tuple[Mapping[str, Any] | None, float | None]:
    if not loops:
        return None, None
    candidate = min(loops, key=lambda item: math.dist(position, item["center"]))
    return candidate, math.dist(position, candidate["center"])


def _contains(mesh: Any, point: Sequence[float]) -> bool | None:
    try:
        result = mesh.contains([list(point)])
        return bool(result[0])
    except Exception:
        return None


def _hole_diameter(record: Mapping[str, Any]) -> float | None:
    diameter = _num(record, "diameter", "hole_diameter", "drill_diameter", "minor_diameter")
    radius = _num(record, "radius")
    return diameter if diameter is not None else (radius * 2 if radius is not None else None)


def _verify_hole(
    mesh: Any,
    record: Mapping[str, Any],
    feature_id: str,
    base: Any,
    bounds: Sequence[Sequence[float]],
    settings: VerificationSettings,
    section_cache: dict[float, list[dict[str, Any]] | None],
) -> tuple[list[dict[str, Any]], list[tuple[float, float, float]]]:
    checks: list[dict[str, Any]] = []
    expected_for_matching: list[tuple[float, float, float]] = []
    positions = feature_positions(record)
    diameter = _hole_diameter(record)
    if not positions or diameter is None or diameter <= 0:
        return (
            [
                {
                    "check_id": feature_id,
                    "feature_id": feature_id,
                    "kind": "hole",
                    "verdict": "UNMEASURABLE",
                    "severity": "HIGH",
                    "message": "Resolved hole position/diameter is unavailable",
                }
            ],
            expected_for_matching,
        )
    labels = " ".join(
        str(_value(record, key, default=""))
        for key in ("operation", "type", "feature_type", "kind")
    ).lower()
    through = _bool(
        _value(record, "through", "thru", "is_through", "end_condition"),
        "through" in labels or "thru" in labels,
    )
    top = _num(record, "surface_z", "top_z", "z", default=base.thickness) or base.thickness
    depth = _num(record, "depth", "hole_depth")
    if through:
        z_mid = max(
            float(bounds[0][2]) + settings.absolute_tolerance * 2,
            min(base.thickness * 0.5, float(bounds[1][2]) - settings.absolute_tolerance * 2),
        )
    elif depth and depth > 0:
        z_mid = top - depth * 0.5
    else:
        z_mid = top - min(base.thickness * 0.25, settings.absolute_tolerance * 4)
    cache_key = round(z_mid, 9)
    if cache_key not in section_cache:
        section_cache[cache_key] = _section_loops(mesh, z_mid, settings.circularity_tolerance)
    loops = section_cache[cache_key]
    for instance, position in enumerate(positions, 1):
        check_id = feature_id if len(positions) == 1 else f"{feature_id}[{instance}]"
        expected_for_matching.append((position[0], position[1], diameter))
        if loops is None:
            checks.append(
                {
                    "check_id": check_id,
                    "feature_id": feature_id,
                    "kind": "hole",
                    "verdict": "UNMEASURABLE",
                    "severity": "HIGH",
                    "expected": {
                        "position": list(position),
                        "diameter": diameter,
                        "through": through,
                    },
                    "message": "Mesh sectioning failed",
                }
            )
            continue
        loop, offset = _nearest_loop(loops, position)
        max_match_distance = max(settings.position_tolerance * 4, diameter)
        if loop is None or offset is None or offset > max_match_distance:
            checks.append(
                {
                    "check_id": check_id,
                    "feature_id": feature_id,
                    "kind": "hole",
                    "verdict": "MISSING",
                    "severity": "CRITICAL",
                    "expected": {
                        "position": list(position),
                        "diameter": diameter,
                        "through": through,
                    },
                    "message": "No circular void found at the expected position",
                }
            )
            continue
        position_ok = offset <= _tolerance(
            max(abs(position[0]), abs(position[1]), 1.0), settings, settings.position_tolerance
        )
        size_ok, diameter_allowed = compare_measurement(
            diameter,
            float(loop["diameter"]),
            settings=settings,
            tolerance=settings.diameter_tolerance,
        )
        verdict = "OK"
        severity = "INFO"
        message = "Hole position and diameter agree with the build plan"
        issue_code = None
        if not position_ok:
            verdict, severity, message = (
                "MISPLACED",
                "CRITICAL",
                "Circular void center is outside position tolerance",
            )
        elif not size_ok:
            verdict, severity, message = (
                "WRONG_SIZE",
                "CRITICAL",
                "Circular void diameter is outside size tolerance",
            )

        # Cross-sections near each expected depth endpoint distinguish through
        # and blind behavior without assuming STL unit metadata.
        depth_evidence: dict[str, Any] = {}
        if through:
            low_z = float(bounds[0][2]) + max(
                settings.absolute_tolerance * 2, base.thickness * 0.03
            )
            high_z = min(
                top - max(settings.absolute_tolerance * 2, base.thickness * 0.03),
                float(bounds[1][2]) - settings.absolute_tolerance * 2,
            )
            endpoint_hits: list[bool | None] = []
            for label, test_z in (("near_bottom", low_z), ("near_top", high_z)):
                key = round(test_z, 9)
                if key not in section_cache:
                    section_cache[key] = _section_loops(
                        mesh, test_z, settings.circularity_tolerance
                    )
                endpoint_loops = section_cache[key]
                if endpoint_loops is None:
                    hit = None
                else:
                    endpoint_loop, endpoint_offset = _nearest_loop(endpoint_loops, position)
                    hit = bool(
                        endpoint_loop is not None
                        and endpoint_offset is not None
                        and endpoint_offset <= max_match_distance
                    )
                depth_evidence[label] = hit
                endpoint_hits.append(hit)
            if False in endpoint_hits and verdict == "OK":
                verdict, severity, message, issue_code = (
                    "MISSING",
                    "CRITICAL",
                    "Hole does not break both expected faces",
                    "HOLE_NOT_THROUGH",
                )
        elif depth and depth > 0:
            below = top - depth - max(settings.absolute_tolerance * 2, depth * 0.03)
            if below > float(bounds[0][2]) + settings.absolute_tolerance:
                key = round(below, 9)
                if key not in section_cache:
                    section_cache[key] = _section_loops(mesh, below, settings.circularity_tolerance)
                below_loops = section_cache[key]
                if below_loops is None:
                    depth_evidence["below_blind_bottom"] = None
                else:
                    below_loop, below_offset = _nearest_loop(below_loops, position)
                    persists = bool(
                        below_loop is not None
                        and below_offset is not None
                        and below_offset <= max_match_distance
                    )
                    depth_evidence["below_blind_bottom"] = persists
                    if persists and verdict == "OK":
                        verdict, severity, message, issue_code = (
                            "WRONG_SIZE",
                            "CRITICAL",
                            "Blind hole continues below its resolved depth",
                            "BLIND_DEPTH_EXCEEDED",
                        )
        check = {
            "check_id": check_id,
            "feature_id": feature_id,
            "kind": "hole",
            "verdict": verdict,
            "severity": severity,
            "expected": {
                "position": list(position),
                "diameter": diameter,
                "through": through,
                "depth": depth,
            },
            "measured": {
                "position": list(loop["center"]),
                "diameter": float(loop["diameter"]),
                "position_offset": offset,
                "circularity_error": loop["circularity_error"],
                "depth_evidence": depth_evidence,
            },
            "tolerance": {"position": settings.position_tolerance, "diameter": diameter_allowed},
            "message": message,
        }
        if issue_code:
            check["issue_code"] = issue_code
        checks.append(check)
    return checks, expected_for_matching


def _cut_probe(record: Mapping[str, Any], base: Any) -> tuple[float, float, float] | None:
    positions = feature_positions(record)
    if positions:
        x, y = positions[0]
    else:
        x_min, y_min = _num(record, "x_min"), _num(record, "y_min")
        x_max, y_max = _num(record, "x_max"), _num(record, "y_max")
        if None in (x_min, y_min, x_max, y_max):
            return None
        x, y = (float(x_min) + float(x_max)) / 2, (float(y_min) + float(y_max)) / 2
    anchor = str(_value(record, "anchor", "position_basis", default="center")).lower()
    if anchor in {"lower_left", "lower-left", "bottom_left", "corner", "origin"}:
        x += (_num(record, "width", "x_size", default=0.0) or 0.0) / 2
        y += (_num(record, "height", "y_size", default=0.0) or 0.0) / 2
    labels = " ".join(
        str(_value(record, key, default="")) for key in ("operation", "type", "feature_type")
    ).lower()
    through = _bool(
        _value(record, "through", "thru", "is_through", "end_condition"),
        "through" in labels or "thru" in labels,
    )
    top = _num(record, "surface_z", "top_z", "z", default=base.thickness) or base.thickness
    depth = _num(record, "depth", "cut_depth")
    if through:
        z = base.thickness * 0.5
    elif depth and depth > 0:
        z = top - depth * 0.5
    else:
        z = top - min(base.thickness * 0.1, 0.01)
    return x, y, z


def _edge_probe(
    record: Mapping[str, Any], probe: tuple[float, float, float], base: Any, epsilon: float
) -> tuple[float, float, float] | None:
    edge = str(_value(record, "edge", "side", "open_edge", default="")).lower()
    x, y, z = probe
    if edge in {"left", "west", "x_min"}:
        return epsilon, y, z
    if edge in {"right", "east", "x_max"}:
        return base.width - epsilon, y, z
    if edge in {"bottom", "south", "y_min"}:
        return x, epsilon, z
    if edge in {"top", "north", "y_max"}:
        return x, base.height - epsilon, z
    return None


def _verify_cut(
    mesh: Any, record: Mapping[str, Any], feature_id: str, base: Any, settings: VerificationSettings
) -> dict[str, Any]:
    probe = _cut_probe(record, base)
    if probe is None:
        return {
            "check_id": feature_id,
            "feature_id": feature_id,
            "kind": "cut",
            "verdict": "UNMEASURABLE",
            "severity": "HIGH",
            "message": "Cut has no resolved probe position",
        }
    contains = _contains(mesh, probe)
    if contains is None:
        return {
            "check_id": feature_id,
            "feature_id": feature_id,
            "kind": "cut",
            "verdict": "UNMEASURABLE",
            "severity": "HIGH",
            "expected": {"material_absent_at": list(probe)},
            "message": "Point-in-solid query is unavailable (trimesh optional spatial index may be missing)",
        }
    verdict, severity, message = (
        ("OK", "INFO", "Material is absent at the resolved cut probe")
        if not contains
        else ("MISSING", "CRITICAL", "Material remains at the resolved cut probe")
    )
    issue_code = None
    edge_probe = _edge_probe(
        record,
        probe,
        base,
        max(settings.absolute_tolerance * 2, min(base.width, base.height) * 0.002),
    )
    edge_contains = None
    if edge_probe is not None:
        edge_contains = _contains(mesh, edge_probe)
        if edge_contains is True:
            verdict, severity, message, issue_code = (
                "MISSING",
                "CRITICAL",
                "Cut does not break the specified drawn edge",
                "EDGE_NOT_BROKEN",
            )
        elif edge_contains is None and verdict == "OK":
            verdict, severity, message = "UNMEASURABLE", "HIGH", "Edge break could not be probed"
    result = {
        "check_id": feature_id,
        "feature_id": feature_id,
        "kind": "cut",
        "verdict": verdict,
        "severity": severity,
        "expected": {"material_absent_at": list(probe)},
        "measured": {
            "probe_contains_material": contains,
            "edge_probe": list(edge_probe) if edge_probe else None,
            "edge_probe_contains_material": edge_contains,
        },
        "message": message,
    }
    if issue_code:
        result["issue_code"] = issue_code
    return result


def _verify_boss(
    mesh: Any, record: Mapping[str, Any], feature_id: str, base: Any
) -> dict[str, Any]:
    positions = feature_positions(record)
    height = _num(record, "height", "boss_height", "depth")
    if not positions or not height or height <= 0:
        return {
            "check_id": feature_id,
            "feature_id": feature_id,
            "kind": "boss",
            "verdict": "UNMEASURABLE",
            "severity": "HIGH",
            "message": "Boss position/height is unresolved",
        }
    x, y = positions[0]
    base_z = _num(record, "base_z", "surface_z", "z", default=base.thickness) or base.thickness
    probe = (x, y, base_z + height * 0.5)
    contains = _contains(mesh, probe)
    if contains is None:
        verdict, severity, message = "UNMEASURABLE", "HIGH", "Point-in-solid query is unavailable"
    elif contains:
        verdict, severity, message = "OK", "INFO", "Material is present at the resolved boss probe"
    else:
        verdict, severity, message = (
            "MISSING",
            "CRITICAL",
            "No material exists at the resolved boss probe",
        )
    return {
        "check_id": feature_id,
        "feature_id": feature_id,
        "kind": "boss",
        "verdict": verdict,
        "severity": severity,
        "expected": {"material_present_at": list(probe), "height": height},
        "measured": {"probe_contains_material": contains},
        "message": message,
    }


_MUST_MEET_RE = re.compile(
    r"^\s*(?:overall\s+)?(?P<field>width|height|thickness|length|x|y|z|volume|hole\s*count|holes)\s*"
    r"(?P<op><=|>=|==|=|<|>|is)?\s*"
    r"(?P<value>[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*"
    r"(?P<unit>mm|millimeters?|in(?:ches)?|in\^?3|mm\^?3)?\s*$",
    re.IGNORECASE,
)


def parse_must_meet_constraints(spec: str | os.PathLike[str] | None) -> list[dict[str, Any]]:
    if spec is None:
        return []
    if isinstance(spec, os.PathLike) or (
        isinstance(spec, str) and "\n" not in spec and Path(spec).is_file()
    ):
        try:
            text = Path(spec).read_text(encoding="utf-8-sig")
        except OSError:
            text = str(spec)
    else:
        text = str(spec)
    result: list[dict[str, Any]] = []
    for line_number, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"^[-*\d.)\s]+", "", raw).strip()
        if not line or line.startswith("#"):
            continue
        match = _MUST_MEET_RE.fullmatch(line)
        if not match:
            result.append({"line": line_number, "text": line, "parsed": False})
            continue
        field = match.group("field").lower().replace(" ", "_")
        if field == "holes":
            field = "hole_count"
        result.append(
            {
                "line": line_number,
                "text": line,
                "parsed": True,
                "field": field,
                "operator": "=" if match.group("op") in {None, "is", "=="} else match.group("op"),
                "value": float(match.group("value")),
                "unit": (match.group("unit") or "").lower(),
            }
        )
    return result


def _verify_constraints(
    constraints: Sequence[Mapping[str, Any]],
    measurements: Mapping[str, float],
    settings: VerificationSettings,
    plan_units: str,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for item in constraints:
        check_id = f"must_meet_line_{item['line']}"
        if not item.get("parsed"):
            checks.append(
                {
                    "check_id": check_id,
                    "kind": "must_meet",
                    "verdict": "UNMEASURABLE",
                    "severity": "HIGH",
                    "expected": item.get("text"),
                    "message": "Constraint is not in a deterministic field/operator/value form",
                }
            )
            continue
        field = str(item["field"])
        measured = measurements.get(field)
        if measured is None:
            checks.append(
                {
                    "check_id": check_id,
                    "kind": "must_meet",
                    "verdict": "UNMEASURABLE",
                    "severity": "HIGH",
                    "expected": dict(item),
                    "message": f"No measurement is available for {field}",
                }
            )
            continue
        expected = float(item["value"])
        unit = str(item.get("unit") or "")
        if unit.startswith("mm") and plan_units.lower().startswith("in"):
            expected = expected / (25.4 ** (3 if field == "volume" else 1))
        elif unit.startswith("in") and plan_units.lower().startswith("mm"):
            expected = expected * (25.4 ** (3 if field == "volume" else 1))
        op = str(item["operator"])
        tolerance = _tolerance(expected, settings)
        if op == "=":
            passed = abs(measured - expected) <= tolerance
        elif op == "<=":
            passed = measured <= expected + tolerance
        elif op == ">=":
            passed = measured >= expected - tolerance
        elif op == "<":
            passed = measured < expected
        else:
            passed = measured > expected
        checks.append(
            {
                "check_id": check_id,
                "kind": "must_meet",
                "verdict": "OK" if passed else "WRONG_SIZE",
                "severity": "INFO" if passed else "CRITICAL",
                "expected": {
                    "field": field,
                    "operator": op,
                    "value": expected,
                    "units": plan_units,
                },
                "measured": measured,
                "tolerance": tolerance,
                "message": "Constraint satisfied" if passed else "Must-meet constraint violated",
            }
        )
    return checks


def verify_model(
    build_plan: Any,
    stl_path: str | os.PathLike[str],
    output_dir: str | os.PathLike[str] | None = None,
    *,
    report_path: str | os.PathLike[str] | None = None,
    must_meet_spec: str | os.PathLike[str] | None = None,
    settings: VerificationSettings | Mapping[str, Any] | Any = None,
    trimesh_module: Any = None,
) -> VerificationResult:
    plan, plan_path = _load_jsonish(build_plan)
    stl = Path(stl_path).expanduser().resolve()
    if output_dir is None:
        output = plan_path.parent if plan_path else stl.parent
    else:
        output = Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    part_id = _part_id(plan, plan_path)
    target_report = (
        Path(report_path).expanduser().resolve()
        if report_path
        else output / f"{part_id}_feature_verification.json"
    )
    config = VerificationSettings.from_any(settings)

    if trimesh_module is False:
        trimesh = None
    elif trimesh_module is not None:
        trimesh = trimesh_module
    else:
        try:
            trimesh = importlib.import_module("trimesh")
        except (ImportError, ModuleNotFoundError):
            trimesh = None
    if trimesh is None:
        message = "trimesh is not installed; STL verification could not run."
        payload = {
            "stage": "S7",
            "status": "unavailable",
            "part_id": part_id,
            "stl_path": str(stl),
            "watertight": None,
            "checks": [],
            "verdict_counts": {name: 0 for name in sorted(VERDICTS)},
            "errors": [message],
            "warnings": [],
        }
        _atomic_json(target_report, payload)
        return VerificationResult(
            "unavailable", target_report, stl, None, (), payload["verdict_counts"], (message,), ()
        )
    if not stl.is_file():
        raise VerificationError(f"STL does not exist: {stl}")

    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    watertight: bool | None = None
    mesh_measurements: dict[str, Any] = {}
    try:
        base = extract_base_geometry(plan)
        mesh = _load_mesh(trimesh, stl)
        watertight = bool(mesh.is_watertight)
        raw_bounds = [_xyz(mesh.bounds[0]), _xyz(mesh.bounds[1])]
        raw_extents = [raw_bounds[1][index] - raw_bounds[0][index] for index in range(3)]
        unit_scale, inferred_stl_units, scale_basis = _infer_stl_scale_to_inches(
            raw_extents,
            base.width,
            base.height,
            config,
        )
        _apply_mesh_scale(mesh, unit_scale)
        bounds = [_xyz(mesh.bounds[0]), _xyz(mesh.bounds[1])]
        extents = [bounds[1][index] - bounds[0][index] for index in range(3)]
        volume = abs(float(mesh.volume))
        mesh_measurements = {
            "raw_bounds": raw_bounds,
            "raw_extents": raw_extents,
            "raw_stl_units": "unitless",
            "inferred_stl_source_units": inferred_stl_units,
            "stl_scale_to_inches": unit_scale,
            "unit_inference_basis": scale_basis,
            "bounds": bounds,
            "extents": extents,
            "volume": volume,
            "units": "inches",
        }
        if inferred_stl_units is None:
            warnings.append(
                f"STL unit scale was not inferred: {scale_basis}; verification used raw coordinates."
            )
        if not watertight:
            checks.append(
                {
                    "check_id": "mesh_watertight",
                    "kind": "topology",
                    "verdict": "MISSING",
                    "severity": "CRITICAL",
                    "expected": True,
                    "measured": False,
                    "message": "STL is not watertight",
                }
            )
        else:
            checks.append(
                {
                    "check_id": "mesh_watertight",
                    "kind": "topology",
                    "verdict": "OK",
                    "severity": "INFO",
                    "expected": True,
                    "measured": True,
                    "message": "STL is watertight",
                }
            )

        envelope_checks = []
        for axis, expected, measured in (
            ("width", base.width, extents[0]),
            ("height", base.height, extents[1]),
        ):
            matched, allowed = compare_measurement(expected, measured, settings=config)
            envelope_checks.append(
                {
                    "axis": axis,
                    "expected": expected,
                    "measured": measured,
                    "tolerance": allowed,
                    "matched": matched,
                }
            )
        origin_ok = all(abs(bounds[0][index]) <= _tolerance(0.0, config) for index in range(3))
        envelope_ok = (
            all(item["matched"] for item in envelope_checks)
            and origin_ok
            and extents[2] + _tolerance(base.thickness, config) >= base.thickness
        )
        checks.append(
            {
                "check_id": "base_envelope",
                "kind": "base",
                "verdict": "OK" if envelope_ok else "WRONG_SIZE",
                "severity": "INFO" if envelope_ok else "CRITICAL",
                "expected": {
                    "origin": [0.0, 0.0, 0.0],
                    "width": base.width,
                    "height": base.height,
                    "minimum_thickness": base.thickness,
                },
                "measured": {"bounds": bounds, "extents": extents, "axis_checks": envelope_checks},
                "message": "Base envelope agrees with the build plan"
                if envelope_ok
                else "Base envelope/origin differs from the build plan",
            }
        )

        section_cache: dict[float, list[dict[str, Any]] | None] = {}
        expected_holes: list[tuple[float, float, float]] = []
        for index, step in enumerate(_steps(plan)):
            feature_id = _feature_id(step, index)
            exclusion_reason = step_exclusion_reason(step)
            if exclusion_reason is not None:
                checks.append(
                    {
                        "check_id": f"{feature_id}__excluded",
                        "feature_id": feature_id,
                        "kind": "excluded",
                        "verdict": "OK",
                        "severity": "INFO",
                        "status": "SKIPPED",
                        "expected": "no automatic geometry",
                        "message": f"Geometry check skipped because {exclusion_reason}",
                    }
                )
                continue
            operation = _operation(step)
            if operation == "hole":
                item_checks, item_expected = _verify_hole(
                    mesh, step, feature_id, base, bounds, config, section_cache
                )
                checks.extend(item_checks)
                expected_holes.extend(item_expected)
            elif operation == "cut":
                checks.append(_verify_cut(mesh, step, feature_id, base, config))
            elif operation == "boss":
                checks.append(_verify_boss(mesh, step, feature_id, base))

        mid_z = bounds[0][2] + min(base.thickness * 0.5, max(0.0, extents[2] * 0.5))
        key = round(mid_z, 9)
        if key not in section_cache:
            section_cache[key] = _section_loops(mesh, mid_z, config.circularity_tolerance)
        mid_loops = section_cache[key]
        if mid_loops is None:
            warnings.append("Could not scan for extra circular voids at base mid-plane")
        else:
            for loop_index, loop in enumerate(mid_loops, 1):
                # Ignore the outer boundary of a circular part and match every
                # remaining circular void to a planned position and diameter.
                if float(loop["diameter"]) >= 0.8 * max(base.width, base.height):
                    continue
                matched = any(
                    math.dist((x, y), loop["center"])
                    <= max(config.position_tolerance * 2, diameter * 0.25)
                    and abs(float(loop["diameter"]) - diameter)
                    <= _tolerance(diameter, config, config.diameter_tolerance * 2)
                    for x, y, diameter in expected_holes
                )
                if not matched:
                    checks.append(
                        {
                            "check_id": f"extra_hole_{loop_index}",
                            "kind": "hole",
                            "verdict": "EXTRA",
                            "severity": "CRITICAL",
                            "expected": None,
                            "measured": loop,
                            "message": "Unplanned circular void found at the base mid-plane",
                        }
                    )

        constraints = parse_must_meet_constraints(must_meet_spec)
        measurement_lookup = {
            "width": extents[0],
            "x": extents[0],
            "length": extents[0],
            "height": extents[1],
            "y": extents[1],
            "thickness": extents[2],
            "z": extents[2],
            "volume": volume,
            "hole_count": float(len(mid_loops or [])),
        }
        checks.extend(
            _verify_constraints(constraints, measurement_lookup, config, mesh_measurements["units"])
        )
    except (VerificationError, PrevalidationError) as exc:
        errors.append(str(exc))
    except Exception as exc:
        errors.append(f"Trimesh verification failed: {exc}")

    verdict_counts = {name: 0 for name in sorted(VERDICTS)}
    for check in checks:
        verdict = str(check.get("verdict", "UNMEASURABLE"))
        if verdict not in VERDICTS:
            verdict = "UNMEASURABLE"
            check["verdict"] = verdict
        verdict_counts[verdict] += 1
    hard_failures = sum(
        verdict_counts[name] for name in ("MISSING", "MISPLACED", "WRONG_SIZE", "EXTRA")
    )
    status = (
        "failed"
        if errors or hard_failures
        else ("flagged" if verdict_counts["UNMEASURABLE"] or warnings else "passed")
    )
    payload = {
        "stage": "S7",
        "status": status,
        "part_id": part_id,
        "stl_path": str(stl),
        "watertight": watertight,
        "mesh_measurements": mesh_measurements,
        "checks": checks,
        "verdict_counts": verdict_counts,
        "errors": errors,
        "warnings": warnings,
    }
    _atomic_json(target_report, payload)
    return VerificationResult(
        status,
        target_report,
        stl,
        watertight,
        tuple(checks),
        verdict_counts,
        tuple(errors),
        tuple(warnings),
    )


verify = verify_model
run_verification = verify_model


__all__ = [
    "VERDICTS",
    "VerificationError",
    "VerificationResult",
    "VerificationSettings",
    "compare_measurement",
    "parse_must_meet_constraints",
    "run_verification",
    "verify",
    "verify_model",
]
