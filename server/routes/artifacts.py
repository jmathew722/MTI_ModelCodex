"""Traversal-safe output artifact catalogue and streaming."""

from __future__ import annotations

import hashlib
import json
import zipfile
from collections.abc import Mapping
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import FileResponse, StreamingResponse

from server.deps import safe_child, safe_part_dir

router = APIRouter(prefix="/api", tags=["outputs"])


_MEDIA_TYPES = {
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".stl": "model/stl",
    ".sldprt": "application/octet-stream",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".vba": "text/plain; charset=utf-8",
    ".zip": "application/zip",
}


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return dict(value) if isinstance(value, dict) else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def current_cad_artifacts(output_dir: Path) -> dict[str, dict[str, Any]]:
    """Return hash-bound current S5 preview and S7-verified final records."""

    output = output_dir.resolve()
    state = _read_json(output / "pipeline_state.json")
    render = _read_json(output / "render_manifest.json")
    provenance = _read_json(output / "cad_artifact_provenance.json")
    if state is None or render is None or provenance is None:
        return {}
    part_id = str(state.get("part_id") or output.parent.name)
    plan = _read_json(output / f"{part_id}_build_plan.json")
    if plan is None:
        return {}
    identity = {
        "run_id": str(state.get("run_id") or ""),
        "input_hash": str(render.get("input_hash") or ""),
        "build_plan_hash": str(plan.get("deterministic_hash") or ""),
    }
    if not all(identity.values()) or any(
        str(provenance.get(key) or "") != value for key, value in identity.items()
    ):
        return {}
    result: dict[str, dict[str, Any]] = {}

    def validated(
        record: Any, *, suffix: str, kind: str, extra: Mapping[str, Any]
    ) -> tuple[str, dict[str, Any]] | None:
        if not isinstance(record, dict):
            return None
        relative = record.get("path")
        if not isinstance(relative, str):
            return None
        candidate = (output / relative).resolve()
        try:
            candidate.relative_to(output)
        except ValueError:
            return None
        if candidate.parent != output or candidate.suffix.casefold() != suffix:
            return None
        try:
            if not candidate.is_file() or _sha256(candidate) != str(record.get("sha256") or ""):
                return None
        except OSError:
            return None
        return relative, {**record, "kind": kind, "path": candidate, **extra}

    preview = provenance.get("prevalidation_stl")
    if (
        isinstance(preview, dict)
        and preview.get("provisional") is True
        and str(preview.get("verification_status") or "").casefold() == "s5_passed"
    ):
        item = validated(
            preview,
            suffix=".stl",
            kind="prevalidation",
            extra={"provisional": True, "final_verified": False},
        )
        if item is not None:
            result[item[0]] = item[1]

    final = provenance.get("final_stl")
    records = provenance.get("artifacts")
    if (
        not isinstance(final, dict)
        or final.get("verified") is not True
        or str(final.get("verification_status") or "").casefold() != "passed"
        or not isinstance(records, dict)
    ):
        return result
    final_records: dict[str, dict[str, Any]] = {}
    for kind, suffix in (("sldprt", ".sldprt"), ("stl", ".stl")):
        record = records.get(kind)
        item = validated(
            record,
            suffix=suffix,
            kind=kind,
            extra={"provisional": False, "final_verified": True},
        )
        if item is None:
            return result
        final_records[item[0]] = item[1]
    stl_record = records.get("stl")
    if not isinstance(stl_record, dict) or any(
        final.get(key) != stl_record.get(key) for key in ("path", "sha256")
    ):
        return result
    result.update(final_records)
    return result


def _category(relative: str, path: Path) -> str:
    lowered = relative.lower()
    if lowered.startswith("macros/"):
        return "Macros"
    if path.suffix.lower() in {".stl", ".sldprt"}:
        return "Model"
    if any(
        token in lowered for token in ("usage_log", "lessons_learned", "/logs/", "macro_result")
    ):
        return "Logs"
    if any(
        token in lowered
        for token in (
            "engineering_review",
            "verification",
            "audit_report",
            "prevalidation_report",
            "model_check",
            "review_findings",
            "arbitration_log",
            "reconciliation",
        )
    ):
        return "Reports"
    return "Data"


def catalog_artifacts(part_id: str, output_dir: Path) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {
        "Model": [],
        "Macros": [],
        "Reports": [],
        "Data": [],
        "Logs": [],
    }
    if not output_dir.is_dir():
        return groups
    current_cad = current_cad_artifacts(output_dir)
    macros = output_dir / "macros"
    if macros.is_dir() and any(item.is_file() for item in macros.rglob("*")):
        groups["Macros"].append(
            {
                "name": "Macro package",
                "filename": f"{part_id}_macros.zip",
                "artifact": "macros.zip",
                "url": f"/api/parts/{quote(part_id, safe='')}/artifact/macros.zip",
                "size_bytes": sum(
                    item.stat().st_size for item in macros.rglob("*") if item.is_file()
                ),
                "kind": "zip",
            }
        )
    resolved_output = output_dir.resolve()
    for path in sorted(output_dir.rglob("*"), key=lambda item: item.as_posix().lower()):
        if not path.is_file():
            continue
        try:
            relative = path.resolve().relative_to(resolved_output).as_posix()
        except ValueError:
            continue
        if relative.casefold().startswith("_stale_cad_artifacts/"):
            continue
        # Individual macros are represented by the package; the self-review
        # JSON outside the folder remains available in Reports/Data.
        if relative.lower().startswith("macros/"):
            continue
        is_cad = path.suffix.casefold() in {".stl", ".sldprt"}
        if is_cad and relative not in current_cad:
            continue
        category = _category(relative, path)
        item = {
            "name": path.name,
            "filename": path.name,
            "artifact": relative,
            "url": (f"/api/parts/{quote(part_id, safe='')}/artifact/{quote(relative, safe='/')}"),
            "size_bytes": path.stat().st_size,
            "kind": path.suffix.lower().lstrip(".") or "file",
        }
        if relative in current_cad:
            current = current_cad[relative]
            item.update(
                provenance_current=True,
                provisional=bool(current.get("provisional")),
                final_verified=bool(current.get("final_verified")),
            )
        groups[category].append(item)
    return groups


def _macro_zip(part_id: str, macros_dir: Path) -> StreamingResponse:
    if not macros_dir.is_dir():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Macro package is not available")
    buffer = BytesIO()
    root = macros_dir.resolve()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(macros_dir.rglob("*"), key=lambda item: item.as_posix().lower()):
            if not path.is_file():
                continue
            try:
                relative = path.resolve().relative_to(root)
            except ValueError:
                continue
            archive.write(path, arcname=(Path("macros") / relative).as_posix())
    buffer.seek(0)
    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{part_id}_macros.zip"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/parts/{part_id}/artifact/{name:path}")
async def get_artifact(part_id: str, name: str, request: Request):
    part = safe_part_dir(request, part_id)
    output = part / "output"
    if name == "macros.zip":
        return _macro_zip(part_id, output / "macros")
    path = safe_child(output, name)
    media_type = _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(
        path,
        media_type=media_type,
        filename=path.name,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


__all__ = ["catalog_artifacts", "current_cad_artifacts", "router"]
