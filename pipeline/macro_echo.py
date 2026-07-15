"""Literal and fragment round-trip gate for template-caged macro output."""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
from typing import Any

from pipeline.io_utils import atomic_write_json, read_json
from pipeline.prevalidate import feature_positions
from pipeline.step_policy import is_buildable_step

LITERAL_RE = re.compile(
    r"^\s*'\s*D2P_LITERAL\s+(?P<fid>\S+)\s+(?P<field>\S+)\s+(?P<value>[-+0-9.eE]+)\s*$"
)
FRAGMENT_MARKER_RE = re.compile(
    r"^\s*'\s*D2P_FRAGMENT_(?P<edge>BEGIN|END)\s+(?P<fragment_id>\S+)\s*$"
)
PLACEHOLDER_RE = re.compile(r"%%([A-Z][A-Z0-9_]*)")
SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_]+")
TEMPLATE_DIR = Path(__file__).with_name("macro_templates")
SUPPORT_FILE_NAMES = {
    "00_setup.vba",
    "01a_reference_geometry.vba",
    "ZZ_final_verify.vba",
    "ZZZ_export_stl.vba",
    "RUN_ALL.vba",
}


class MacroEchoError(RuntimeError):
    def __init__(self, report: dict[str, Any]):
        super().__init__(f"macro echo check failed with {report['error_count']} error(s)")
        self.report = report


def _same_number(left: str | float, right: str | float) -> bool:
    try:
        a, b = float(left), float(right)
    except (TypeError, ValueError):
        return str(left) == str(right)
    return math.isclose(a, b, rel_tol=1e-10, abs_tol=1e-12)


def _plain(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    return value


def _safe_id(value: Any, default: str = "feature") -> str:
    cleaned = SAFE_ID_RE.sub("_", str(value or default)).strip("_") or default
    if cleaned[0].isdigit():
        cleaned = "F_" + cleaned
    return cleaned[:80]


def _safe_comment(value: Any) -> str:
    return " ".join(str(value or "").replace("\x00", "").split())[:240]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_fragment(fragment: dict[str, Any]) -> str | None:
    """Re-render a manifest fragment from a repository-owned template."""

    template_name = str(fragment.get("template") or "")
    if Path(template_name).name != template_name:
        return None
    template_path = TEMPLATE_DIR / template_name
    if not template_path.is_file() or template_path.suffix != ".tmpl":
        return None
    values = {
        "FID": str(fragment.get("feature_id") or ""),
        "FRAGMENT_ID": str(fragment.get("id") or ""),
    }
    literals = fragment.get("literals")
    if not isinstance(literals, dict):
        return None
    values.update({str(key).upper() + "_IN": str(value) for key, value in literals.items()})
    template = template_path.read_text(encoding="utf-8")
    required = set(PLACEHOLDER_RE.findall(template))
    if required != set(values):
        return None
    rendered = PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], template)
    return rendered.rstrip() + "\n"


def _canonical_feature_module(file_record: dict[str, Any]) -> str:
    fid = _safe_id(file_record.get("feature_id"))
    fragments = file_record.get("fragments") or []
    body = "".join(str(fragment.get("text") or "") for fragment in fragments)
    if not body:
        body = "    ' Non-geometric or unresolved operation retained for engineering review."
    sub = "D2P_" + fid
    description = _safe_comment(
        f"{file_record.get('kind', '')}: {file_record.get('operation', '')}"
    )
    return f'''Option Explicit

Public Sub {sub}()
    On Error GoTo Failed
    Dim swApp As Object, swModel As Object, swFeat As Object, swSegment As Object
    Dim boolstatus As Boolean, slotSegments As Variant
    Set swApp = Application.SldWorks
    Set swModel = swApp.ActiveDoc
    If swModel Is Nothing Then Err.Raise vbObjectError + 2200, "{sub}", "No active part document"
    ' {description}
{body}
    If Not swFeat Is Nothing Then swFeat.Name = "{fid}"
    Call D2P_LogResult("{fid}", "PASS", "completed")
    Exit Sub
Failed:
    Call D2P_LogResult("{fid}", "FAIL", CStr(Err.Number) & ": " & Err.Description)
    Err.Raise Err.Number, "{sub}", Err.Description
End Sub
'''


