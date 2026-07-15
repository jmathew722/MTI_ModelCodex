"""Shared build-step disposition policy for geometry-producing stages."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_BUILDABLE_DISPOSITIONS = frozenset({"BUILT", "BUILT_WITH_DERIVED_VALUE"})
_EXCLUDED_DISPOSITIONS = frozenset({"EXCLUDED_INCOMPLETE", "PHANTOM_RECLASSIFIED"})


def _is_true(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().casefold() in {"1", "true", "yes", "on"}


def step_exclusion_reason(step: Mapping[str, Any]) -> str | None:
    """Return why a step must not produce or require geometry, if excluded."""

    if _is_true(step.get("needs_human_input")):
        return "needs_human_input is true"
    raw = step.get("disposition")
    disposition = str(getattr(raw, "value", raw) or "").strip().upper()
    if not disposition or disposition in _BUILDABLE_DISPOSITIONS:
        return None
    if disposition in _EXCLUDED_DISPOSITIONS:
        return f"build-plan disposition is {disposition}"
    return f"build-plan disposition {disposition!r} is not recognized as buildable"


def is_buildable_step(step: Mapping[str, Any]) -> bool:
    return step_exclusion_reason(step) is None


__all__ = ["is_buildable_step", "step_exclusion_reason"]
