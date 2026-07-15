"""Multipart upload endpoint used by the Input & Preview tab."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status

from server.deps import (
    get_app_settings,
    get_parts_root,
    part_mutation_lease,
    run_sync_to_completion,
)
from server.sessions import registry

router = APIRouter(prefix="/api", tags=["input"])


def _render_url(part_id: str, name: str) -> str:
    from urllib.parse import quote

    return f"/api/parts/{quote(part_id, safe='')}/render/{quote(name, safe='')}"


async def _multipart_uploads(request: Request) -> tuple[list[Any], str | None]:
    try:
        form = await request.form()
    except Exception as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Expected multipart form data with one or more files",
        ) from exc
    uploads: list[Any] = []
    part_name: str | None = None
    for key, value in form.multi_items():
        if key in {"part_name", "part_id", "name"} and isinstance(value, str):
            part_name = value.strip() or None
        elif key in {"files", "file", "uploads"} and getattr(value, "filename", None):
            uploads.append(value)
    if not uploads:
        # Some clients use an arbitrary form key; accept file-like values while
        # still ignoring regular fields.
        uploads = [
            value
            for _, value in form.multi_items()
            if getattr(value, "filename", None) and callable(getattr(value, "read", None))
        ]
    if not uploads:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Select at least one drawing")
    return uploads, part_name


def _upload_part_id(uploads: list[Any], part_name: str | None) -> str:
    from pipeline.ingest import derive_part_id, sanitize_part_id

    first_name = str(getattr(uploads[0], "filename", "drawing"))
    return sanitize_part_id(part_name or derive_part_id(first_name))


async def save_uploaded_files(
    request: Request,
    uploads: list[Any],
    part_name: str | None,
    *,
    part_id: str | None = None,
) -> tuple[Any, list[Any]]:
    """Save uploads verbatim.  Shared with explicit conversion routes."""

    from pipeline.ingest import (
        IngestError,
        create_part_workspace,
        ingest_async_upload,
    )

    settings = get_app_settings(request)
    parts_root = get_parts_root(request)
    try:
        part_id = part_id or _upload_part_id(uploads, part_name)
        workspace = create_part_workspace(part_id, parts_root)
        max_bytes = int(getattr(settings, "max_upload_mb", 100)) * 1024 * 1024
        saved = []
        for upload in uploads:
            saved.append(
                await ingest_async_upload(
                    upload,
                    workspace,
                    filename=str(getattr(upload, "filename", "drawing")),
                    max_bytes=max_bytes,
                )
            )
    except IngestError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return workspace, saved


async def render_saved_files(
    settings: Any, workspace: Any, saved: list[Any]
) -> tuple[list[dict[str, Any]], list[str], str | None]:
    """Normalize previews without ever undoing a successful verbatim upload."""

    from pipeline.render import RenderError, render_input

    rendered: list[dict[str, Any]] = []
    warnings: list[str] = []
    manual_instruction: str | None = None
    for item in saved:
        # A retry that reuses the exact file should not multiply previews.
        if bool(getattr(item, "reused_existing", False)) and any(
            path.suffix.lower() == ".png" for path in workspace.renders_dir.glob("*.png")
        ):
            continue
        try:
            result = await run_sync_to_completion(
                render_input,
                item.path,
                workspace.renders_dir,
                settings=settings,
            )
            for artifact in result.renders:
                record = artifact.as_dict()
                record["vector_metadata_path"] = (
                    str(result.vector_metadata_path) if result.vector_metadata_path else None
                )
                rendered.append(record)
            warnings.extend(result.warnings)
            manual_instruction = result.manual_instructions or manual_instruction
        except RenderError as exc:
            # The original is safely stored.  Conversion can be retried from its
            # dedicated endpoint after configuration is corrected.
            warnings.append(str(exc))
        except Exception as exc:  # optional image/converter dependency failure
            warnings.append(f"Preview rendering failed: {exc}")
    return rendered, warnings, manual_instruction


def _write_render_manifest(
    workspace: Any,
    settings: Any,
    rendered: list[dict[str, Any]],
    warnings: list[str],
    manual_instruction: str | None,
) -> None:
    """Seed S0's content-addressed manifest so the first run is idempotent."""

    from pipeline.io_utils import atomic_write_json, content_hash
    from pipeline.render import RENDER_PIPELINE_VERSION

    inputs = sorted(
        (item for item in workspace.input_dir.iterdir() if item.is_file()),
        key=lambda item: item.name.casefold(),
    )
    rendered_sources = {
        Path(str(item.get("source_path"))).expanduser().resolve()
        for item in rendered
        if item.get("source_path")
    }
    if not inputs or rendered_sources != {path.resolve() for path in inputs}:
        return
    render_paths: list[Path] = []
    evidence_paths: list[Path] = []
    for item in rendered:
        for key, suffix, collection in (
            ("path", ".png", render_paths),
            ("vector_metadata_path", ".json", evidence_paths),
        ):
            raw = item.get(key)
            if not raw:
                continue
            candidate = Path(str(raw)).expanduser().resolve()
            try:
                candidate.relative_to(workspace.renders_dir.resolve())
            except ValueError:
                return
            if candidate.is_file() and candidate.suffix.lower() == suffix:
                collection.append(candidate)
    render_paths = sorted(set(render_paths), key=lambda item: item.name.casefold())
    evidence_paths = sorted(set(evidence_paths), key=lambda item: item.name.casefold())
    if not render_paths:
        return
    input_hash = content_hash(
        *inputs,
        {
            "render_pipeline_version": RENDER_PIPELINE_VERSION,
            "max_image_long_edge": int(getattr(settings, "max_image_long_edge", 2576)),
            "cap_pdf_long_edge": bool(getattr(settings, "cap_pdf_long_edge", True)),
            "max_pdf_pages": int(getattr(settings, "max_pdf_pages", 25)),
            "oda_converter": str(getattr(settings, "oda_converter", "")),
        },
    )
    relative_renders = [path.relative_to(workspace.root).as_posix() for path in render_paths]
    relative_evidence = [path.relative_to(workspace.root).as_posix() for path in evidence_paths]

    def sha256(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    atomic_write_json(
        workspace.output_dir / "render_manifest.json",
        {
            "input_hash": input_hash,
            "render_pipeline_version": RENDER_PIPELINE_VERSION,
            "inputs": [str(path.relative_to(workspace.root)) for path in inputs],
            "render_paths": relative_renders,
            "render_sha256": {
                relative: sha256(path)
                for relative, path in zip(relative_renders, render_paths, strict=True)
            },
            "evidence_paths": relative_evidence,
            "evidence_sha256": {
                relative: sha256(path)
                for relative, path in zip(relative_evidence, evidence_paths, strict=True)
            },
            "results": rendered,
            "manual_required": [manual_instruction] if manual_instruction else [],
            "warnings": warnings,
        },
    )


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_drawings(request: Request) -> dict[str, Any]:
    uploads, part_name = await _multipart_uploads(request)
    from pipeline.ingest import IngestError

    try:
        part_id = _upload_part_id(uploads, part_name)
    except IngestError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    with part_mutation_lease(part_id, "drawing upload"):
        workspace, saved = await save_uploaded_files(request, uploads, part_name, part_id=part_id)
        settings = get_app_settings(request)
        rendered, warnings, manual_instruction = await render_saved_files(
            settings, workspace, saved
        )
        try:
            _write_render_manifest(workspace, settings, rendered, warnings, manual_instruction)
        except Exception as exc:
            warnings.append(f"Preview cache manifest could not be written: {exc}")
        registry.mark_part_stage(
            workspace.part_id,
            "S0",
            "flagged" if warnings or manual_instruction else "pass",
            manual_instruction or (warnings[0] if warnings else "Drawing ingested and rendered"),
            warnings=warnings,
        )

        # Include every available preview, including ones reused by an idempotent
        # upload.  Paths are never disclosed; clients receive scoped URLs.
        renders = []
        for path in sorted(
            workspace.renders_dir.glob("*.png"), key=lambda value: value.name.lower()
        ):
            renders.append({"name": path.name, "url": _render_url(workspace.part_id, path.name)})

        return {
            "part_id": workspace.part_id,
            "created": True,
            "files": [
                {
                    "original_name": item.original_name,
                    "stored_name": item.stored_name,
                    "extension": item.extension,
                    "size_bytes": item.size_bytes,
                    "sha256": item.sha256,
                    "reused_existing": item.reused_existing,
                }
                for item in saved
            ],
            "renders": renders,
            "render_results": rendered,
            "warnings": warnings,
            "manual_instruction": manual_instruction,
        }


__all__ = ["router", "render_saved_files", "save_uploaded_files"]