def _plan_steps(plan: dict[str, Any]) -> list[dict[str, Any]]:
    raw = plan.get("build_order") or plan.get("steps") or []
    return [dict(item) for item in raw if isinstance(item, dict)]


def _step_value(step: dict[str, Any], *keys: str) -> float | None:
    layers = [step]
    for name in ("key_values", "placement", "verification_expectations"):
        value = step.get(name)
        if isinstance(value, dict):
            layers.append(value)
    for layer in layers:
        for key in keys:
            if key in layer and layer[key] is not None:
                try:
                    return float(layer[key])
                except (TypeError, ValueError):
                    continue
    return None


def _profile_points(step: dict[str, Any]) -> tuple[tuple[float, float], ...] | None:
    key_values = step.get("key_values") if isinstance(step.get("key_values"), dict) else {}
    profile = key_values.get("profile", step.get("profile"))
    if (
        not isinstance(profile, dict)
        or profile.get("closed") is not True
        or profile.get("arcs")
        or profile.get("circles")
    ):
        return None
    points = profile.get("points")
    if not isinstance(points, list):
        return None
    try:
        ordered = [(float(point["x"]), float(point["y"])) for point in points]
    except (KeyError, TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for point in ordered for value in point):
        return None
    if len(ordered) > 1 and ordered[0] == ordered[-1]:
        ordered.pop()
    if len(ordered) < 3 or len(ordered) > 256 or len(set(ordered)) != len(ordered):
        return None
    area_twice = sum(
        left[0] * right[1] - right[0] * left[1]
        for left, right in zip(ordered, ordered[1:] + ordered[:1], strict=True)
    )
    if math.isclose(area_twice, 0.0, abs_tol=1e-12):
        return None
    return tuple(ordered)


def _truth(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "yes", "y", "1", "through", "thru", "thru_all"}:
            return True
        if normalized in {"false", "no", "n", "0", "blind"}:
            return False
    return bool(value)


def _cut_semantics(
    step: dict[str, Any],
    *,
    depth_keys: tuple[str, ...],
    default_through: bool,
    infer_blind_from_depth: bool = True,
) -> tuple[bool, float | None] | None:
    raw_end = step.get("end_condition")
    end_condition = "" if raw_end is None else str(raw_end).strip().lower()
    depth = _step_value(step, *depth_keys)
    if end_condition in {"through", "thru", "through_all", "thru_all", "up_to_next"}:
        return True, None
    if end_condition == "blind":
        return (False, depth) if depth is not None and depth > 0 else None
    if end_condition not in {"", "unknown", "none"}:
        return None
    explicit = _truth(step.get("through") if "through" in step else step.get("thru"))
    if explicit is True:
        return True, None
    if explicit is False:
        return (False, depth) if depth is not None and depth > 0 else None
    if depth is not None and infer_blind_from_depth:
        return (False, depth) if depth > 0 else None
    return default_through, None


def _is_notch(step: dict[str, Any]) -> bool:
    labels = " ".join(
        str(step.get(name) or "") for name in ("feature_type", "type", "operation")
    ).lower()
    return "notch" in labels


def _base_start_semantics(step: dict[str, Any], plan: dict[str, Any]) -> float | None:
    envelope = plan.get("envelope") if isinstance(plan.get("envelope"), dict) else {}
    try:
        base_thickness = float(envelope["thickness"])
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(base_thickness) or base_thickness <= 0:
        return None
    placement = step.get("placement") if isinstance(step.get("placement"), dict) else {}
    surface = placement.get("z")
    if surface is None:
        for key in ("surface_z", "top_z", "base_z", "z"):
            if step.get(key) is not None:
                surface = step[key]
                break
    if surface is not None:
        try:
            if not math.isclose(float(surface), base_thickness, rel_tol=1e-10, abs_tol=1e-12):
                return None
        except (TypeError, ValueError):
            return None
    return base_thickness


