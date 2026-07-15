"""Pipeline launch and Server-Sent Events progress endpoints."""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Callable, Mapping
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from server.deps import get_app_settings, get_parts_root, safe_part_dir
from server.sessions import STAGES, RunConflictError, registry

router = APIRouter(prefix="/api", tags=["pipeline"])


def _bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _options(payload: Mapping[str, Any], settings: Any) -> dict[str, Any]:
    supplied = payload.get("options")
    if supplied is not None and not isinstance(supplied, Mapping):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "options must be an object")
    allowed = {
        "commit_mode",
        "strict_gate",
        "arbitration_rounds",
        "reuse_extraction",
        "allow_unbound_extraction_reuse",
        "enable_solidworks_build",
    }
    unknown = sorted(str(key) for key in (supplied or {}) if str(key) not in allowed)
    if unknown:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Unknown run option(s): {', '.join(unknown)}",
        )
    result = dict(supplied or {})
    for key in allowed:
        if key in payload and key not in result:
            result[key] = payload[key]
    result["commit_mode"] = _bool(
        result.get("commit_mode"), bool(getattr(settings, "commit_mode", True))
    )
    result["strict_gate"] = _bool(
        result.get("strict_gate"), bool(getattr(settings, "strict_gate", False))
    )
    result["reuse_extraction"] = _bool(result.get("reuse_extraction"), True)
    result["allow_unbound_extraction_reuse"] = _bool(
        result.get("allow_unbound_extraction_reuse"), False
    )
    result["enable_solidworks_build"] = _bool(
        result.get("enable_solidworks_build"),
        bool(getattr(settings, "enable_solidworks_build", False)),
    )
    try:
        rounds = int(
            result.get("arbitration_rounds", getattr(settings, "arbitration_max_rounds", 2))
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "arbitration_rounds must be an integer"
        ) from exc
    if not 0 <= rounds <= 5:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "arbitration_rounds must be between 0 and 5"
        )
    result["arbitration_rounds"] = rounds
    # Preserve the command-line concept while using one canonical UI setting.
    result["from_json"] = result["reuse_extraction"]
    return result


def _part_ids(request: Request, payload: Mapping[str, Any]) -> list[str]:
    all_parts = _bool(payload.get("all"), False) or str(payload.get("scope", "")).lower() == "all"
    if all_parts:
        root = get_parts_root(request)
        ids = sorted(
            item.name for item in root.iterdir() if item.is_dir() and not item.name.startswith(".")
        )
        # Resolve each candidate so a symlink cannot smuggle an external path
        # into a broad run.
        ids = [part_id for part_id in ids if _is_safe_part(request, part_id)]
    else:
        part_id = str(payload.get("part_id") or "").strip()
        ids = [part_id] if part_id else []
    if not ids:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Add or select a part before running"
        )
    for part_id in ids:
        safe_part_dir(request, part_id)
    return ids


def _is_safe_part(request: Request, part_id: str) -> bool:
    try:
        safe_part_dir(request, part_id)
    except HTTPException:
        return False
    return True


def _emit_adapter(run_id: str, part_id: str, settings: Any) -> Callable[[dict[str, Any]], None]:
    def emit(event: dict[str, Any] | Any) -> None:
        if isinstance(event, Mapping):
            payload = dict(event)
        else:
            payload = {
                key: getattr(event, key)
                for key in ("stage", "status", "message", "cost", "elapsed", "substage", "details")
                if hasattr(event, key)
            }
        raw_stage = str(payload.get("stage") or payload.get("substage") or "S0")
        substage = payload.get("substage")
        if not substage and raw_stage.upper().startswith("S2") and raw_stage.upper() != "S2":
            substage = raw_stage.upper()
        known = {
            "event",
            "part_id",
            "stage",
            "status",
            "message",
            "cost",
            "elapsed",
            "substage",
            "details",
            "timestamp",
        }
        cost = payload.get("cost")
        if cost is None:
            try:
                from pathlib import Path

                from pipeline.usage_log import summarize_usage

                usage_path = Path(settings.parts_dir) / part_id / "output" / "usage_log.txt"
                cost = summarize_usage(usage_path, run_id=run_id)
            except Exception:
                cost = None
        registry.update(
            run_id,
            part_id,
            raw_stage,
            payload.get("status", "running"),
            str(payload.get("message") or "Working"),
            cost=cost,
            elapsed=payload.get("elapsed"),
            substage=str(substage) if substage else None,
            details=payload.get("details") if isinstance(payload.get("details"), Mapping) else None,
            extra={key: value for key, value in payload.items() if key not in known},
        )

    return emit


