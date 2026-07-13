from __future__ import annotations

from pathlib import Path

from pipeline.usage_log import UsageRecord, append_usage, summarize_usage


def test_summarize_usage_can_filter_one_run_without_losing_history(tmp_path: Path) -> None:
    log_path = tmp_path / "usage_log.txt"
    append_usage(
        log_path,
        UsageRecord(
            provider="anthropic",
            stage="S1",
            model="claude-test",
            input_tokens=100,
            output_tokens=20,
            cost_usd=0.01,
            run_id="run-a",
        ),
    )
    append_usage(
        log_path,
        UsageRecord(
            provider="openai",
            stage="S2b",
            model="codex-test",
            input_tokens=300,
            output_tokens=40,
            cost_usd=0.03,
            run_id="run-b",
        ),
    )
    append_usage(
        log_path,
        UsageRecord(
            provider="openai",
            stage="S4",
            model="codex-test",
            input_tokens=50,
            output_tokens=10,
            cost_usd=0.005,
            run_id="run-a",
        ),
    )

    current = summarize_usage(log_path, run_id="run-a")
    historical = summarize_usage(log_path)

    assert current["records"] == 2
    assert current["providers"]["anthropic"]["input_tokens"] == 100
    assert current["providers"]["openai"]["input_tokens"] == 50
    assert current["total_cost_usd"] == 0.015
    assert historical["records"] == 3
    assert historical["total_cost_usd"] == 0.045


def test_summarize_usage_unknown_run_is_an_empty_summary(tmp_path: Path) -> None:
    log_path = tmp_path / "usage_log.txt"
    append_usage(
        log_path,
        UsageRecord(
            provider="anthropic",
            stage="S1",
            model="claude-test",
            input_tokens=10,
            cost_usd=0.001,
            run_id="known",
        ),
    )

    summary = summarize_usage(log_path, run_id="unknown")

    assert summary["records"] == 0
    assert summary["total_cost_usd"] == 0.0
    assert summary["providers"]["anthropic"]["input_tokens"] == 0
