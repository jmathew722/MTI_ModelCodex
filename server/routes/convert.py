"""Explicit DWG/DXF and eDrawings conversion endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status

from server.deps import (
    get_app_settings,
    part_mutation_lease,
    run_sync_to_completion,
    safe_part_dir,
)
from server.sessions import registry

router = APIRouter(prefix="/api", tags=["input"])


async def _conversion_payload(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid JSON body") from exc
        return dict(payload) if isinstance(payload, dict) else {}
    if "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        form = await request.form()
        return {str(key): value for key, value in form.multi_items() if isinstance(value, str)}
    return {}


async def _convert(request: Request, allowed: set[str]) -> dict[str, Any]:
    from pipeline.render import RenderError, render_input

    payload = await _conversion_payload(request)
    part_id = str(payload.get("part_id") or "").strip()
    if not part_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "part_id is required")
    part = safe_part_dir(request, part_id)
    with part_mutation_lease(part_id, "drawing conversion"):
        input_dir = part / "input"
        requested = str(payload.get("filename") or "").strip()
        candidates = [input_dir / requested] if requested else sorted(input_dir.iterdir())
        source = next(
            (
                item
                for item in candidates
                if item.is_file()
                and item.suffix.lower() in allowed
                and item.parent.resolve() == input_dir.resolve()
            ),
            None,
        )
        if source is None:
            extensions = ", ".join(sorted(allowed))
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No matching {extensions} input found")
        settings = get_app_settings(request)
        try:
            result = await run_sync_to_completion(
                render_input, source, part / "renders", settings=settings
            )
        except RenderError as exc:
            registry.mark_part_stage(part_id, "S0", "flagged", str(exc))
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
        registry.mark_part_stage(
            part_id,
            "S0",
            "flagged" if result.needs_manual_conversion or result.warnings else "pass",
            result.manual_instructions or "Conversion complete",
            warnings=list(result.warnings),
        )
        return {
            "part_id": part_id,
            "source": source.name,
            "status": result.status,
            "renders": [
                {
                    "name": item.path.name,
                    "role": item.role,
                    "url": f"/api/parts/{part_id}/render/{item.path.name}",
                }
                for item in result.renders
            ],
            "warnings": list(result.warnings),
            "manual_instruction": result.manual_instructions,
        }


@router.post("/convert-dwg")
async def convert_dwg(request: Request) -> dict[str, Any]:
    return await _convert(request, {".dwg", ".dxf"})


@router.post("/convert-edrw")
async def convert_edrawings(request: Request) -> dict[str, Any]:
    return await _convert(request, {".edrw", ".eprt", ".easm"})


__all__ = ["router"]
