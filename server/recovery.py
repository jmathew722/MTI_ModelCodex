"""Startup recovery for pipeline state left nonterminal by a process exit."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Callable, Mapping, MutableMapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_NONTERMINAL_STATUSES = {"pending", "queued", "running"}
_INTERRUPTION_MESSAGE = "Pipeline interrupted by a server restart"

logger = logging.getLogger(__name__)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _normalized_status(value: Any) -> str:
    return str(value or "").strip().casefold()


def _atomic_write_json(path: Path, value: Mapping[str, Any]) -> None:
    """Replace one state file without exposing a partially written document."""

    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _mark_interrupted_record(
    record: MutableMapping[str, Any],
    *,
    timestamp: str,
    skipped: bool,
) -> None:
    previous_status = str(record.get("status") or "")
    previous_message = str(record.get("message") or "")
    record["status"] = "skipped" if skipped else "failed"
    record["message"] = (
        "Skipped because the pipeline was interrupted by a server restart"
        if skipped
        else _INTERRUPTION_MESSAGE
    )
    record["updated_at"] = timestamp
    record["finished_at"] = timestamp

    raw_details = record.get("details")
    interruption = {
        "kind": "server_restart",
        "previous_status": previous_status,
        "previous_message": previous_message,
        "reconciled_at": timestamp,
    }
    if isinstance(raw_details, Mapping):
        details = dict(raw_details)
        details["interruption"] = interruption
        record["details"] = details
    elif raw_details is None:
        record["details"] = {"interruption": interruption}
    else:
        # Do not discard an unexpected details value just to add recovery
        # metadata.  The stage-level field is still available for diagnosis.
        record["interruption"] = interruption


def _reconcile_stages(document: MutableMapping[str, Any], timestamp: str) -> None:
    raw_stages = document.get("stages")
    if not isinstance(raw_stages, MutableMapping):
        return

    stages = [
        raw_stage
        for _, raw_stage in sorted(raw_stages.items(), key=lambda item: str(item[0]))
        if isinstance(raw_stage, MutableMapping)
    ]
    has_running_stage = any(
        _normalized_status(raw_stage.get("status")) == "running" for raw_stage in stages
    )
    assigned_prestart_failure = False
    for raw_stage in stages:
        stage_status = _normalized_status(raw_stage.get("status"))
        if stage_status == "running":
            _mark_interrupted_record(raw_stage, timestamp=timestamp, skipped=False)
        elif stage_status in {"pending", "queued"}:
            # _RunState persists top-level "running" before it starts S0.  If
            # a crash lands in that narrow window, fail the first queued stage
            # so the board records where work stopped instead of showing an
            # unexplained failed run with every stage skipped.
            fail_before_start = not has_running_stage and not assigned_prestart_failure
            _mark_interrupted_record(
                raw_stage,
                timestamp=timestamp,
                skipped=not fail_before_start,
            )
            assigned_prestart_failure = assigned_prestart_failure or fail_before_start
        else:
            # Passing, flagged, failed, and already-skipped stages are evidence
            # from work that actually finished; leave every field untouched.
            continue

        raw_substages = raw_stage.get("substages")
        if not isinstance(raw_substages, MutableMapping):
            continue
        for raw_substage in raw_substages.values():
            if not isinstance(raw_substage, MutableMapping):
                continue
            substage_status = _normalized_status(raw_substage.get("status"))
            if substage_status == "running":
                _mark_interrupted_record(raw_substage, timestamp=timestamp, skipped=False)
            elif substage_status in {"pending", "queued"}:
                _mark_interrupted_record(raw_substage, timestamp=timestamp, skipped=True)


def reconcile_stale_pipeline_states(
    parts_root: str | Path,
    *,
    is_part_active: Callable[[str], bool] | None = None,
) -> list[str]:
    """Fail stale nonterminal state files and return reconciled part ids.

    A state is stale only when its top-level status is a known nonterminal
    value and the in-process registry does not own that part.  Invalid files,
    terminal states, symlinked workspaces, and files that cannot be read or
    atomically replaced are left untouched so one damaged part cannot prevent
    the local server from starting.
    """

    root = Path(parts_root).expanduser().resolve()
    if not root.is_dir():
        return []
    try:
        candidates = sorted(root.iterdir(), key=lambda item: item.name.casefold())
    except OSError:
        logger.warning("Could not scan the parts directory for stale pipeline states")
        return []

    reconciled: list[str] = []
    for part_dir in candidates:
        try:
            if part_dir.is_symlink() or not part_dir.is_dir():
                continue
            resolved_part = part_dir.resolve(strict=True)
            if resolved_part.parent != root:
                continue
            output_dir = resolved_part / "output"
            if output_dir.is_symlink() or not output_dir.is_dir():
                continue
            resolved_output = output_dir.resolve(strict=True)
            if resolved_output.parent != resolved_part:
                continue
            state_path = resolved_output / "pipeline_state.json"
            if state_path.is_symlink() or not state_path.is_file():
                continue
            if is_part_active is not None and is_part_active(part_dir.name):
                continue
            with state_path.open("r", encoding="utf-8") as handle:
                document = json.load(handle)
            if not isinstance(document, MutableMapping):
                continue
            previous_status = _normalized_status(document.get("status"))
            if previous_status not in _NONTERMINAL_STATUSES:
                continue

            timestamp = _utc_now()
            _reconcile_stages(document, timestamp)
            document["status"] = "FAILED"
            document["updated_at"] = timestamp
            document["finished_at"] = timestamp
            interruption = {
                "kind": "server_restart",
                "message": _INTERRUPTION_MESSAGE,
                "previous_status": previous_status,
                "reconciled_at": timestamp,
            }
            if "interruption" in document:
                interruption["previous_interruption"] = document["interruption"]
            document["interruption"] = interruption
            _atomic_write_json(state_path, document)
            reconciled.append(part_dir.name)
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            logger.warning(
                "Could not reconcile stale pipeline state for %s",
                part_dir.name,
                exc_info=True,
            )
    return reconciled


__all__ = ["reconcile_stale_pipeline_states"]
