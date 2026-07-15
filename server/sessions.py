"""Concurrency-safe run registry and per-part S0-S7 state machine."""

from __future__ import annotations

import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

STAGE_LABELS: dict[str, str] = {
    "S0": "Ingest & render",
    "S1": "Claude extraction",
    "S2": "Codex review gate",
    "S3": "Deterministic resolution",
    "S4": "Macro generation",
    "S5": "Headless prevalidation",
    "S6": "SolidWorks build",
    "S7": "Verify & report",
}
STAGES = tuple(STAGE_LABELS)
TERMINAL_RUN_STATUSES = {"completed", "completed_with_flags", "failed", "cancelled"}


class RunConflictError(RuntimeError):
    """Raised when one or more requested parts are reserved by other work."""

    def __init__(
        self,
        conflicts: Mapping[str, str],
        mutation_conflicts: Mapping[str, str] | None = None,
    ) -> None:
        self.conflicts = dict(conflicts)
        self.mutation_conflicts = dict(mutation_conflicts or {})
        if self.mutation_conflicts and not self.conflicts:
            busy = ", ".join(
                f"{part_id} ({operation})"
                for part_id, operation in sorted(self.mutation_conflicts.items())
            )
            message = f"Part(s) currently being modified: {busy}"
        elif self.mutation_conflicts:
            parts = ", ".join(sorted({*self.conflicts, *self.mutation_conflicts}))
            message = f"Part(s) already reserved: {parts}"
        else:
            parts = ", ".join(sorted(self.conflicts))
            message = f"Part(s) already running: {parts}"
        super().__init__(message)


class PartMutationConflictError(RuntimeError):
    """Raised when a workspace mutation cannot acquire its part reservation."""

    def __init__(
        self,
        part_id: str,
        *,
        active_run_id: str | None = None,
        active_mutation: str | None = None,
    ) -> None:
        self.part_id = part_id
        self.active_run_id = active_run_id
        self.active_mutation = active_mutation
        if active_run_id is not None:
            message = f"Part {part_id!r} is locked by an active pipeline run"
        else:
            message = f"Part {part_id!r} is locked by another workspace mutation" + (
                f" ({active_mutation})" if active_mutation else ""
            )
        super().__init__(message)


class StageStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PASS = "pass"
    FLAGGED = "flagged"
    FAILED = "failed"
    SKIPPED = "skipped"


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _stage_id(value: Any) -> str:
    raw = str(value or "").upper().replace("STAGE", "S").strip()
    if raw and raw[0].isdigit():
        raw = f"S{raw}"
    # S2A/S2B/S2C events all update the parent review-gate row.
    if raw.startswith("S2"):
        return "S2"
    return raw if raw in STAGE_LABELS else "S0"


def _status(value: Any) -> str:
    raw = str(getattr(value, "value", value) or "running").lower().strip()
    aliases = {
        "ready": "pass",
        "passed": "pass",
        "complete": "pass",
        "completed": "pass",
        "ok": "pass",
        "warning": "flagged",
        "warn": "flagged",
        "error": "failed",
        "pending": "queued",
    }
    normalized = aliases.get(raw, raw)
    return normalized if normalized in {item.value for item in StageStatus} else "running"


@dataclass(slots=True)
class StageState:
    stage: str
    label: str
    status: str = StageStatus.QUEUED.value
    message: str = "Waiting"
    started_at: str | None = None
    finished_at: str | None = None
    elapsed: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class RunRecord:
    run_id: str
    part_ids: list[str]
    options: dict[str, Any]
    status: str = "queued"
    created_at: str = field(default_factory=_utc_now)
    started_at: str | None = None
    finished_at: str | None = None
    active_part_id: str | None = None
    stages: dict[str, dict[str, StageState]] = field(default_factory=dict)
    results: dict[str, Any] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    next_sequence: int = 1