def _rectangle_semantics(step: dict[str, Any]) -> tuple[float, float, float, float] | None:
    placement = step.get("placement") if isinstance(step.get("placement"), dict) else {}
    if all(key in placement for key in ("x_min", "y_min", "x_max", "y_max")):
        try:
            rectangle = (
                float(placement["x_min"]),
                float(placement["y_min"]),
                float(placement["x_max"]) - float(placement["x_min"]),
                float(placement["y_max"]) - float(placement["y_min"]),
            )
        except (TypeError, ValueError):
            return None
        return rectangle if rectangle[2] > 0 and rectangle[3] > 0 else None
    positions = feature_positions(step)
    if not positions:
        return None
    x, y = positions[0]
    width = _step_value(step, "width", "size.width", "notch.span")
    height = _step_value(step, "height", "size.height", "notch.depth")
    if width is None or height is None or width <= 0 or height <= 0:
        return None
    reference = str(placement.get("reference") or "center").lower()
    if reference not in {"lower_left", "lower-left", "bottom_left", "origin", "corner"}:
        x, y = x - width / 2, y - height / 2
    return x, y, width, height


def _boss_height(step: dict[str, Any], *, rectangular: bool) -> float | None:
    keys = (
        "boss.height",
        "boss.depth",
        "size.depth",
        "depth",
        "height",
    )
    if not rectangular:
        keys += ("size.height",)
    value = _step_value(step, *keys)
    return value if value is not None and value > 0 else None


