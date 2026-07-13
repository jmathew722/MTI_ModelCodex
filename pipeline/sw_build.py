"""Isolated Windows/SOLIDWORKS COM execution for stage S6.

Nothing COM-related is imported at module import time.  Non-Windows hosts,
missing pywin32/SOLIDWORKS installations, and source-only ``.vba`` packages all
produce an explicit manual state rather than an opaque exception.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import platform
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .coordinates import INCH_TO_METERS, inches_to_meters_at_vba_boundary

# Compatibility name for callers; the value and conversion implementation live
# in coordinates.py so there remains exactly one model-unit boundary.
INCH_TO_METER = INCH_TO_METERS

CAD_PROVENANCE_FILENAME = "cad_artifact_provenance.json"
STALE_CAD_DIRECTORY = "_stale_cad_artifacts"


class SolidWorksBuildError(RuntimeError):
    """A user-visible failure after SOLIDWORKS automation began."""


@dataclass(frozen=True, slots=True)
class SolidWorksSettings:
    visible: bool = False
    macro_project: Path | None = None
    macro_module: str = "RUN_ALL"
    macro_procedure: str = "main"
    macro_options: int = 1  # swRunMacroUnloadAfterRun
    close_solidworks_when_done: bool = True
    overwrite_outputs: bool = True

    @classmethod
    def from_any(cls, value: Any = None, **overrides: Any) -> SolidWorksSettings:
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
        if data.get("macro_project"):
            data["macro_project"] = Path(data["macro_project"])
        allowed = set(cls.__dataclass_fields__)
        return cls(**{key: item for key, item in data.items() if key in allowed})


@dataclass(frozen=True, slots=True)
class SolidWorksBuildResult:
    status: str
    part_id: str
    automated: bool
    sldprt_path: Path | None
    stl_path: Path | None
    macro_result_path: Path
    model_check_path: Path
    feature_results: tuple[dict[str, Any], ...] = ()
    measurements: Mapping[str, Any] | None = None
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    manual_instructions: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status in {"passed", "completed_external"}

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        for key in ("sldprt_path", "stl_path", "macro_result_path", "model_check_path"):
            result[key] = str(result[key]) if result[key] else None
        return result


def inches_to_meters(value: float) -> float:
    """The single unit conversion used at the SOLIDWORKS API boundary."""

    return inches_to_meters_at_vba_boundary(value)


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
            raise SolidWorksBuildError(f"Could not load build plan {path}: {exc}") from exc
    return _plain(value), None


def _safe_part_id(value: Any) -> str:
    raw = str(value or "part")
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip(" ._-")
    normalized = re.sub(r"\.{2,}", ".", normalized)[:80].rstrip(" .")
    return normalized if normalized not in {"", ".", ".."} else "part"


def _part_id(plan: Any, plan_path: Path | None) -> str:
    if isinstance(plan, Mapping):
        for key in ("part_id", "part_name", "name"):
            if plan.get(key):
                return _safe_part_id(plan[key])
    if plan_path:
        stem = re.sub(r"_build_plan$", "", plan_path.stem, flags=re.IGNORECASE)
        return _safe_part_id(stem)
    return "part"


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


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text.rstrip() + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _provenance_context(value: Mapping[str, Any] | None) -> dict[str, Any]:
    context = dict(value or {})
    missing = [
        key
        for key in ("run_id", "input_hash", "build_plan_hash")
        if not str(context.get(key) or "").strip()
    ]
    if missing:
        raise SolidWorksBuildError("CAD provenance context is missing: " + ", ".join(missing))
    normalized = {
        "run_id": str(context["run_id"]),
        "input_hash": str(context["input_hash"]),
        "build_plan_hash": str(context["build_plan_hash"]),
    }
    if context.get("artifact_epoch_ns") is not None:
        try:
            normalized["artifact_epoch_ns"] = int(context["artifact_epoch_ns"])
        except (TypeError, ValueError) as exc:
            raise SolidWorksBuildError("artifact_epoch_ns must be an integer") from exc
    return normalized


def _artifact_record(
    output_dir: Path,
    path: str | os.PathLike[str] | Path,
    *,
    expected_suffix: str,
    not_before_ns: int | None = None,
) -> dict[str, Any]:
    output = output_dir.expanduser().resolve()
    candidate = Path(path).expanduser().resolve()
    try:
        relative = candidate.relative_to(output)
    except ValueError as exc:
        raise SolidWorksBuildError("CAD artifact is outside the active part output folder") from exc
    if candidate.parent != output or candidate.suffix.casefold() != expected_suffix.casefold():
        raise SolidWorksBuildError(
            f"Expected a root-level {expected_suffix} CAD artifact, got {relative.as_posix()}"
        )
    if not candidate.is_file() or candidate.stat().st_size <= 0:
        raise SolidWorksBuildError(f"CAD artifact is missing or empty: {candidate.name}")
    if not_before_ns is not None and candidate.stat().st_mtime_ns < not_before_ns:
        raise SolidWorksBuildError(
            f"CAD artifact predates the active run boundary: {candidate.name}"
        )
    return {
        "path": relative.as_posix(),
        "sha256": _file_sha256(candidate),
        "size_bytes": candidate.stat().st_size,
    }


def bind_cad_artifact_provenance(
    output_dir: str | os.PathLike[str],
    *,
    context: Mapping[str, Any],
    sldprt_path: str | os.PathLike[str] | Path,
    stl_path: str | os.PathLike[str] | Path,
    source: str,
    require_fresh: bool = False,
) -> dict[str, Any]:
    """Bind a CAD pair to one run/input/plan identity without blessing geometry."""

    output = Path(output_dir).expanduser().resolve()
    normalized = _provenance_context(context)
    boundary = normalized.get("artifact_epoch_ns") if require_fresh else None
    if require_fresh and boundary is None:
        raise SolidWorksBuildError(
            "External CAD artifacts require an active-run artifact_epoch_ns boundary"
        )
    part_record = _artifact_record(
        output, sldprt_path, expected_suffix=".sldprt", not_before_ns=boundary
    )
    stl_record = _artifact_record(output, stl_path, expected_suffix=".stl", not_before_ns=boundary)
    payload: dict[str, Any] = {
        "schema_version": 1,
        **normalized,
        "bound_at": datetime.now(UTC).isoformat(),
        "source": str(source),
        "artifacts": {"sldprt": part_record, "stl": stl_record},
        "final_stl": {
            **stl_record,
            "verified": False,
            "verification_status": "pending",
        },
    }
    existing = _read_mapping(output / CAD_PROVENANCE_FILENAME)
    if existing is not None and all(
        existing.get(key) == normalized[key] for key in ("run_id", "input_hash", "build_plan_hash")
    ):
        prevalidation = existing.get("prevalidation_stl")
        if isinstance(prevalidation, Mapping):
            payload["prevalidation_stl"] = dict(prevalidation)
    _atomic_json(output / CAD_PROVENANCE_FILENAME, payload)
    return payload


def bind_prevalidation_artifact_provenance(
    output_dir: str | os.PathLike[str],
    *,
    context: Mapping[str, Any],
    stl_path: str | os.PathLike[str] | Path,
) -> dict[str, Any]:
    """Bind the successful S5 preview as current but explicitly provisional."""

    output = Path(output_dir).expanduser().resolve()
    normalized = _provenance_context(context)
    record = _artifact_record(output, stl_path, expected_suffix=".stl")
    payload = {
        "schema_version": 1,
        **normalized,
        "bound_at": datetime.now(UTC).isoformat(),
        "source": "cadquery_prevalidation",
        "prevalidation_stl": {
            **record,
            "provisional": True,
            "verification_status": "s5_passed",
        },
    }
    _atomic_json(output / CAD_PROVENANCE_FILENAME, payload)
    return payload


def current_cad_artifact(
    output_dir: str | os.PathLike[str],
    *,
    context: Mapping[str, Any],
    kind: str,
    require_verified: bool = False,
) -> Path | None:
    """Return a file only when its context and content hash still match."""

    output = Path(output_dir).expanduser().resolve()
    try:
        normalized = _provenance_context(context)
    except SolidWorksBuildError:
        return None
    payload = _read_mapping(output / CAD_PROVENANCE_FILENAME)
    if payload is None or any(payload.get(key) != normalized[key] for key in normalized):
        return None
    records = payload.get("artifacts")
    record = records.get(kind) if isinstance(records, Mapping) else None
    if not isinstance(record, Mapping):
        return None
    if kind == "stl" and require_verified:
        final = payload.get("final_stl")
        if not isinstance(final, Mapping) or final.get("verified") is not True:
            return None
        if str(final.get("verification_status") or "").casefold() != "passed":
            return None
        record = final
    raw_path = record.get("path")
    if not isinstance(raw_path, str):
        return None
    candidate = (output / raw_path).resolve()
    try:
        candidate.relative_to(output)
    except ValueError:
        return None
    if candidate.parent != output or not candidate.is_file():
        return None
    try:
        if _file_sha256(candidate) != str(record.get("sha256") or ""):
            return None
    except OSError:
        return None
    return candidate


def mark_cad_artifact_verification(
    output_dir: str | os.PathLike[str],
    *,
    context: Mapping[str, Any],
    status: str,
    verification_report: str | os.PathLike[str] | Path | None = None,
) -> dict[str, Any] | None:
    """Promote the current final STL only after successful S7 verification."""

    output = Path(output_dir).expanduser().resolve()
    stl = current_cad_artifact(output, context=context, kind="stl")
    payload = _read_mapping(output / CAD_PROVENANCE_FILENAME)
    if stl is None or payload is None:
        return None
    updated = dict(payload)
    final = dict(updated.get("final_stl") or {})
    normalized_status = str(status).strip().casefold()
    final["verified"] = normalized_status == "passed"
    final["verification_status"] = normalized_status or "unknown"
    final["verified_at"] = datetime.now(UTC).isoformat()
    if verification_report is not None:
        report = Path(verification_report).expanduser().resolve()
        try:
            relative = report.relative_to(output)
        except ValueError:
            relative = None
        if relative is not None and report.is_file():
            final["verification_report"] = relative.as_posix()
            final["verification_report_sha256"] = _file_sha256(report)
    updated["final_stl"] = final
    _atomic_json(output / CAD_PROVENANCE_FILENAME, updated)
    return updated


def retire_prior_cad_artifacts(output_dir: str | os.PathLike[str], run_id: str) -> dict[str, Any]:
    """Preserve prior root CAD outputs under a run-labeled stale archive."""

    output = Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    provenance_path = output / CAD_PROVENANCE_FILENAME
    candidates = [
        item
        for item in output.iterdir()
        if item.is_file() and item.suffix.casefold() in {".sldprt", ".stl"}
    ]
    if provenance_path.is_file():
        candidates.append(provenance_path)
    if not candidates:
        return {"run_id": str(run_id), "retired": [], "archive": None}

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    safe_run = _safe_part_id(run_id)[:24]
    archive = output / STALE_CAD_DIRECTORY / f"{stamp}_{safe_run}"
    archive.mkdir(parents=True, exist_ok=False)
    retired: list[dict[str, Any]] = []
    for source in sorted(set(candidates), key=lambda item: item.name.casefold()):
        target = archive / source.name
        counter = 2
        while target.exists():
            target = archive / f"{source.stem}_{counter}{source.suffix}"
            counter += 1
        record: dict[str, Any] = {
            "original": source.name,
            "archived": target.relative_to(output).as_posix(),
            "size_bytes": source.stat().st_size,
        }
        if not source.is_symlink():
            record["sha256"] = _file_sha256(source)
        os.replace(source, target)
        retired.append(record)
    manifest = {
        "run_id": str(run_id),
        "retired_at": datetime.now(UTC).isoformat(),
        "archive": archive.relative_to(output).as_posix(),
        "retired": retired,
    }
    _atomic_json(archive / "retirement_manifest.json", manifest)
    return manifest


def _read_mapping(value: Any) -> Mapping[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, Mapping):
        return value
    if isinstance(value, (str, os.PathLike)):
        path = Path(value)
        if not path.is_file():
            return None
        try:
            with path.open("r", encoding="utf-8-sig") as stream:
                loaded = json.load(stream)
            return loaded if isinstance(loaded, Mapping) else None
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _prevalidation_allows_build(prevalidation: Any) -> tuple[bool, str | None]:
    report = _read_mapping(prevalidation)
    if report is None:
        return True, None
    allowed = report.get("can_continue_to_s6")
    if allowed is False:
        errors = report.get("errors") or []
        detail = "; ".join(str(item) for item in errors) or "S5 did not authorize S6"
        return False, detail
    return True, None


def _expected_feature_ids(plan: Any) -> list[str]:
    if not isinstance(plan, Mapping):
        return []
    raw = None
    for key in ("steps", "build_steps", "build_order", "operations", "features"):
        if isinstance(plan.get(key), list):
            raw = plan[key]
            break
    if raw is None:
        return []
    result: list[str] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        feature_id = item.get("feature_id") or item.get("id") or item.get("fid")
        if feature_id:
            result.append(str(feature_id))
    return result


def _manual_instructions(part_id: str, macros_dir: Path, output_dir: Path) -> str:
    return (
        f"Automatic SOLIDWORKS build is unavailable. In SOLIDWORKS on Windows, create a VBA "
        f"macro project (.swp), import the numbered .vba modules from {macros_dir}, and run "
        f"RUN_ALL.main. Save the part as {part_id}.SLDPRT and export {part_id}.STL into "
        f"{output_dir}. The pipeline will discover those files on the next run. Plain .vba "
        "source cannot be passed directly to ISldWorks.RunMacro2; a .swp project or compiled "
        ".NET macro is required for unattended COM execution."
    )


def _write_state(
    result_path: Path,
    model_check_path: Path,
    *,
    status: str,
    part_id: str,
    automated: bool,
    feature_results: Sequence[Mapping[str, Any]],
    errors: Sequence[str],
    warnings: Sequence[str],
    measurements: Mapping[str, Any] | None,
    sldprt_path: Path | None,
    stl_path: Path | None,
    manual_instructions: str | None,
) -> None:
    _atomic_json(
        result_path,
        {
            "stage": "S6",
            "status": status,
            "part_id": part_id,
            "automated": automated,
            "sldprt_path": str(sldprt_path) if sldprt_path else None,
            "stl_path": str(stl_path) if stl_path else None,
            "feature_results": list(feature_results),
            "measurements": measurements,
            "errors": list(errors),
            "warnings": list(warnings),
            "manual_instructions": manual_instructions,
        },
    )
    lines = [
        "DRAW2PART SOLIDWORKS MODEL CHECK",
        f"PART: {part_id}",
        f"STATUS: {status.upper()}",
        f"AUTOMATED: {'YES' if automated else 'NO'}",
        "",
    ]
    if measurements:
        lines.extend(("MEASUREMENTS", json.dumps(measurements, indent=2, sort_keys=True), ""))
    if feature_results:
        lines.append("FEATURE OUTCOMES")
        lines.extend(
            f"- {item.get('feature_id', '(unknown)')}: {item.get('status', 'UNVERIFIED')}"
            for item in feature_results
        )
        lines.append("")
    if errors:
        lines.append("ERRORS")
        lines.extend(f"- {item}" for item in errors)
        lines.append("")
    if warnings:
        lines.append("WARNINGS")
        lines.extend(f"- {item}" for item in warnings)
        lines.append("")
    if manual_instructions:
        lines.extend(("MANUAL BUILD", manual_instructions, ""))
    _atomic_text(model_check_path, "\n".join(lines))


def _discover_existing(output_dir: Path, part_id: str) -> tuple[Path | None, Path | None]:
    sldprt = output_dir / f"{part_id}.SLDPRT"
    stl = output_dir / f"{part_id}.STL"
    if not sldprt.is_file():
        sldprt = next(
            (
                item
                for item in output_dir.glob("*")
                if item.is_file() and item.suffix.lower() == ".sldprt"
            ),
            None,
        )
    if not stl.is_file():
        stl = next(
            (
                item
                for item in output_dir.glob("*")
                if item.is_file()
                and item.suffix.lower() == ".stl"
                and item.name.lower() != "prevalidation.stl"
            ),
            None,
        )
    return sldprt if sldprt and sldprt.is_file() else None, stl if stl and stl.is_file() else None


def _macro_project(settings: SolidWorksSettings, macros_dir: Path) -> Path | None:
    if settings.macro_project:
        path = settings.macro_project.expanduser().resolve()
        return path if path.is_file() else None
    candidates = [macros_dir / "RUN_ALL.swp", macros_dir / "RUN_ALL.dll"]
    return next((item.resolve() for item in candidates if item.is_file()), None)


def _run_macro(
    sw_app: Any,
    project: Path,
    settings: SolidWorksSettings,
    win32_client: Any = None,
    pythoncom: Any = None,
) -> tuple[bool, int]:
    module = "" if project.suffix.lower() == ".dll" else settings.macro_module
    procedure = "Main" if project.suffix.lower() == ".dll" else settings.macro_procedure
    error_code = 0
    if win32_client is not None and pythoncom is not None and hasattr(win32_client, "VARIANT"):
        try:
            error_variant = win32_client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
            outcome = sw_app.RunMacro2(
                str(project), module, procedure, settings.macro_options, error_variant
            )
            return bool(outcome), int(error_variant.value)
        except Exception:
            pass
    outcome = sw_app.RunMacro2(str(project), module, procedure, settings.macro_options, error_code)
    if isinstance(outcome, tuple):
        success = bool(outcome[0])
        if len(outcome) > 1:
            try:
                error_code = int(outcome[-1])
            except (TypeError, ValueError):
                pass
        return success, error_code
    return bool(outcome), error_code


def _save_model(model: Any, target: Path) -> bool:
    target.parent.mkdir(parents=True, exist_ok=True)
    save_as3 = getattr(model, "SaveAs3", None)
    if callable(save_as3):
        try:
            return bool(save_as3(str(target), 0, 2))
        except Exception:
            pass
    extension = getattr(model, "Extension", None)
    save_as = getattr(extension, "SaveAs", None) if extension is not None else None
    if callable(save_as):
        try:
            outcome = save_as(str(target), 0, 1, None, 0, 0)
            return bool(outcome[0] if isinstance(outcome, tuple) else outcome)
        except Exception:
            pass
    return target.is_file() and target.stat().st_size > 0


def _feature_tree(model: Any, *, limit: int = 10000) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    try:
        feature = model.FirstFeature()
        while feature is not None and len(result) < limit:
            name = str(getattr(feature, "Name", ""))
            try:
                type_name = str(feature.GetTypeName2())
            except Exception:
                type_name = ""
            result.append({"name": name, "type": type_name})
            feature = feature.GetNextFeature()
    except Exception:
        pass
    return result


def _model_measurements(model: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "units": {"length": "meters", "volume": "cubic_meters", "mass": "kilograms"}
    }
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
        mass_property = model.Extension.CreateMassProperty()
        if mass_property is not None:
            result["volume"] = float(mass_property.Volume)
            result["mass"] = float(mass_property.Mass)
            center = list(mass_property.CenterOfMass)
            result["center_of_mass"] = [float(item) for item in center[:3]]
    except Exception as exc:
        result["mass_property_error"] = str(exc)
    try:
        bodies = model.GetBodies2(0, True)  # swSolidBody
        result["solid_body_count"] = len(bodies) if bodies is not None else 0
    except Exception as exc:
        result["solid_body_count_error"] = str(exc)
    return result


def _feature_outcomes(
    expected_ids: Sequence[str], tree: Sequence[Mapping[str, str]]
) -> list[dict[str, Any]]:
    names = {str(item.get("name", "")).casefold() for item in tree}
    outcomes: list[dict[str, Any]] = []
    for feature_id in expected_ids:
        normalized = feature_id.casefold()
        matched = next(
            (
                name
                for name in names
                if name == normalized
                or name.startswith(normalized + "_")
                or name.startswith(normalized + "-")
            ),
            None,
        )
        outcomes.append(
            {
                "feature_id": feature_id,
                "status": "PASS" if matched else "FAIL",
                "solidworks_feature_name": matched,
                "message": "deterministic feature name found"
                if matched
                else "expected renamed feature not found in feature tree",
            }
        )
    return outcomes


def run_solidworks_build(
    build_plan: Any,
    macros_dir: str | os.PathLike[str],
    output_dir: str | os.PathLike[str] | None = None,
    *,
    settings: SolidWorksSettings | Mapping[str, Any] | Any = None,
    prevalidation: Any = None,
    provenance: Mapping[str, Any] | None = None,
    platform_name: str | None = None,
    com_factory: Callable[[str], Any] | None = None,
) -> SolidWorksBuildResult:
    plan, plan_path = _load_jsonish(build_plan)
    part_id = _part_id(plan, plan_path)
    macro_root = Path(macros_dir).expanduser().resolve()
    output = (
        Path(output_dir).expanduser().resolve()
        if output_dir
        else (plan_path.parent if plan_path else None)
    )
    if output is None:
        raise SolidWorksBuildError("output_dir is required when build_plan is not a file path")
    output.mkdir(parents=True, exist_ok=True)
    macro_root.mkdir(parents=True, exist_ok=True)
    result_path = macro_root / "logs" / "macro_result.json"
    model_check_path = output / f"{part_id}_model_check.txt"
    config = SolidWorksSettings.from_any(settings)
    expected_ids = _expected_feature_ids(plan)

    existing_part, existing_stl = _discover_existing(output, part_id)
    if existing_part or existing_stl:
        if existing_part and existing_stl and provenance is not None:
            try:
                bind_cad_artifact_provenance(
                    output,
                    context=provenance,
                    sldprt_path=existing_part,
                    stl_path=existing_stl,
                    source="external_manual",
                    require_fresh=True,
                )
            except SolidWorksBuildError:
                pass
            else:
                warnings = (
                    "Detected fresh external/manual SOLIDWORKS artifacts and bound them to the active run; S7 verification is still required.",
                )
                outcomes = tuple(
                    {"feature_id": item, "status": "UNVERIFIED", "message": "verify in S7"}
                    for item in expected_ids
                )
                _write_state(
                    result_path,
                    model_check_path,
                    status="completed_external",
                    part_id=part_id,
                    automated=False,
                    feature_results=outcomes,
                    errors=(),
                    warnings=warnings,
                    measurements=None,
                    sldprt_path=existing_part,
                    stl_path=existing_stl,
                    manual_instructions=None,
                )
                return SolidWorksBuildResult(
                    "completed_external",
                    part_id,
                    False,
                    existing_part,
                    existing_stl,
                    result_path,
                    model_check_path,
                    outcomes,
                    None,
                    (),
                    warnings,
                    None,
                )

        instructions = _manual_instructions(part_id, macro_root, output)
        warnings = (
            "Existing SOLIDWORKS artifacts are not proven current for this run/input/build plan; they were preserved and automatic overwrite was refused.",
        )
        _write_state(
            result_path,
            model_check_path,
            status="manual_required",
            part_id=part_id,
            automated=False,
            feature_results=(),
            errors=(),
            warnings=warnings,
            measurements=None,
            sldprt_path=None,
            stl_path=None,
            manual_instructions=instructions,
        )
        return SolidWorksBuildResult(
            "manual_required",
            part_id,
            False,
            None,
            None,
            result_path,
            model_check_path,
            (),
            None,
            (),
            warnings,
            instructions,
        )

    allowed, block_reason = _prevalidation_allows_build(prevalidation)
    if not allowed:
        errors = (f"S6 aborted because S5 failed: {block_reason}",)
        _write_state(
            result_path,
            model_check_path,
            status="blocked_prevalidation",
            part_id=part_id,
            automated=False,
            feature_results=(),
            errors=errors,
            warnings=(),
            measurements=None,
            sldprt_path=None,
            stl_path=None,
            manual_instructions=None,
        )
        return SolidWorksBuildResult(
            "blocked_prevalidation",
            part_id,
            False,
            None,
            None,
            result_path,
            model_check_path,
            (),
            None,
            errors,
            (),
            None,
        )

    instructions = _manual_instructions(part_id, macro_root, output)
    current_platform = platform_name or platform.system()
    if current_platform != "Windows":
        warnings = (f"SOLIDWORKS COM is Windows-only; current platform is {current_platform}.",)
        _write_state(
            result_path,
            model_check_path,
            status="manual_required",
            part_id=part_id,
            automated=False,
            feature_results=(),
            errors=(),
            warnings=warnings,
            measurements=None,
            sldprt_path=None,
            stl_path=None,
            manual_instructions=instructions,
        )
        return SolidWorksBuildResult(
            "manual_required",
            part_id,
            False,
            None,
            None,
            result_path,
            model_check_path,
            (),
            None,
            (),
            warnings,
            instructions,
        )

    project = _macro_project(config, macro_root)
    if project is None:
        warnings = (
            "No RUN_ALL.swp/RUN_ALL.dll macro project was found; source-only VBA requires manual import.",
        )
        _write_state(
            result_path,
            model_check_path,
            status="manual_required",
            part_id=part_id,
            automated=False,
            feature_results=(),
            errors=(),
            warnings=warnings,
            measurements=None,
            sldprt_path=None,
            stl_path=None,
            manual_instructions=instructions,
        )
        return SolidWorksBuildResult(
            "manual_required",
            part_id,
            False,
            None,
            None,
            result_path,
            model_check_path,
            (),
            None,
            (),
            warnings,
            instructions,
        )

    pythoncom = win32_client = None
    initialized_com = False
    owns_app = False
    sw_app = None
    try:
        if com_factory is None:
            try:
                pythoncom = importlib.import_module("pythoncom")
                win32_client = importlib.import_module("win32com.client")
            except (ImportError, ModuleNotFoundError) as exc:
                warnings = (f"pywin32 is unavailable: {exc}",)
                _write_state(
                    result_path,
                    model_check_path,
                    status="manual_required",
                    part_id=part_id,
                    automated=False,
                    feature_results=(),
                    errors=(),
                    warnings=warnings,
                    measurements=None,
                    sldprt_path=None,
                    stl_path=None,
                    manual_instructions=instructions,
                )
                return SolidWorksBuildResult(
                    "manual_required",
                    part_id,
                    False,
                    None,
                    None,
                    result_path,
                    model_check_path,
                    (),
                    None,
                    (),
                    warnings,
                    instructions,
                )
            pythoncom.CoInitialize()
            initialized_com = True
            com_factory = win32_client.DispatchEx
        try:
            sw_app = com_factory("SldWorks.Application")
            owns_app = True
        except Exception as exc:
            warnings = (f"Could not start SOLIDWORKS COM server: {exc}",)
            _write_state(
                result_path,
                model_check_path,
                status="manual_required",
                part_id=part_id,
                automated=False,
                feature_results=(),
                errors=(),
                warnings=warnings,
                measurements=None,
                sldprt_path=None,
                stl_path=None,
                manual_instructions=instructions,
            )
            return SolidWorksBuildResult(
                "manual_required",
                part_id,
                False,
                None,
                None,
                result_path,
                model_check_path,
                (),
                None,
                (),
                warnings,
                instructions,
            )
        sw_app.Visible = bool(config.visible)
        try:
            sw_app.CommandInProgress = True
        except Exception:
            pass
        success, macro_error = _run_macro(sw_app, project, config, win32_client, pythoncom)
        if not success:
            raise SolidWorksBuildError(
                f"ISldWorks.RunMacro2 returned false (swRunMacroError={macro_error})"
            )
        model = getattr(sw_app, "ActiveDoc", None)
        if model is None:
            raise SolidWorksBuildError("Macro completed but SOLIDWORKS has no active part document")
        try:
            model.ForceRebuild3(False)
        except Exception:
            pass
        target_part = output / f"{part_id}.SLDPRT"
        target_stl = output / f"{part_id}.STL"
        if not _save_model(model, target_part):
            raise SolidWorksBuildError(f"Could not save SOLIDWORKS part to {target_part}")
        if not _save_model(model, target_stl):
            raise SolidWorksBuildError(f"Could not export SOLIDWORKS STL to {target_stl}")
        tree = _feature_tree(model)
        outcomes = _feature_outcomes(expected_ids, tree)
        measurements = _model_measurements(model)
        errors = tuple(
            f"{item['feature_id']}: {item['message']}"
            for item in outcomes
            if item["status"] == "FAIL"
        )
        if measurements.get("solid_body_count") not in {None, 1}:
            errors += (f"Expected one solid body; found {measurements['solid_body_count']}",)
        status = "failed" if errors else "passed"
        if not errors:
            if provenance is None:
                raise SolidWorksBuildError(
                    "Automated CAD outputs cannot be promoted without run/input/build-plan provenance"
                )
            bind_cad_artifact_provenance(
                output,
                context=provenance,
                sldprt_path=target_part,
                stl_path=target_stl,
                source="compiled_macro",
            )
        _write_state(
            result_path,
            model_check_path,
            status=status,
            part_id=part_id,
            automated=True,
            feature_results=outcomes,
            errors=errors,
            warnings=(),
            measurements=measurements,
            sldprt_path=target_part,
            stl_path=target_stl,
            manual_instructions=None,
        )
        return SolidWorksBuildResult(
            status,
            part_id,
            True,
            target_part,
            target_stl,
            result_path,
            model_check_path,
            tuple(outcomes),
            measurements,
            errors,
            (),
            None,
        )
    except SolidWorksBuildError as exc:
        errors = (str(exc),)
        _write_state(
            result_path,
            model_check_path,
            status="failed",
            part_id=part_id,
            automated=True,
            feature_results=(),
            errors=errors,
            warnings=(),
            measurements=None,
            sldprt_path=None,
            stl_path=None,
            manual_instructions=None,
        )
        return SolidWorksBuildResult(
            "failed",
            part_id,
            True,
            None,
            None,
            result_path,
            model_check_path,
            (),
            None,
            errors,
            (),
            None,
        )
    except Exception as exc:
        errors = (f"Unexpected SOLIDWORKS COM failure: {exc}",)
        _write_state(
            result_path,
            model_check_path,
            status="failed",
            part_id=part_id,
            automated=True,
            feature_results=(),
            errors=errors,
            warnings=(),
            measurements=None,
            sldprt_path=None,
            stl_path=None,
            manual_instructions=None,
        )
        return SolidWorksBuildResult(
            "failed",
            part_id,
            True,
            None,
            None,
            result_path,
            model_check_path,
            (),
            None,
            errors,
            (),
            None,
        )
    finally:
        if sw_app is not None:
            try:
                sw_app.CommandInProgress = False
            except Exception:
                pass
            if owns_app and config.close_solidworks_when_done:
                try:
                    sw_app.ExitApp()
                except Exception:
                    pass
        if initialized_com and pythoncom is not None:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass


build_solidworks = run_solidworks_build
run_sw_build = run_solidworks_build


__all__ = [
    "CAD_PROVENANCE_FILENAME",
    "INCH_TO_METER",
    "STALE_CAD_DIRECTORY",
    "SolidWorksBuildError",
    "SolidWorksBuildResult",
    "SolidWorksSettings",
    "bind_cad_artifact_provenance",
    "bind_prevalidation_artifact_provenance",
    "build_solidworks",
    "current_cad_artifact",
    "inches_to_meters",
    "mark_cad_artifact_verification",
    "retire_prior_cad_artifacts",
    "run_solidworks_build",
    "run_sw_build",
]
