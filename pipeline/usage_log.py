"""Concurrency-safe provider usage and cost accounting."""

from __future__ import annotations

import csv
import threading
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pipeline.config import Settings, get_settings

_LOCK = threading.Lock()
_FIELDS = [
    "timestamp",
    "run_id",
    "provider",
    "stage",
    "model",
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "cost_usd",
    "cache_hit",
    "note",
]


@dataclass(slots=True)
class UsageRecord:
    provider: str
    stage: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    cost_usd: float = 0.0
    cache_hit: bool = False
    note: str = ""
    run_id: str = ""
    timestamp: str = ""

    def __post_init__(self) -> None:
        if not self.timestamp:
            self.timestamp = datetime.now(UTC).isoformat()


def _get(value: Any, name: str, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, dict):
        raw = value.get(name, default)
    else:
        raw = getattr(value, name, default)
    return int(raw or 0)


def usage_from_response(response: Any, provider: str) -> tuple[int, int, int]:
    usage = getattr(response, "usage", None)
    if provider == "anthropic":
        return (
            _get(usage, "input_tokens"),
            _get(usage, "output_tokens"),
            _get(usage, "cache_read_input_tokens"),
        )
    details = getattr(usage, "input_tokens_details", None)
    cached = _get(details, "cached_tokens")
    return _get(usage, "input_tokens"), _get(usage, "output_tokens"), cached


def calculate_cost(
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
    settings: Settings | None = None,
) -> float:
    settings = settings or get_settings()
    if provider == "anthropic":
        input_rate = settings.claude_input_usd_per_mtok
        output_rate = settings.claude_output_usd_per_mtok
        cache_rate = input_rate * 0.1
    elif model == settings.codex_vision_model:
        input_rate = settings.codex_vision_input_usd_per_mtok
        output_rate = settings.codex_vision_output_usd_per_mtok
        cache_rate = input_rate * 0.1
    else:
        input_rate = settings.codex_input_usd_per_mtok
        output_rate = settings.codex_output_usd_per_mtok
        cache_rate = input_rate * 0.1
    uncached = max(0, input_tokens - cached_input_tokens)
    return round(
        (uncached * input_rate + cached_input_tokens * cache_rate + output_tokens * output_rate)
        / 1_000_000,
        8,
    )


def record_response(
    log_path: Path,
    response: Any,
    *,
    provider: str,
    stage: str,
    model: str,
    run_id: str = "",
    note: str = "",
    settings: Settings | None = None,
) -> UsageRecord:
    input_tokens, output_tokens, cached_tokens = usage_from_response(response, provider)
    record = UsageRecord(
        provider=provider,
        stage=stage,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached_tokens,
        cost_usd=calculate_cost(
            provider, model, input_tokens, output_tokens, cached_tokens, settings
        ),
        run_id=run_id,
        note=note,
    )
    append_usage(log_path, record)
    return record


def record_cache_hit(
    log_path: Path, provider: str, stage: str, model: str, run_id: str = ""
) -> None:
    append_usage(
        log_path,
        UsageRecord(
            provider=provider,
            stage=stage,
            model=model,
            cache_hit=True,
            note="served from cache",
            run_id=run_id,
        ),
    )


def append_usage(log_path: Path, record: UsageRecord) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        exists = log_path.exists() and log_path.stat().st_size > 0
        with log_path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=_FIELDS, delimiter="\t")
            if not exists:
                writer.writeheader()
            row = asdict(record)
            row["cost_usd"] = f"{record.cost_usd:.8f}"
            row["cache_hit"] = "1" if record.cache_hit else "0"
            writer.writerow(row)


def summarize_usage(log_path: Path, run_id: str | None = None) -> dict[str, Any]:
    """Summarize all usage, or only records belonging to one pipeline run."""

    summary: dict[str, Any] = {
        "providers": {
            "anthropic": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
            "openai": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
        },
        "total_cost_usd": 0.0,
        "records": 0,
    }
    if not log_path.is_file():
        return summary
    with log_path.open("r", newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            if run_id is not None and row.get("run_id", "") != run_id:
                continue
            provider = row.get("provider", "")
            if provider not in summary["providers"]:
                summary["providers"][provider] = {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                }
            bucket = summary["providers"][provider]
            bucket["input_tokens"] += int(row.get("input_tokens") or 0)
            bucket["output_tokens"] += int(row.get("output_tokens") or 0)
            bucket["cost_usd"] += float(row.get("cost_usd") or 0)
            summary["records"] += 1
    summary["total_cost_usd"] = round(
        sum(item["cost_usd"] for item in summary["providers"].values()), 8
    )
    for item in summary["providers"].values():
        item["cost_usd"] = round(item["cost_usd"], 8)
    return summary