def _semantic_literals(
    fragment: dict[str, Any],
    step: dict[str, Any],
    plan: dict[str, Any],
) -> dict[str, float] | None:
    template = str(fragment.get("template") or "")
    envelope = plan.get("envelope") if isinstance(plan.get("envelope"), dict) else {}
    points = _profile_points(step)

    if template == "profile_sketch_begin.vba.tmpl":
        return {} if points is not None else None
    if template == "profile_line.vba.tmpl":
        if points is None:
            return None
        try:
            segment_index = int(fragment["segment_index"])
            start = points[segment_index]
            end = points[(segment_index + 1) % len(points)]
        except (KeyError, TypeError, ValueError, IndexError):
            return None
        return {"x1": start[0], "y1": start[1], "x2": end[0], "y2": end[1]}
    if template == "profile_base_end.vba.tmpl":
        if points is None:
            return None
        try:
            thickness = float(envelope["thickness"])
        except (KeyError, TypeError, ValueError):
            return None
        return {"thickness": thickness} if thickness > 0 else None
    if template in {
        "profile_cut_through_end.vba.tmpl",
        "profile_cut_blind_end.vba.tmpl",
    }:
        if points is None:
            return None
        mode = _cut_semantics(
            step,
            depth_keys=("cut.depth", "size.depth", "depth"),
            default_through=True,
            infer_blind_from_depth=not _is_notch(step),
        )
        if mode is None:
            return None
        through, depth = mode
        if template == "profile_cut_through_end.vba.tmpl":
            return {} if through else None
        base_thickness = _base_start_semantics(step, plan)
        if through or depth is None or base_thickness is None:
            return None
        return {"depth": depth, "base_thickness": base_thickness}
    if template == "profile_boss_end.vba.tmpl":
        if points is None:
            return None
        boss_height = _boss_height(step, rectangular=False)
        base_thickness = _base_start_semantics(step, plan)
        if boss_height is None or base_thickness is None:
            return None
        return {"boss_height": boss_height, "base_thickness": base_thickness}

    if template == "base_rectangle.vba.tmpl":
        try:
            return {
                "x": 0.0,
                "y": 0.0,
                "width": float(envelope["width"]),
                "height": float(envelope["height"]),
                "thickness": float(envelope["thickness"]),
            }
        except (KeyError, TypeError, ValueError):
            return None

    if template in {"rectangle_cut_through.vba.tmpl", "rectangle_cut_blind.vba.tmpl"}:
        rectangle = _rectangle_semantics(step)
        mode = _cut_semantics(
            step,
            depth_keys=("cut.depth", "size.depth", "depth"),
            default_through=True,
            infer_blind_from_depth=not _is_notch(step),
        )
        if rectangle is None or mode is None:
            return None
        through, depth = mode
        if (template == "rectangle_cut_through.vba.tmpl") != through:
            return None
        expected = dict(zip(("x", "y", "width", "height"), rectangle, strict=True))
        if not through:
            base_thickness = _base_start_semantics(step, plan)
            if depth is None or base_thickness is None:
                return None
            expected.update({"depth": depth, "base_thickness": base_thickness})
        return expected

    positions = feature_positions(step)
    position_index = int(fragment.get("position_index") or 0)
    if not positions or position_index >= len(positions):
        return None
    x, y = positions[position_index]
    if template in {"circle_cut_through.vba.tmpl", "circle_cut_blind.vba.tmpl"}:
        diameter = _step_value(step, "hole.diameter", "size.diameter", "diameter")
        if diameter is None:
            return None
        expected = {"x": x, "y": y, "diameter": diameter}
        if template == "circle_cut_blind.vba.tmpl":
            depth = _step_value(step, "hole.depth", "size.depth", "depth")
            try:
                base_thickness = float(envelope["thickness"])
            except (KeyError, TypeError, ValueError):
                return None
            if depth is None:
                return None
            expected.update({"depth": depth, "base_thickness": base_thickness})
        return expected
    if template == "circle_boss.vba.tmpl":
        diameter = _step_value(step, "size.diameter", "diameter")
        height = _boss_height(step, rectangular=False)
        base_thickness = _base_start_semantics(step, plan)
        if diameter is None or diameter <= 0 or height is None or base_thickness is None:
            return None
        return {
            "x": x,
            "y": y,
            "diameter": diameter,
            "height": height,
            "base_thickness": base_thickness,
        }
    if template == "rectangle_boss.vba.tmpl":
        width = _step_value(step, "boss.width", "size.width", "width")
        profile_height = _step_value(step, "boss.profile_height", "size.height", "profile_height")
        boss_height = _boss_height(step, rectangular=True)
        base_thickness = _base_start_semantics(step, plan)
        if (
            width is None
            or width <= 0
            or profile_height is None
            or profile_height <= 0
            or boss_height is None
            or base_thickness is None
        ):
            return None
        placement = step.get("placement") if isinstance(step.get("placement"), dict) else {}
        reference = str(placement.get("reference") or "center").lower()
        if reference not in {"lower_left", "lower-left", "bottom_left", "origin", "corner"}:
            x, y = x - width / 2, y - profile_height / 2
        return {
            "x": x,
            "y": y,
            "width": width,
            "profile_height": profile_height,
            "boss_height": boss_height,
            "base_thickness": base_thickness,
        }
    if template in {"slot_cut_through.vba.tmpl", "slot_cut_blind.vba.tmpl"}:
        length = _step_value(step, "slot.length", "size.length", "length")
        width = _step_value(step, "slot.width", "size.width", "width")
        angle = _step_value(step, "slot.angle", "size.angle", "angle") or 0.0
        mode = _cut_semantics(
            step,
            depth_keys=("slot.depth", "size.depth", "depth"),
            default_through=True,
        )
        if (
            length is None
            or width is None
            or length <= 0
            or width <= 0
            or length < width
            or mode is None
        ):
            return None
        through, depth = mode
        if (template == "slot_cut_through.vba.tmpl") != through:
            return None
        angle_radians = math.radians(angle)
        dx = length * math.cos(angle_radians) / 2
        dy = length * math.sin(angle_radians) / 2
        expected = {
            "x1": x - dx,
            "y1": y - dy,
            "x2": x + dx,
            "y2": y + dy,
            "width": width,
        }
        if not through:
            base_thickness = _base_start_semantics(step, plan)
            if depth is None or base_thickness is None:
                return None
            expected.update({"depth": depth, "base_thickness": base_thickness})
        return expected
    return None


