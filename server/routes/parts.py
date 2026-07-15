"""Part discovery, summaries, specs, previews, and the S2 audit trail."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import FileResponse

from server.deps import get_parts_root, part_mutation_lease, safe_child, safe_part_dir
from server.routes.artifacts import catalog_artifacts
from server.sessions import STAGE_LABELS, registry

router = APIRouter(prefix="/api", tags=["parts"])


def _read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError, UnicodeError):
        return default


def _read_json(path: Path | None, default: Any = None) -> Any:
    if path is None or not path.is_file():
        return default
    try:
        with path.open("r", encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return default


def _find(output: Path, names: Iterable[str], contains: str | None = None) -> Path | None:
    for name in names:
        candidate = output / name
        if candidate.is_file():
            return candidate
    if contains:
        matches = sorted(
            (item for item in output.glob("*.json") if contains.lower() in item.name.lower()),
            key=lambda item: item.name.lower(),
        )
        return matches[0] if matches else None
    return None


def _unwrap(value: Any, key: str) -> Any:
    if isinstance(value, Mapping) and key in value and isinstance(value[key], (Mapping, list)):
        return value[key]
    return value


def _iso_mtime(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat()
    except OSError:
        return None


def _render_role(path: Path) -> str:
    stem = path.stem.lower()
    if "_" in stem and stem[:2].isdigit():
        stem = stem.split("_", 1)[1]
    return stem.split("_p", 1)[0].replace("_", " ")


def _empty_stages() -> dict[str, dict[str, Any]]:
    return {
        stage: {
            "stage": stage,
            "label": label,
            "status": "queued",
            "message": "Waiting",
            "elapsed": 0.0,
            "details": {},
        }
        for stage, label in STAGE_LABELS.items()
    }


def _pipeline_state(part: Path) -> Mapping[str, Any] | None:
    value = _read_json(part / "output" / "pipeline_state.json")
    return value if isinstance(value, Mapping) else None


def _stage_status(value: Any) -> str:
    raw = str(value or "queued").strip().lower()
    aliases = {
        "ready": "pass",
        "passed": "pass",
        "completed": "pass",
        "complete": "pass",
        "ok": "pass",
        "warning": "flagged",
        "warn": "flagged",
        "error": "failed",
        "pending": "queued",
    }
    normalized = aliases.get(raw, raw)
    return (
        normalized
        if normalized in {"queued", "running", "pass", "flagged", "failed", "skipped"}
        else "queued"
    )


def _disk_stages(part: Path) -> dict[str, dict[str, Any]]:
    states = _empty_stages()
    persisted = _pipeline_state(part)
    if persisted is None:
        return states
    raw_stages = persisted.get("stages")
    if not isinstance(raw_stages, Mapping):
        return states
    for stage in STAGE_LABELS:
        raw = raw_stages.get(stage)
        if not isinstance(raw, Mapping):
            continue
        try:
            elapsed = max(0.0, float(raw.get("elapsed", 0.0)))
        except (TypeError, ValueError):
            elapsed = 0.0
        details = dict(raw.get("details", {})) if isinstance(raw.get("details"), Mapping) else {}
        if isinstance(raw.get("substages"), Mapping):
            details["substages"] = dict(raw["substages"])
        states[stage].update(
            status=_stage_status(raw.get("status")),
            message=str(raw.get("message") or "Waiting"),
            elapsed=elapsed,
            details=details,
        )
        for key in ("started_at", "finished_at", "updated_at"):
            if raw.get(key) is not None:
                states[stage][key] = str(raw[key])
    return states


def _merged_stages(part: Path) -> dict[str, dict[str, Any]]:
    states = _disk_stages(part)
    live = registry.part_stages(part.name)
    for stage, item in live.items():
        if item.get("status") != "queued" or states.get(stage, {}).get("status") == "queued":
            states[stage] = item
    return states


def _part_status(part: Path, stages: Mapping[str, Mapping[str, Any]]) -> str:
    """Resolve UI status from persisted pipeline state, never from artifacts."""

    if registry.active_run(part.name) is not None:
        if any(item.get("status") == "failed" for item in stages.values()):
            return "FAILED"
        return "RUNNING"
    persisted = _pipeline_state(part)
    if persisted is None:
        return "AWAITING_RUN"
    raw = str(persisted.get("status") or "").strip().upper()
    if raw == "FAILED" or raw.startswith("FAILED_"):
        return "FAILED"
    if raw in {"RUNNING", "QUEUED", "PENDING"}:
        return "RUNNING" if raw == "RUNNING" else "AWAITING_RUN"
    if raw in {"READY_WITH_OPEN_ITEMS", "COMPLETED_WITH_FLAGS"}:
        return "READY_WITH_OPEN_ITEMS"
    if raw in {"READY", "COMPLETED", "PASS", "PASSED"}:
        return "READY"
    if any(item.get("status") == "failed" for item in stages.values()):
        return "FAILED"
    if any(item.get("status") == "running" for item in stages.values()):
        return "RUNNING"
    if any(item.get("status") in {"flagged", "skipped"} for item in stages.values()):
        return "READY_WITH_OPEN_ITEMS"
    return "AWAITING_RUN"


def _part_descriptor(part: Path) -> dict[str, Any]:
    part_id = part.name
    inputs = sorted((part / "input").glob("*"), key=lambda item: item.name.lower())
    renders = sorted((part / "renders").glob("*.png"), key=lambda item: item.name.lower())
    output = part / "output"
    display_name = _read_text(part / "display_name.txt", part_id).strip() or part_id
    artifacts = catalog_artifacts(part_id, output)
    model_files = artifacts.get("Model", [])
    built = next(
        (
            item
            for item in model_files
            if item.get("provenance_current") is True
            and item.get("final_verified") is True
            and item["filename"].lower().endswith(".stl")
        ),
        None,
    )
    prevalidation = next(
        (
            item
            for item in model_files
            if item.get("provenance_current") is True
            and item.get("provisional") is True
            and item["filename"].casefold() == "prevalidation.stl"
        ),
        None,
    )
    latest = max(
        [value for value in (_iso_mtime(item) for item in inputs + renders) if value] or [None]
    )
    stages = _merged_stages(part)
    status_value = _part_status(part, stages)
    return {
        "part_id": part_id,
        "name": display_name,
        "input_files": [
            {
                "name": item.name,
                "extension": item.suffix.lower(),
                "size_bytes": item.stat().st_size,
            }
            for item in inputs
            if item.is_file()
        ],
        "detected_types": sorted(
            {item.suffix.lower().lstrip(".").upper() for item in inputs if item.is_file()}
        ),
        "renders": [
            {
                "name": item.name,
                "role": _render_role(item),
                "url": f"/api/parts/{quote(part_id, safe='')}/render/{quote(item.name, safe='')}",
                "size_bytes": item.stat().st_size,
            }
            for item in renders
        ],
        "thumbnail_url": (
            f"/api/parts/{quote(part_id, safe='')}/render/{quote(renders[0].name, safe='')}"
            if renders
            else None
        ),
        "model": built or prevalidation,
        "model_source": "SolidWorks build"
        if built
        else "Headless prevalidation"
        if prevalidation
        else None,
        "stage_states": stages,
        "status": status_value,
        "updated_at": latest,
        "must_meet_spec": _read_text(part / "must_meet_spec.txt"),
        "manual_instruction": (
            "eDrawings preview needs Windows/eDrawings automation. Export this drawing to PDF and upload it here; the original remains saved."
            if any(item.suffix.lower() in {".edrw", ".eprt", ".easm"} for item in inputs)
            and not renders
            else None
        ),
    }


def _safe_parts(request: Request) -> list[Path]:
    root = get_parts_root(request)
    parts: list[Path] = []
    for item in sorted(root.iterdir(), key=lambda path: path.name.lower()):
        if not item.is_dir() or item.name.startswith("."):
            continue
        try:
            resolved = item.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        if resolved.parent == root:
            parts.append(resolved)
    return parts


@router.get("/parts")
async def list_parts(request: Request) -> dict[str, Any]:
    parts = [_part_descriptor(part) for part in _safe_parts(request)]
    return {"parts": parts, "count": len(parts)}


@router.get("/parts/{part_id}")
async def get_part(part_id: str, request: Request) -> dict[str, Any]:
    return _part_descriptor(safe_part_dir(request, part_id))


@router.patch("/parts/{part_id}")
async def update_part_label(part_id: str, request: Request) -> dict[str, Any]:
    part = safe_part_dir(request, part_id)
    with part_mutation_lease(part_id, "display-name update"):
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Expected a JSON body") from exc
        name = str(payload.get("name") or payload.get("display_name") or "").strip()
        if not name:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A display name is required")
        if len(name) > 120 or any(ord(character) < 32 for character in name):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Display name is invalid")
        _atomic_text(part / "display_name.txt", name + "\n")
        return {"part_id": part_id, "name": name}


def _usage_summary(path: Path, *, run_id: str | None = None) -> dict[str, Any]:
    try:
        from pipeline.usage_log import summarize_usage

        return summarize_usage(path, run_id=run_id)
    except Exception:
        return {
            "providers": {
                "anthropic": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
                "openai": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
            },
            "total_cost_usd": 0.0,
            "records": 0,
        }


def _review_payload(output: Path) -> dict[str, Any]:
    review_raw = _read_json(output / "review_findings.json", {})
    findings = (
        review_raw.get("findings", []) if isinstance(review_raw, Mapping) else review_raw or []
    )
    arbitration_raw = _read_json(output / "arbitration_log.json", {})
    if isinstance(arbitration_raw, Mapping):
        arbitration = (
            arbitration_raw.get("rulings")
            or arbitration_raw.get("arbitration")
            or arbitration_raw.get("entries")
            or []
        )
        if not arbitration and isinstance(arbitration_raw.get("rounds"), list):
            arbitration = []
            for round_record in arbitration_raw["rounds"]:
                if not isinstance(round_record, Mapping):
                    continue
                for ruling in round_record.get("rulings", []) or []:
                    if isinstance(ruling, Mapping):
                        arbitration.append({"round": round_record.get("round"), **dict(ruling)})
    else:
        arbitration = arbitration_raw or []
    lessons: list[Any] = []
    lessons_path = output / "lessons_learned.jsonl"
    if lessons_path.is_file():
        for line in _read_text(lessons_path).splitlines():
            try:
                lessons.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return {
        "findings": findings if isinstance(findings, list) else [],
        "arbitration": arbitration if isinstance(arbitration, list) else [],
        "lessons": lessons,
        "raw": review_raw,
    }


def _disposition_map(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        records = value.get("dispositions", value)
        if isinstance(records, Mapping):
            return dict(records)
    else:
        records = value
    result: dict[str, Any] = {}
    if isinstance(records, list):
        for item in records:
            if isinstance(item, Mapping) and item.get("feature_id"):
                result[str(item["feature_id"])] = dict(item)
    return result


def _verification_map(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        records = (
            value.get("checks")
            or value.get("features")
            or value.get("results")
            or value.get("verdicts")
            or []
        )
    else:
        records = value
    result: dict[str, Any] = {}
    if isinstance(records, list):
        for item in records:
            if isinstance(item, Mapping):
                feature_id = item.get("feature_id") or item.get("id")
                if feature_id:
                    result[str(feature_id)] = dict(item)
    return result


def _verification_flag_counts(value: Any) -> dict[str, int]:
    """Translate non-passing S7 verdicts and report errors into UI severities."""

    counts = {"critical": 0, "error": 0, "warning": 0, "info": 0}
    if not isinstance(value, Mapping):
        return counts

    records = (
        value.get("checks")
        or value.get("features")
        or value.get("results")
        or value.get("verdicts")
        or []
    )
    mapped_records = (
        [item for item in records if isinstance(item, Mapping)] if isinstance(records, list) else []
    )
    passing = {"", "OK", "PASS", "PASSED", "READY", "MATCH", "MATCHED"}
    error_verdicts = {"MISSING", "MISPLACED", "WRONG_SIZE", "EXTRA", "FAILED", "ERROR"}
    warning_verdicts = {"UNMEASURABLE", "UNAVAILABLE", "SKIPPED", "WARNING", "FLAGGED"}
    for item in mapped_records:
        verdict = str(item.get("verdict") or item.get("status") or "").strip().upper()
        if verdict in passing:
            continue
        severity = str(item.get("severity") or "").strip().lower()
        if severity not in counts:
            if verdict in error_verdicts:
                severity = "error"
            elif verdict in warning_verdicts:
                severity = "warning"
            else:
                severity = "warning"
        counts[severity] += 1

    # Some verification writers retain only aggregate counts.  Use them when
    # detailed checks are absent so the summary still exposes every open item.
    verdict_counts = value.get("verdict_counts")
    if not mapped_records and isinstance(verdict_counts, Mapping):
        for raw_verdict, raw_count in verdict_counts.items():
            verdict = str(raw_verdict).strip().upper()
            if verdict in passing:
                continue
            try:
                amount = max(0, int(raw_count))
            except (TypeError, ValueError):
                continue
            severity = "error" if verdict in error_verdicts else "warning"
            counts[severity] += amount

    errors = value.get("errors")
    warnings = value.get("warnings")
    counts["error"] += len(errors) if isinstance(errors, list) else 0
    counts["warning"] += len(warnings) if isinstance(warnings, list) else 0
    report_status = str(value.get("status") or "").strip().lower()
    if not any(counts.values()):
        if report_status in {"failed", "error"}:
            counts["error"] += 1
        elif report_status in {"flagged", "unavailable", "skipped", "warning"}:
            counts["warning"] += 1
    return counts


def _table_rows(
    extraction: Mapping[str, Any],
    dispositions: Mapping[str, Any],
    arbitration: list[Any],
) -> list[dict[str, Any]]:
    def candidate_sets(value: Any, path: str = "") -> list[dict[str, Any]]:
        """Expose nested NumericObservation candidates with their field path."""

        result: list[dict[str, Any]] = []
        if isinstance(value, Mapping):
            if "possible_values" in value:
                values: list[Any] = []
                if value.get("value") is not None:
                    values.append(value.get("value"))
                possible = value.get("possible_values")
                if isinstance(possible, list):
                    values.extend(possible)
                evidence = value.get("candidate_evidence")
                if isinstance(evidence, list):
                    values.extend(
                        item.get("value")
                        for item in evidence
                        if isinstance(item, Mapping) and item.get("value") is not None
                    )
                unique: list[Any] = []
                for item in values:
                    if item not in unique:
                        unique.append(item)
                if unique:
                    result.append(
                        {
                            "field": path or "value",
                            "values": unique,
                            "units": value.get("units"),
                        }
                    )
            for key, child in value.items():
                if key in {"value", "possible_values", "candidate_evidence"}:
                    continue
                child_path = f"{path}.{key}" if path else str(key)
                result.extend(candidate_sets(child, child_path))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                result.extend(candidate_sets(child, f"{path}[{index}]"))
        return result

    history: dict[str, list[Any]] = {}
    for item in arbitration:
        if isinstance(item, Mapping):
            key = (
                item.get("feature_id")
                or item.get("dimension_id")
                or item.get("target_id")
                or item.get("finding_id")
            )
            if key:
                history.setdefault(str(key), []).append(dict(item))
    dimensions = {
        str(item.get("dimension_id") or item.get("id") or ""): item
        for item in extraction.get("dimensions", []) or []
        if isinstance(item, Mapping)
    }
    rows: list[dict[str, Any]] = []
    for feature in extraction.get("features", []) or []:
        if not isinstance(feature, Mapping):
            continue
        feature_id = str(feature.get("feature_id") or feature.get("id") or "")
        disposition = dispositions.get(feature_id, {})
        linked_dimensions = [
            dimensions[str(identifier)]
            for identifier in feature.get("dimension_ids", []) or []
            if str(identifier) in dimensions
        ]
        source_view_ids = list(feature.get("source_view_ids", []) or [])
        if not source_view_ids:
            source_view_ids = [
                str(item.get("source_view_id"))
                for item in linked_dimensions
                if item.get("source_view_id")
            ]
        source_region = next(
            (item.get("region") for item in linked_dimensions if item.get("region")), None
        )
        rows.append(
            {
                "id": feature_id,
                "record_kind": "feature",
                "type": feature.get("feature_type") or feature.get("type") or "unknown",
                "size": feature.get("size")
                or feature.get("hole")
                or feature.get("slot")
                or feature.get("notch")
                or {},
                "position": feature.get("placement") or {},
                "basis": feature.get("visual_evidence")
                or feature.get("raw_callout")
                or "drawing extraction",
                "quantity": feature.get("quantity", 1),
                "status": disposition.get("disposition")
                if isinstance(disposition, Mapping)
                else "EXTRACTED",
                "source_view_ids": source_view_ids,
                "region": source_region,
                "candidates": candidate_sets(feature),
                "arbitration": history.get(feature_id, []),
                "raw": dict(feature),
            }
        )
    for dimension in extraction.get("dimensions", []) or []:
        if not isinstance(dimension, Mapping):
            continue
        dimension_id = str(dimension.get("dimension_id") or dimension.get("id") or "")
        rows.append(
            {
                "id": dimension_id,
                "record_kind": "dimension",
                "type": f"dimension / {dimension.get('kind', 'unknown')}",
                "size": {"value": dimension.get("value"), "units": dimension.get("units")},
                "position": {
                    "from": dimension.get("from_anchor"),
                    "to": dimension.get("to_anchor"),
                },
                "basis": dimension.get("raw_text") or "dimension callout",
                "quantity": 1,
                "status": "REFERENCE" if dimension.get("reference") else "EXTRACTED",
                "feature_ids": dimension.get("feature_ids", []),
                "source_view_ids": [dimension.get("source_view_id")]
                if dimension.get("source_view_id")
                else [],
                "region": dimension.get("region"),
                "candidates": candidate_sets(dimension),
                "arbitration": history.get(dimension_id, []),
                "raw": dict(dimension),
            }
        )
    return rows


@router.get("/parts/{part_id}/summary")
async def part_summary(part_id: str, request: Request) -> dict[str, Any]:
    part = safe_part_dir(request, part_id)
    output = part / "output"
    canonical_path = _find(output, [f"{part_id}_extraction.json"], "_extraction")
    extraction_source = _read_json(output / "extraction_source.json", {})
    active_path: Path | None = None
    if isinstance(extraction_source, Mapping):
        active = extraction_source.get("active")
        artifact = active.get("artifact") if isinstance(active, Mapping) else None
        if isinstance(artifact, str) and artifact:
            try:
                active_path = safe_child(output, artifact)
            except HTTPException:
                active_path = None
    raw_path = active_path or canonical_path
    amended_path = _find(output, [f"{part_id}_extraction_amended.json"], "_extraction_amended")
    extraction_canonical = _unwrap(_read_json(canonical_path, {}), "extraction") or {}
    extraction_raw = _unwrap(_read_json(raw_path, {}), "extraction") or {}
    extraction_amended = _unwrap(_read_json(amended_path, {}), "extraction") or {}
    extraction = extraction_amended or extraction_raw
    resolved_path = _find(output, [f"{part_id}_resolved.json"], "_resolved")
    plan_path = _find(output, [f"{part_id}_build_plan.json"], "_build_plan")
    disposition_path = _find(output, [f"{part_id}_dispositions.json"], "_dispositions")
    verification_path = _find(
        output, [f"{part_id}_feature_verification.json"], "_feature_verification"
    )
    resolved = _unwrap(_read_json(resolved_path, {}), "resolved") or {}
    build_plan = _unwrap(_read_json(plan_path, {}), "build_plan") or {}
    dispositions_raw = _read_json(disposition_path, [])
    dispositions = _disposition_map(dispositions_raw)
    verification_raw = _read_json(verification_path, {})
    verification = _verification_map(verification_raw)
    review = _review_payload(output)
    rows = _table_rows(
        extraction if isinstance(extraction, Mapping) else {},
        dispositions,
        review["arbitration"],
    )
    plan_rows = build_plan.get("build_order", []) if isinstance(build_plan, Mapping) else []
    severities = {"critical": 0, "error": 0, "warning": 0, "info": 0}
    ruled_ids = {
        str(item.get("finding_id") or item.get("id"))
        for item in review["arbitration"]
        if isinstance(item, Mapping)
        and str(item.get("ruling") or item.get("outcome") or "").lower()
        in {"confirm", "amend", "amended"}
    }
    for finding in review["findings"]:
        finding_id = (
            str(finding.get("finding_id") or finding.get("id") or "")
            if isinstance(finding, Mapping)
            else ""
        )
        if finding_id in ruled_ids:
            continue
        severity = (
            str(finding.get("severity", "warning")).lower()
            if isinstance(finding, Mapping)
            else "warning"
        )
        if severity not in severities:
            severity = "warning"
        severities[severity] += 1
    critical_flags = resolved.get("critical_flags", []) if isinstance(resolved, Mapping) else []
    severities["critical"] += len(critical_flags) if isinstance(critical_flags, list) else 0
    verification_flags = _verification_flag_counts(verification_raw)
    for severity, count in verification_flags.items():
        severities[severity] += count
    stages = _merged_stages(part)
    has_open = any(severities.values()) or any(
        item.get("status") in {"flagged", "failed", "skipped"} for item in stages.values()
    )
    persisted_status = _part_status(part, stages)
    if persisted_status == "FAILED":
        summary_status = "FAILED"
    elif persisted_status in {"RUNNING", "AWAITING_RUN"}:
        summary_status = persisted_status
    elif has_open or persisted_status == "READY_WITH_OPEN_ITEMS":
        summary_status = "READY_WITH_OPEN_ITEMS"
    else:
        summary_status = "READY"
    envelope = None
    if isinstance(build_plan, Mapping):
        envelope = build_plan.get("envelope")
    if not envelope and isinstance(resolved, Mapping):
        envelope = resolved.get("envelope")
    persisted = _pipeline_state(part)
    persisted_run_id = (
        str(persisted.get("run_id"))
        if isinstance(persisted, Mapping) and persisted.get("run_id")
        else None
    )
    usage = _usage_summary(output / "usage_log.txt", run_id=persisted_run_id)
    artifacts = catalog_artifacts(part_id, output)
    return {
        "part_id": part_id,
        "name": _read_text(part / "display_name.txt", part_id).strip() or part_id,
        "status": summary_status,
        "envelope": envelope,
        "feature_count": len(
            extraction.get("features", []) if isinstance(extraction, Mapping) else []
        ),
        "dimension_count": len(
            extraction.get("dimensions", []) if isinstance(extraction, Mapping) else []
        ),
        "flag_counts": severities,
        "verification_flag_counts": verification_flags,
        "review_finding_count_total": len(review["findings"]),
        "review_finding_count_open": sum(
            1
            for item in review["findings"]
            if isinstance(item, Mapping)
            and str(item.get("finding_id") or item.get("id") or "") not in ruled_ids
        ),
        "cost": usage,
        "stage_states": stages,
        "must_meet_spec": _read_text(part / "must_meet_spec.txt"),
        "extraction": extraction,
        "extraction_raw": extraction_raw,
        "extraction_canonical": extraction_canonical,
        "extraction_source": extraction_source,
        "extraction_amended": extraction_amended or None,
        "resolved": resolved,
        "dispositions": dispositions_raw,
        "disposition_by_feature": dispositions,
        "build_plan": build_plan,
        "verification": verification_raw,
        "verification_by_feature": verification,
        "extracted_rows": rows,
        "build_rows": plan_rows if isinstance(plan_rows, list) else [],
        "artifacts": artifacts,
        "review": review,
    }


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@router.get("/parts/{part_id}/spec")
async def get_spec(part_id: str, request: Request) -> dict[str, str]:
    part = safe_part_dir(request, part_id)
    return {"part_id": part_id, "text": _read_text(part / "must_meet_spec.txt")}


@router.post("/parts/{part_id}/spec")
async def save_spec(part_id: str, request: Request) -> dict[str, Any]:
    part = safe_part_dir(request, part_id)
    with part_mutation_lease(part_id, "must-meet specification update"):
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                payload = await request.json()
                text = str(payload.get("text") or payload.get("spec") or "")
            except Exception as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON body") from exc
        else:
            body = await request.body()
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Spec must be UTF-8 text") from exc
        if len(text.encode("utf-8")) > 100_000:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Spec exceeds 100 KB")
        normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
        _atomic_text(part / "must_meet_spec.txt", normalized + ("\n" if normalized else ""))
        return {"part_id": part_id, "saved": True, "text": normalized}


@router.get("/parts/{part_id}/review")
async def get_review(part_id: str, request: Request) -> dict[str, Any]:
    part = safe_part_dir(request, part_id)
    payload = _review_payload(part / "output")
    payload["part_id"] = part_id
    return payload


@router.get("/parts/{part_id}/render/{name:path}")
async def get_render(part_id: str, name: str, request: Request):
    part = safe_part_dir(request, part_id)
    path = safe_child(part / "renders", name)
    if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Preview was not found")
    media = (
        "image/png" if path.suffix.lower() == ".png" else f"image/{path.suffix.lower().lstrip('.')}"
    )
    return FileResponse(
        path,
        media_type=media,
        headers={"Cache-Control": "private, max-age=60", "X-Content-Type-Options": "nosniff"},
    )


__all__ = ["router"]
