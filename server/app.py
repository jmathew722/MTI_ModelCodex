"""FastAPI application factory for Draw2Part."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from server.deps import (
    get_app_settings,
    get_parts_root,
    public_settings,
    settings_with_parts_root,
)
from server.recovery import reconcile_stale_pipeline_states
from server.routes import artifacts, convert, parts, pipeline, upload


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Delay settings/pipeline imports until startup or the first request.  A
    # supplied test settings object never touches pipeline.config.
    if app.state.settings is not None:
        ensure = getattr(app.state.settings, "ensure_directories", None)
        if callable(ensure):
            ensure()
    if app.state.parts_dir_override is not None:
        Path(app.state.parts_dir_override).mkdir(parents=True, exist_ok=True)
    parts_root = app.state.parts_dir_override
    if parts_root is None and app.state.settings is not None:
        parts_root = getattr(app.state.settings, "parts_dir", None)
    if parts_root is None:
        from pipeline.config import get_settings

        app.state.settings = get_settings()
        app.state.settings.ensure_directories()
        parts_root = app.state.settings.parts_dir
    resolved_root = Path(parts_root).expanduser().resolve()
    resolved_root.mkdir(parents=True, exist_ok=True)
    from server.sessions import registry

    app.state.reconciled_pipeline_states = reconcile_stale_pipeline_states(
        resolved_root,
        is_part_active=lambda part_id: registry.active_run(part_id) is not None,
    )
    yield
    tasks: set[asyncio.Task[Any]] = app.state.pipeline_tasks
    for task in tuple(tasks):
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def create_app(
    *,
    settings: Any | None = None,
    parts_dir: str | Path | None = None,
    ui_dir: str | Path | None = None,
) -> FastAPI:
    """Create an independently testable server instance.

    Pipeline modules are not imported by this function.  ``settings`` and
    ``parts_dir`` are injection points for tests, desktop wrappers, and future
    multi-tenant deployments.
    """

    application = FastAPI(
        title="Draw2Part",
        version="0.1.0",
        description="Auditable 2D drawing to SolidWorks part pipeline",
        lifespan=_lifespan,
    )
    parts_dir_override = Path(parts_dir).resolve() if parts_dir else None
    application.state.settings = settings_with_parts_root(settings, parts_dir_override)
    application.state.parts_dir_override = parts_dir_override
    application.state.pipeline_tasks = set()

    @application.middleware("http")
    async def local_request_guard(request: Request, call_next):
        allowed_hosts = {"127.0.0.1", "localhost", "::1", "testserver"}
        request_host = (request.url.hostname or "").casefold().rstrip(".")
        response = None
        if request_host not in allowed_hosts:
            response = JSONResponse(
                {"detail": "Draw2Part accepts requests only through a local host name"},
                status_code=400,
            )

        unsafe = request.method.upper() not in {"GET", "HEAD", "OPTIONS"}
        fetch_site = request.headers.get("sec-fetch-site", "").casefold()
        origin = request.headers.get("origin")
        if response is None and unsafe and fetch_site == "cross-site":
            response = JSONResponse(
                {"detail": "Cross-site mutation requests are not allowed"}, status_code=403
            )
        if response is None and unsafe and origin:
            parsed = urlsplit(origin)
            origin_host = (parsed.hostname or "").casefold().rstrip(".")
            request_port = request.url.port or (443 if request.url.scheme == "https" else 80)
            origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if (
                parsed.scheme != request.url.scheme
                or origin_host != request_host
                or origin_port != request_port
            ):
                response = JSONResponse(
                    {"detail": "Mutation request origin does not match this local server"},
                    status_code=403,
                )

        if response is None:
            response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        return response

    @application.get("/api/health", tags=["system"])
    async def health(request: Request) -> dict[str, Any]:
        root = get_parts_root(request)
        return {"status": "ok", "parts_directory_ready": root.is_dir()}

    @application.get("/api/config", tags=["system"])
    async def config(request: Request) -> dict[str, Any]:
        return public_settings(get_app_settings(request))

    application.include_router(upload.router)
    application.include_router(convert.router)
    application.include_router(pipeline.router)
    application.include_router(parts.router)
    application.include_router(artifacts.router)

    static_root = (
        Path(ui_dir).expanduser().resolve()
        if ui_dir is not None
        else (Path(__file__).resolve().parents[1] / "ui")
    )
    # This mount deliberately comes last so /api always wins route matching.
    application.mount(
        "/",
        StaticFiles(directory=static_root, html=True, check_dir=False),
        name="ui",
    )
    return application


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run("server.app:app", host="127.0.0.1", port=8000, reload=False)


if __name__ == "__main__":
    main()


__all__ = ["app", "create_app", "main"]