def _mark_unreported_stages(run_id: str, part_id: str) -> None:
    snapshot = registry.get(run_id) or {}
    states = snapshot.get("stages", {}).get(part_id, {})
    for stage in STAGES:
        current = states.get(stage, {})
        if current.get("status") == "running":
            registry.update(run_id, part_id, stage, "pass", "Stage complete")
        elif current.get("status") == "queued":
            registry.update(
                run_id,
                part_id,
                stage,
                "skipped",
                "Completed without stage telemetry",
            )


async def _invoke_run_part(
    run_part: Callable[..., Any],
    part_id: str,
    options: dict[str, Any],
    emit: Callable[[dict[str, Any]], None],
    settings: Any,
) -> Any:
    """Call the documented interface, tolerating narrower test doubles."""

    requested = {"part_id": part_id, "options": options, "emit": emit, "settings": settings}
    try:
        signature = inspect.signature(run_part)
        accepts_kwargs = any(
            item.kind is inspect.Parameter.VAR_KEYWORD for item in signature.parameters.values()
        )
        kwargs = (
            requested
            if accepts_kwargs
            else {key: value for key, value in requested.items() if key in signature.parameters}
        )
    except (TypeError, ValueError):
        kwargs = requested
    if inspect.iscoroutinefunction(run_part):
        return await run_part(**kwargs)
    # Cancelling an await of ``to_thread`` does not stop the underlying thread.
    # Keep a separately shielded task for the worker and defer cancellation
    # until it has actually exited.  Otherwise lifespan shutdown could run the
    # registry cleanup, release the part reservation, and permit a second run
    # while the first worker was still writing the same workspace.
    worker = asyncio.create_task(
        asyncio.to_thread(run_part, **kwargs),
        name=f"draw2part-worker-{part_id}",
    )
    try:
        result = await asyncio.shield(worker)
    except asyncio.CancelledError:
        # A second cancellation must not pierce the shield either.  Drain the
        # worker outcome so no exception is left unobserved, then propagate the
        # original cancellation to the background-run wrapper.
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
    return await result if inspect.isawaitable(result) else result


async def _run_in_background(
    run_id: str,
    part_ids: list[str],
    options: dict[str, Any],
    settings: Any,
) -> None:
    registry.start(run_id)
    # The HTTP registry, persisted pipeline state, provider usage rows, SSE
    # events, and final result must all share one correlation id.  Keep it out
    # of the user-facing option parsing surface, but inject it into the exact
    # option mapping passed to the orchestrator.
    run_options = {**options, "run_id": run_id}
    try:
        # Imported only after POST /api/run; the static UI and upload API can be
        # used even while orchestration dependencies are unavailable.
        from pipeline.orchestrator import run_part

        for part_id in part_ids:
            registry.set_active_part(run_id, part_id)
            try:
                result = await _invoke_run_part(
                    run_part,
                    part_id,
                    run_options,
                    _emit_adapter(run_id, part_id, settings),
                    settings,
                )
                if isinstance(result, Mapping) and isinstance(result.get("usage"), Mapping):
                    snapshot = registry.get(run_id) or {}
                    final_stage = snapshot.get("stages", {}).get(part_id, {}).get("S7", {})
                    registry.update(
                        run_id,
                        part_id,
                        "S7",
                        final_stage.get("status", "pass"),
                        final_stage.get("message", "Pipeline complete"),
                        cost=result["usage"],
                        elapsed=final_stage.get("elapsed"),
                    )
                _mark_unreported_stages(run_id, part_id)
                registry.finish_part(run_id, part_id, result)
            except Exception as exc:  # surfaced through SSE, never lost in a task
                registry.fail_part(run_id, part_id, exc)
    except asyncio.CancelledError:
        # _invoke_run_part defers this branch until any synchronous worker has
        # stopped.  Only then is it safe for ``finally`` to release reservations.
        snapshot = registry.get(run_id) or {}
        results = snapshot.get("results", {})
        errors = snapshot.get("errors", [])
        failed_parts = {
            str(item.get("part_id") or "") for item in errors if isinstance(item, Mapping)
        }
        for part_id in part_ids:
            if part_id not in results and part_id not in failed_parts:
                registry.fail_part(
                    run_id,
                    part_id,
                    "Pipeline task was cancelled after its active worker stopped",
                )
        raise
    except Exception as exc:
        for part_id in part_ids:
            snapshot = registry.get(run_id) or {}
            if part_id not in snapshot.get("results", {}):
                registry.fail_part(run_id, part_id, exc)
    finally:
        registry.finish(run_id)