def _expected_profile_sequence(
    step: dict[str, Any], kind: str, plan: dict[str, Any]
) -> tuple[list[str], list[int]] | None:
    key_values = step.get("key_values") if isinstance(step.get("key_values"), dict) else {}
    if not isinstance(key_values.get("profile", step.get("profile")), dict):
        return None
    points = _profile_points(step)
    if points is None:
        return [], []
    if kind == "base":
        envelope = plan.get("envelope") if isinstance(plan.get("envelope"), dict) else {}
        try:
            width, height = float(envelope["width"]), float(envelope["height"])
        except (KeyError, TypeError, ValueError):
            return [], []
        xs, ys = [point[0] for point in points], [point[1] for point in points]
        if not (
            math.isclose(min(xs), 0.0, abs_tol=1e-10)
            and math.isclose(min(ys), 0.0, abs_tol=1e-10)
            and math.isclose(max(xs) - min(xs), width, abs_tol=1e-10)
            and math.isclose(max(ys) - min(ys), height, abs_tol=1e-10)
        ):
            return [], []
        end_template = "profile_base_end.vba.tmpl"
    elif kind == "rectangle_cut":
        mode = _cut_semantics(
            step,
            depth_keys=("cut.depth", "size.depth", "depth"),
            default_through=True,
            infer_blind_from_depth=not _is_notch(step),
        )
        if mode is None:
            return [], []
        end_template = (
            "profile_cut_through_end.vba.tmpl" if mode[0] else "profile_cut_blind_end.vba.tmpl"
        )
    elif kind == "boss":
        if (
            _boss_height(step, rectangular=False) is None
            or _base_start_semantics(step, plan) is None
        ):
            return [], []
        end_template = "profile_boss_end.vba.tmpl"
    else:
        return [], []
    return (
        ["profile_sketch_begin.vba.tmpl"]
        + ["profile_line.vba.tmpl"] * len(points)
        + [end_template],
        list(range(len(points))),
    )


