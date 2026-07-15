"""Small, pipeline-lazy dependencies shared by the HTTP route modules."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from copy import copy
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request, status

_SETTINGS_LOCK = threading.Lock()


def settings_with_parts_root(settings: Any, parts_root: str | Path | None) -> Any:
    """Return a settings object whose ``parts_dir`` is the effective web root.

    ``Settings`` is frozen, and tests may inject a lightweight settings double,
    so this helper copies instead of mutating the caller's object.  Keeping the
    override on the settings object is important: the orchestrator is passed
    settings directly and must resolve the same part directory as the routes.
    """

    if settings is None or parts_root is None:
        return settings
    root = Path(parts_root).expanduser().resolve()
    current = getattr(settings, "parts_dir", None)
    if current is not None:
        try:
            if Path(current).expanduser().resolve() == root:
                return settings
        except (OSError, TypeError, ValueError):
            pass

    model_copy = getattr(settings, "model_copy", None)
    if callable(model_copy):
        return model_copy(update={"parts_dir": root})

    cloned = copy(settings)
    try:
        cloned.parts_dir = root
    except (AttributeError, TypeError) as exc:
        raise TypeError("Injected settings must support a parts_dir override") from exc
    return cloned


def get_app_settings(request: Request) -> Any:
    """Return configured settings without importing the pipeline at module load.

    ``create_app(settings=...)`` is intentionally supported so the web layer is
    independently testable.  Production resolves ``pipeline.config`` on the
    first request and caches the resulting immutable settings on ``app.state``.
    """

    settings = getattr(request.app.state, "settings", None)
    override = getattr(request.app.state, "parts_dir_override", None)
    if settings is not None:
        effective = settings_with_parts_root(settings, override)
        if effective is not settings:
            request.app.state.settings = effective
        return effective
    with _SETTINGS_LOCK:
        settings = getattr(request.app.state, "settings", None)
        if settings is None:
            from pipeline.config import get_settings

            settings = settings_with_parts_root(get_settings(), override)
            request.app.state.settings = settings
    ensure = getattr(settings, "ensure_directories", None)
    if callable(ensure):
        ensure()
    return settings


def get_parts_root(request: Request) -> Path:
    override = getattr(request.app.state, "parts_dir_override", None)
    if override is not None:
        root = Path(override).expanduser().resolve()
    else:
        root = Path(get_app_settings(request).parts_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def safe_part_dir(request: Request, part_id: str, *, must_exist: bool = True) -> Path:
    """Resolve a single part folder and reject traversal, drives, and symlinks."""

    if not part_id or part_id in {".", ".."} or "/" in part_id or "\\" in part_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid part id")
    root = get_parts_root(request)
    candidate = (root / part_id).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid part path") from exc
    if candidate.parent != root:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid part id")
    if must_exist and not candidate.is_dir():
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Part {part_id!r} was not found")
    return candidate


def safe_child(root: Path, relative_name: str, *, must_exist: bool = True) -> Path:
    """Resolve a client-selected descendant while remaining inside ``root``."""

    if not relative_name or "\x00" in relative_name:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid artifact name")
    resolved_root = root.resolve()
    candidate = (resolved_root / relative_name).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unsafe artifact path") from exc
    if must_exist and not candidate.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Artifact was not found")
    return candidate


def require_part_idle(part_id: str) -> None:
    """Reject workspace mutations while a pipeline run owns the part."""

    from server.sessions import registry

    active_run_id = registry.active_run(part_id)
    if active_run_id is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "message": f"Part {part_id!r} is locked by an active pipeline run",
                "part_id": part_id,
                "active_run_id": active_run_id,
            },
        )


@contextmanager
def part_mutation_lease(part_id: str, operation: str) -> Iterator[None]:
    """Translate an atomic registry mutation lease into stable HTTP conflicts."""

    from server.sessions import PartMutationConflictError, registry

    try:
        with registry.mutation_lease(part_id, operation):
            yield
    except PartMutationConflictError as exc:
        detail: dict[str, Any] = {
            "message": str(exc),
            "part_id": exc.part_id,
        }
        if exc.active_run_id is not None:
            detail["active_run_id"] = exc.active_run_id
        if exc.active_mutation is not None:
            detail["active_mutation"] = exc.active_mutation
        raise HTTPException(status.HTTP_409_CONFLICT, detail=detail) from exc


async def run_sync_to_completion(function: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run blocking mutation work without abandoning its thread on cancellation."""

    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if worker.done() and not worker.cancelled():
            try:
                worker.result()
            except BaseException:
                pass
        raise


def public_settings(settings: Any) -> dict[str, Any]:
    public = getattr(settings, "public_dict", None)
    if callable(public):
        return dict(public())
    return {
        "models": {},
        "capabilities": {
            "anthropic": bool(getattr(settings, "anthropic_api_key", None)),
            "openai": bool(getattr(settings, "openai_api_key", None)),
        },
        "defaults": {
            "commit_mode": bool(getattr(settings, "commit_mode", True)),
            "strict_gate": bool(getattr(settings, "strict_gate", False)),
            "arbitration_rounds": int(getattr(settings, "arbitration_max_rounds", 2)),
        },
        "warnings": list(getattr(settings, "key_warnings", []) or []),
    }


__all__ = [
    "get_app_settings",
    "get_parts_root",
    "part_mutation_lease",
    "public_settings",
    "require_part_idle",
    "run_sync_to_completion",
    "safe_child",
    "safe_part_dir",
    "settings_with_parts_root",
]