@router.post("/run", status_code=status.HTTP_202_ACCEPTED)
async def run_pipeline(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "").partition(";")[0].strip().casefold()
    if content_type != "application/json":
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Expected application/json")
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Expected a JSON run request") from exc
    if not isinstance(payload, Mapping):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Run request must be an object")
    settings = get_app_settings(request)
    ids = _part_ids(request, payload)
    options = _options(payload, settings)
    try:
        run_id = registry.create(ids, options)
    except RunConflictError as exc:
        active_runs = sorted(set(exc.conflicts.values()))
        busy_parts = sorted({*exc.conflicts, *exc.mutation_conflicts})
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "message": str(exc),
                "conflicts": exc.conflicts,
                "mutation_conflicts": exc.mutation_conflicts,
                "busy_parts": busy_parts,
                "active_run_ids": active_runs,
            },
        ) from exc
    task = asyncio.create_task(
        _run_in_background(run_id, ids, options, settings),
        name=f"draw2part-{run_id}",
    )
    tasks: set[asyncio.Task[Any]] = request.app.state.pipeline_tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return {
        "run_id": run_id,
        "part_ids": ids,
        "status": "queued",
        "progress_url": f"/api/progress?run_id={run_id}",
        "options": options,
    }


@router.get("/runs/{run_id}")
async def get_run(run_id: str) -> dict[str, Any]:
    snapshot = registry.get(run_id)
    if snapshot is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run was not found")
    return snapshot


def _sse(event: Mapping[str, Any]) -> str:
    event_name = str(event.get("event") or "progress")
    sequence = int(event.get("sequence") or 0)
    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"), default=str)
    return f"id: {sequence}\nevent: {event_name}\ndata: {data}\n\n"


@router.get("/progress")
async def progress_stream(
    request: Request,
    run_id: str = Query(..., min_length=1),
    after: int = Query(0, ge=0),
) -> StreamingResponse:
    if registry.get(run_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run was not found")
    header_id = request.headers.get("last-event-id")
    if header_id:
        try:
            after = max(after, int(header_id))
        except ValueError:
            pass

    async def generate():
        sequence = after
        yield "retry: 1500\n\n"
        idle_ticks = 0
        while True:
            if await request.is_disconnected():
                break
            try:
                events, terminal = registry.events_after(run_id, sequence)
            except KeyError:
                break
            if events:
                idle_ticks = 0
                for event in events:
                    sequence = max(sequence, int(event.get("sequence") or 0))
                    yield _sse(event)
            else:
                idle_ticks += 1
                if idle_ticks >= 60:  # comment heartbeat every ~15 seconds
                    idle_ticks = 0
                    yield f": keep-alive {sequence}\n\n"
            if terminal and not events:
                break
            await asyncio.sleep(0.25)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


__all__ = ["router"]