def echo_check(
    macro_dir: Path,
    manifest: dict[str, Any] | Path,
    report_path: Path | None = None,
    *,
    build_plan: dict[str, Any] | Path | None = None,
    enforce: bool = True,
) -> dict[str, Any]:
    if isinstance(manifest, Path):
        manifest = read_json(manifest, {})
    if isinstance(build_plan, Path):
        build_plan = read_json(build_plan, {})
    plan = _plain(build_plan) if build_plan is not None else None
    raw_plan_steps = _plan_steps(plan) if isinstance(plan, dict) else []
    plan_steps = {
        str(item.get("feature_id") or item.get("id")): item
        for item in raw_plan_steps
        if is_buildable_step(item)
    }
    excluded_plan_ids = {
        str(item.get("feature_id") or item.get("id"))
        for item in raw_plan_steps
        if not is_buildable_step(item)
    }
    issues: list[dict[str, Any]] = []
    expected_global: set[tuple[str, str, str]] = set()
    observed_global: list[tuple[str, str, str, str]] = []
    files_checked = 0
    manifest_names: list[str] = []

    for file_record in manifest.get("files", []):
        name = str(file_record.get("name") or "")
        if Path(name).name != name or not name.lower().endswith(".vba"):
            issues.append({"severity": "error", "code": "invalid_manifest_file", "file": name})
            continue
        manifest_names.append(name)
        path = macro_dir / name
        role = file_record.get("role")
        if role not in {"deterministic_feature", "deterministic_support"}:
            issues.append({"severity": "error", "code": "invalid_manifest_role", "file": name})
        elif role == "deterministic_support" and (
            name not in SUPPORT_FILE_NAMES or file_record.get("feature_id") is not None
        ):
            issues.append(
                {"severity": "error", "code": "invalid_support_file_record", "file": name}
            )
        elif role == "deterministic_feature" and not file_record.get("feature_id"):
            issues.append(
                {"severity": "error", "code": "missing_feature_file_identity", "file": name}
            )
        if not path.is_file():
            issues.append({"severity": "error", "code": "missing_file", "file": path.name})
            continue
        files_checked += 1
        text = path.read_text(encoding="utf-8")
        canonical_hash = file_record.get("canonical_sha256")
        if not isinstance(canonical_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", canonical_hash):
            issues.append(
                {"severity": "error", "code": "missing_canonical_hash", "file": path.name}
            )
        elif _sha256(text) != canonical_hash:
            issues.append(
                {
                    "severity": "error",
                    "code": "canonical_hash_mismatch",
                    "file": path.name,
                }
            )

        if role == "deterministic_feature":
            canonical_module = _canonical_feature_module(file_record)
            if text != canonical_module:
                issues.append(
                    {
                        "severity": "error",
                        "code": "noncanonical_feature_module",
                        "file": path.name,
                    }
                )
        source_id = str(file_record.get("source_feature_id") or file_record.get("feature_id") or "")
        source_step = plan_steps.get(source_id) if plan_steps else None
        for fragment in file_record.get("fragments", []):
            exact = fragment.get("text", "")
            canonical_fragment = _canonical_fragment(fragment)
            if canonical_fragment is None or exact != canonical_fragment:
                issues.append(
                    {
                        "severity": "error",
                        "code": "fragment_not_from_trusted_template",
                        "file": path.name,
                        "fragment_id": fragment.get("id"),
                    }
                )
            count = text.count(exact)
            if count != 1:
                issues.append(
                    {
                        "severity": "error",
                        "code": "fragment_not_exactly_once",
                        "file": path.name,
                        "fragment_id": fragment.get("id"),
                        "count": count,
                    }
                )
            fid = str(fragment.get("feature_id", ""))
            for field, value in fragment.get("literals", {}).items():
                expected_global.add((fid, str(field), str(value)))
            if plan_steps:
                fragment_source_id = str(fragment.get("source_feature_id") or source_id)
                fragment_source_step = plan_steps.get(fragment_source_id)
                semantic = (
                    _semantic_literals(fragment, fragment_source_step, plan)
                    if fragment_source_step is not None and isinstance(plan, dict)
                    else None
                )
                if semantic is None:
                    issues.append(
                        {
                            "severity": "error",
                            "code": "build_plan_source_unavailable",
                            "file": path.name,
                            "fragment_id": fragment.get("id"),
                        }
                    )
                else:
                    fragment_literals = fragment.get("literals", {})
                    if set(fragment_literals) != set(semantic):
                        issues.append(
                            {
                                "severity": "error",
                                "code": "build_plan_literal_fields_mismatch",
                                "file": path.name,
                                "fragment_id": fragment.get("id"),
                            }
                        )
                    for field, expected_value in semantic.items():
                        if field not in fragment_literals or not _same_number(
                            fragment_literals[field], expected_value
                        ):
                            issues.append(
                                {
                                    "severity": "error",
                                    "code": "build_plan_value_mismatch",
                                    "file": path.name,
                                    "fragment_id": fragment.get("id"),
                                    "field": field,
                                    "expected": expected_value,
                                    "actual": fragment_literals.get(field),
                                }
                            )
        if source_step is not None and isinstance(plan, dict):
            expected_profile = _expected_profile_sequence(
                source_step, str(file_record.get("kind") or ""), plan
            )
            if expected_profile is not None:
                expected_templates, expected_indices = expected_profile
                actual_templates = [
                    str(fragment.get("template") or "")
                    for fragment in file_record.get("fragments", [])
                ]
                actual_indices = [
                    fragment.get("segment_index")
                    for fragment in file_record.get("fragments", [])
                    if fragment.get("template") == "profile_line.vba.tmpl"
                ]
                if actual_templates != expected_templates or actual_indices != expected_indices:
                    issues.append(
                        {
                            "severity": "error",
                            "code": "profile_fragment_sequence_mismatch",
                            "file": path.name,
                        }
                    )
        expected_markers = {
            (edge, str(fragment.get("id") or ""))
            for fragment in file_record.get("fragments", [])
            for edge in ("BEGIN", "END")
        }
        observed_markers: list[tuple[str, str]] = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            match = LITERAL_RE.match(line)
            if match:
                observed_global.append(
                    (
                        match.group("fid"),
                        match.group("field"),
                        match.group("value"),
                        f"{path.name}:{line_number}",
                    )
                )
            marker = FRAGMENT_MARKER_RE.match(line)
            if marker:
                observed_markers.append((marker.group("edge"), marker.group("fragment_id")))
        if sorted(observed_markers) != sorted(expected_markers):
            issues.append(
                {
                    "severity": "error",
                    "code": "fragment_marker_set_mismatch",
                    "file": path.name,
                }
            )

    if len(manifest_names) != len(set(manifest_names)):
        issues.append({"severity": "error", "code": "duplicate_manifest_file"})
    if plan_steps:
        recorded_sources = [
            str(item.get("source_feature_id") or item.get("feature_id") or "")
            for item in manifest.get("files", [])
            if item.get("role") == "deterministic_feature"
        ]
        if len(recorded_sources) != len(set(recorded_sources)):
            issues.append({"severity": "error", "code": "duplicate_feature_file_record"})
        for source_id in sorted(set(plan_steps) - set(recorded_sources)):
            issues.append(
                {
                    "severity": "error",
                    "code": "missing_feature_file_record",
                    "feature_id": source_id,
                }
            )
    recorded_excluded_ids = {
        str(item.get("source_feature_id") or item.get("feature_id") or "")
        for item in manifest.get("excluded_steps", [])
        if isinstance(item, dict) and item.get("status") == "SKIPPED"
    }
    if recorded_excluded_ids != excluded_plan_ids:
        issues.append(
            {
                "severity": "error",
                "code": "excluded_step_manifest_mismatch",
                "expected": sorted(excluded_plan_ids),
                "observed": sorted(recorded_excluded_ids),
            }
        )
    recorded_support = {
        str(item.get("name") or "")
        for item in manifest.get("files", [])
        if item.get("role") == "deterministic_support"
    }
    for name in sorted(SUPPORT_FILE_NAMES - recorded_support):
        issues.append({"severity": "error", "code": "missing_support_file_record", "file": name})
    actual_vba = {path.name for path in macro_dir.glob("*.vba")}
    unmanifested = sorted(actual_vba - set(manifest_names))
    for name in unmanifested:
        issues.append({"severity": "error", "code": "unmanifested_vba_file", "file": name})

    unmatched_observed = list(observed_global)
    for expected in sorted(expected_global):
        match_index = next(
            (
                index
                for index, observed in enumerate(unmatched_observed)
                if observed[0] == expected[0]
                and observed[1] == expected[1]
                and _same_number(observed[2], expected[2])
            ),
            None,
        )
        if match_index is None:
            issues.append(
                {
                    "severity": "error",
                    "code": "missing_or_cross_contaminated_literal",
                    "feature_id": expected[0],
                    "field": expected[1],
                    "expected": expected[2],
                }
            )
        else:
            unmatched_observed.pop(match_index)
    for fid, field, value, location in unmatched_observed:
        issues.append(
            {
                "severity": "error",
                "code": "orphan_or_duplicate_literal",
                "feature_id": fid,
                "field": field,
                "value": value,
                "location": location,
            }
        )

    report = {
        "status": "pass" if not issues else "failed",
        "files_checked": files_checked,
        "expected_literal_count": len(expected_global),
        "observed_literal_count": len(observed_global),
        "error_count": len(issues),
        "issues": issues,
    }
    if report_path is not None:
        atomic_write_json(report_path, report)
    if enforce and issues:
        raise MacroEchoError(report)
    return report