class RunRegistry:
    """Own run events and stage snapshots under one re-entrant lock."""

    def __init__(self, *, max_runs: int = 100, max_events_per_run: int = 5000) -> None:
        self._lock = threading.RLock()
        self._runs: dict[str, RunRecord] = {}
        self._part_stages: dict[str, dict[str, StageState]] = {}
        self._active_parts: dict[str, str] = {}
        self._mutating_parts: dict[str, tuple[str, str]] = {}
        self._max_runs = max_runs
        self._max_events = max_events_per_run

    @staticmethod
    def _new_stages() -> dict[str, StageState]:
        return {stage: StageState(stage, label) for stage, label in STAGE_LABELS.items()}

    def _append(self, run: RunRecord, event: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(event)
        payload.setdefault("timestamp", _utc_now())
        payload["run_id"] = run.run_id
        payload["sequence"] = run.next_sequence
        run.next_sequence += 1
        run.events.append(payload)
        if len(run.events) > self._max_events:
            del run.events[: len(run.events) - self._max_events]
        return deepcopy(payload)

    def create(self, part_ids: Iterable[str], options: Mapping[str, Any] | None = None) -> str:
        ids = list(dict.fromkeys(str(item) for item in part_ids if str(item)))
        if not ids:
            raise ValueError("A run needs at least one part")
        with self._lock:
            conflicts = {
                part_id: self._active_parts[part_id]
                for part_id in ids
                if part_id in self._active_parts
            }
            mutation_conflicts = {
                part_id: self._mutating_parts[part_id][1]
                for part_id in ids
                if part_id in self._mutating_parts
            }
            if conflicts or mutation_conflicts:
                raise RunConflictError(conflicts, mutation_conflicts)
            run_id = uuid4().hex
            stages = {part_id: self._new_stages() for part_id in ids}
            run = RunRecord(run_id, ids, dict(options or {}), stages=stages)
            self._runs[run_id] = run
            for part_id in ids:
                self._active_parts[part_id] = run_id
            self._append(
                run,
                {
                    "event": "run",
                    "status": "queued",
                    "message": f"Queued {len(ids)} part{'s' if len(ids) != 1 else ''}",
                    "part_ids": ids,
                },
            )
            while len(self._runs) > self._max_runs:
                oldest = next(
                    (
                        candidate
                        for candidate, record in self._runs.items()
                        if candidate != run_id and record.status in TERMINAL_RUN_STATUSES
                    ),
                    None,
                )
                if oldest is None:
                    break
                self._runs.pop(oldest, None)
            return run_id

    def start(self, run_id: str) -> None:
        with self._lock:
            run = self._require(run_id)
            run.status = "running"
            run.started_at = _utc_now()
            self._append(run, {"event": "run", "status": "running", "message": "Pipeline started"})

    def set_active_part(self, run_id: str, part_id: str) -> None:
        with self._lock:
            run = self._require(run_id)
            if part_id not in run.stages:
                raise KeyError(part_id)
            run.active_part_id = part_id
            self._append(
                run,
                {
                    "event": "part",
                    "part_id": part_id,
                    "status": "running",
                    "message": f"Running {part_id}",
                },
            )

    def update(
        self,
        run_id: str,
        part_id: str,
        stage: Any,
        status: Any = "running",
        message: str = "",
        *,
        cost: Any = None,
        elapsed: float | None = None,
        substage: str | None = None,
        details: Mapping[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            run = self._require(run_id)
            stage_id = _stage_id(stage)
            normalized = _status(status)
            state = run.stages.setdefault(part_id, self._new_stages())[stage_id]
            now = _utc_now()
            if normalized == "running" and state.started_at is None:
                state.started_at = now
            state.status = normalized
            state.message = str(message or state.message)
            if elapsed is not None:
                try:
                    state.elapsed = max(0.0, float(elapsed))
                except (TypeError, ValueError):
                    pass
            if normalized in {"pass", "flagged", "failed", "skipped"}:
                state.finished_at = now
            if details:
                state.details.update(deepcopy(dict(details)))
            if substage:
                state.details.setdefault("substages", {})[str(substage)] = {
                    "status": normalized,
                    "message": state.message,
                }
            self._part_stages[part_id] = deepcopy(run.stages[part_id])
            event: dict[str, Any] = {
                "event": "progress",
                "part_id": part_id,
                "stage": stage_id,
                "status": normalized,
                "message": state.message,
                "elapsed": state.elapsed,
            }
            if substage:
                event["substage"] = substage
            if cost is not None:
                event["cost"] = deepcopy(cost)
            if details:
                event["details"] = deepcopy(dict(details))
            if extra:
                for key, value in extra.items():
                    if key not in event and key not in {"run_id", "sequence"}:
                        event[key] = deepcopy(value)
            return self._append(run, event)

    def mark_part_stage(
        self, part_id: str, stage: str, status: str, message: str, **details: Any
    ) -> None:
        with self._lock:
            states = self._part_stages.setdefault(part_id, self._new_stages())
            item = states[_stage_id(stage)]
            item.status = _status(status)
            item.message = message
            item.details.update(details)
            now = _utc_now()
            if item.status == "running":
                item.started_at = item.started_at or now
            elif item.status in {"pass", "flagged", "failed", "skipped"}:
                item.finished_at = now

    def finish_part(self, run_id: str, part_id: str, result: Any = None) -> None:
        with self._lock:
            run = self._require(run_id)
            run.results[part_id] = deepcopy(result)
            self._part_stages[part_id] = deepcopy(run.stages[part_id])
            self._append(
                run,
                {
                    "event": "part",
                    "part_id": part_id,
                    "status": "completed",
                    "message": f"{part_id} complete",
                },
            )

    def fail_part(self, run_id: str, part_id: str, error: BaseException | str) -> None:
        with self._lock:
            run = self._require(run_id)
            message = str(error) or type(error).__name__
            run.errors.append({"part_id": part_id, "message": message})
            states = run.stages[part_id]
            active = next((item for item in states.values() if item.status == "running"), None)
            if active is None:
                active = next(
                    (item for item in states.values() if item.status == "queued"), states["S0"]
                )
            active.status = "failed"
            active.message = message
            active.finished_at = _utc_now()
            self._part_stages[part_id] = deepcopy(states)
            self._append(
                run,
                {
                    "event": "progress",
                    "part_id": part_id,
                    "stage": active.stage,
                    "status": "failed",
                    "message": message,
                },
            )

    def finish(self, run_id: str) -> str:
        with self._lock:
            run = self._require(run_id)
            failed_parts = {item.get("part_id", "") for item in run.errors if item.get("part_id")}
            for part_id, states in run.stages.items():
                if any(item.status == "failed" for item in states.values()):
                    failed_parts.add(part_id)
            for part_id, result in run.results.items():
                if isinstance(result, Mapping):
                    result_status = str(result.get("status", "")).upper()
                    if result_status == "FAILED" or result_status.startswith("FAILED_"):
                        failed_parts.add(part_id)
            flags = any(
                item.status in {"flagged", "skipped"}
                for states in run.stages.values()
                for item in states.values()
            )
            if len(failed_parts) == len(run.part_ids):
                run.status = "failed"
            elif failed_parts or run.errors or flags:
                run.status = "completed_with_flags"
            else:
                run.status = "completed"
            run.finished_at = _utc_now()
            for part_id in run.part_ids:
                if self._active_parts.get(part_id) == run_id:
                    self._active_parts.pop(part_id, None)
            self._append(
                run,
                {
                    "event": "complete",
                    "status": run.status,
                    "message": (
                        "Pipeline finished with open items"
                        if run.status == "completed_with_flags"
                        else "Pipeline finished"
                    ),
                    "errors": deepcopy(run.errors),
                },
            )
            return run.status

    def get(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            run = self._runs.get(run_id)
            return self._serialize(run) if run else None

    def events_after(self, run_id: str, sequence: int) -> tuple[list[dict[str, Any]], bool]:
        with self._lock:
            run = self._require(run_id)
            events = [deepcopy(item) for item in run.events if int(item["sequence"]) > sequence]
            return events, run.status in TERMINAL_RUN_STATUSES

    def part_stages(self, part_id: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            states = self._part_stages.get(part_id)
            if not states:
                return {}
            return {key: asdict(value) for key, value in states.items()}

    def active_run(self, part_id: str) -> str | None:
        """Return the run holding a part reservation, if any."""

        with self._lock:
            return self._active_parts.get(part_id)

    @contextmanager
    def mutation_lease(self, part_id: str, operation: str) -> Iterator[None]:
        """Reserve one part for an exclusive workspace mutation.

        Acquisition shares the same lock and reservation maps as ``create``, so
        exactly one of a pipeline run or a mutation can win without a TOCTOU
        window.  The registry lock itself is held only while changing ownership;
        the opaque token keeps release safe across long async route operations.
        """

        token = uuid4().hex
        operation = str(operation).strip() or "workspace mutation"
        with self._lock:
            active_run_id = self._active_parts.get(part_id)
            active_mutation = self._mutating_parts.get(part_id)
            if active_run_id is not None or active_mutation is not None:
                raise PartMutationConflictError(
                    part_id,
                    active_run_id=active_run_id,
                    active_mutation=active_mutation[1] if active_mutation else None,
                )
            self._mutating_parts[part_id] = (token, operation)
        try:
            yield
        finally:
            with self._lock:
                current = self._mutating_parts.get(part_id)
                if current is not None and current[0] == token:
                    self._mutating_parts.pop(part_id, None)

    def rename_part(self, old_id: str, new_id: str) -> None:
        with self._lock:
            if old_id in self._part_stages:
                self._part_stages[new_id] = self._part_stages.pop(old_id)

    def _require(self, run_id: str) -> RunRecord:
        try:
            return self._runs[run_id]
        except KeyError as exc:
            raise KeyError(f"Unknown run id {run_id}") from exc

    @staticmethod
    def _serialize(run: RunRecord) -> dict[str, Any]:
        payload = asdict(run)
        payload["terminal"] = run.status in TERMINAL_RUN_STATUSES
        return payload


registry = RunRegistry()


__all__ = [
    "STAGES",
    "STAGE_LABELS",
    "StageStatus",
    "PartMutationConflictError",
    "RunConflictError",
    "RunRegistry",
    "registry",
]
