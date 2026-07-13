from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline.claude_extract import extract_drawing
from pipeline.codex_review import review_extraction
from pipeline.config import Settings


def test_existing_extraction_is_explicitly_reused_without_anthropic_key(tmp_path: Path) -> None:
    part = tmp_path / "PartA"
    output = part / "output"
    output.mkdir(parents=True)
    expected = {"part_id": "PartA", "features": [], "dimensions": []}
    (output / "PartA_extraction.json").write_text(json.dumps(expected), encoding="utf-8")
    result = extract_drawing(
        part,
        [tmp_path / "render.png"],
        reuse_existing=True,
        settings=Settings(parts_dir=tmp_path, anthropic_api_key=None, openai_api_key=None),
    )
    assert result == expected


def test_codex_review_skip_is_explicit_and_nonblocking(tmp_path: Path) -> None:
    part = tmp_path / "PartA"
    result = review_extraction(
        part,
        [],
        {"part_id": "PartA"},
        {"tokens": [], "status": "skipped"},
        settings=Settings(parts_dir=tmp_path, anthropic_api_key=None, openai_api_key=None),
    )
    assert result["status"] == "skipped"
    assert json.loads((part / "output" / "review_findings.json").read_text()) == []


def test_codex_review_logs_paid_response_before_parse_validation(tmp_path: Path) -> None:
    part = tmp_path / "PartA"

    class Responses:
        @staticmethod
        def parse(**kwargs):
            return SimpleNamespace(
                output_parsed=None,
                usage=SimpleNamespace(
                    input_tokens=100,
                    output_tokens=20,
                    input_tokens_details=SimpleNamespace(cached_tokens=0),
                ),
            )

    client = SimpleNamespace(responses=Responses())
    settings = Settings(
        parts_dir=tmp_path,
        anthropic_api_key=None,
        openai_api_key="test-key",
        codex_vision_input_usd_per_mtok=5,
        codex_vision_output_usd_per_mtok=30,
    )

    with pytest.raises(ValueError, match="no parsed structured output"):
        review_extraction(
            part,
            [],
            {"part_id": "PartA"},
            {"tokens": []},
            settings=settings,
            client=client,
            run_id="paid-run",
        )

    rows = (part / "output" / "usage_log.txt").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 2
    assert "paid-run\topenai\tS2b" in rows[1]
    assert "\t100\t0\t20\t" in rows[1]
