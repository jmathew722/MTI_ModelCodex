from __future__ import annotations

import json
from pathlib import Path

from pipeline.arbitration import arbitrate_findings
from pipeline.config import Settings
from pipeline.io_utils import read_json
from pipeline.model_contracts import ArbitrationResponse
from pipeline.schema import Dimension, DrawingExtraction


def test_arbitration_retires_stale_amended_file_and_keeps_raw_immutable(
    tmp_path: Path,
) -> None:
    part = tmp_path / "AuditPlate"
    output = part / "output"
    output.mkdir(parents=True)
    raw_path = output / "AuditPlate_extraction.json"
    raw_bytes = b'{"part_id":"AuditPlate","features":[]}\n'
    raw_path.write_bytes(raw_bytes)
    stale_path = output / "AuditPlate_extraction_amended.json"
    stale_path.write_text('{"part_id":"STALE"}\n', encoding="utf-8")
    extraction = {"part_id": "AuditPlate", "features": []}
    settings = Settings(
        parts_dir=tmp_path,
        anthropic_api_key=None,
        openai_api_key=None,
    )

    active, log = arbitrate_findings(
        part,
        [],
        extraction,
        [],
        settings=settings,
        run_id="current-run",
    )

    assert active == extraction
    assert raw_path.read_bytes() == raw_bytes
    assert not stale_path.exists()
    assert log["active_extraction_artifact"] == raw_path.name
    assert log["amended_extraction_artifact"] is None
    assert log["stale_amended_removed"] is True
    assert read_json(output / "arbitration_log.json") == log


def test_skipped_arbitration_does_not_leave_a_prior_amendment_active(tmp_path: Path) -> None:
    part = tmp_path / "AuditPlate"
    output = part / "output"
    output.mkdir(parents=True)
    stale_path = output / "AuditPlate_extraction_amended.json"
    stale_path.write_text('{"part_id":"STALE"}\n', encoding="utf-8")
    settings = Settings(parts_dir=tmp_path, anthropic_api_key=None, openai_api_key=None)

    _, log = arbitrate_findings(
        part,
        [],
        {"part_id": "AuditPlate"},
        [{"id": "RV-1", "target_id": "D1"}],
        max_rounds=2,
        settings=settings,
        run_id="current-run",
    )

    assert not stale_path.exists()
    assert log["status"] == "skipped"
    assert log["active_extraction_artifact"] == "AuditPlate_extraction.json"
    assert log["residual_findings"][0]["resolution"] == "unresolved"


def test_validated_current_amendment_becomes_the_active_artifact(
    tmp_path: Path, monkeypatch
) -> None:
    part = tmp_path / "AuditPlate"
    output = part / "output"
    output.mkdir(parents=True)
    extraction = DrawingExtraction(
        part_id="AuditPlate",
        dimensions=[Dimension(dimension_id="D1", kind="linear", value=4.0)],
    ).model_dump(mode="json")
    raw_path = output / "AuditPlate_extraction.json"
    raw_path.write_text(json.dumps(extraction, sort_keys=True) + "\n", encoding="utf-8")
    raw_bytes = raw_path.read_bytes()
    monkeypatch.setattr(
        "pipeline.arbitration._call_round",
        lambda *args, **kwargs: ArbitrationResponse.model_validate(
            {
                "rulings": [
                    {
                        "finding_id": "RV-1",
                        "ruling": "amend",
                        "target_id": "D1",
                        "field": "value",
                        "amended_value": 4.5,
                        "reasoning": "The focused crop resolves the final glyph as 5.",
                    }
                ]
            }
        ),
    )
    settings = Settings(
        parts_dir=tmp_path,
        anthropic_api_key="test-key",
        openai_api_key=None,
    )

    amended, log = arbitrate_findings(
        part,
        [],
        extraction,
        [{"id": "RV-1", "target_id": "D1", "field": "value"}],
        max_rounds=1,
        settings=settings,
        client=object(),
        run_id="current-run",
    )

    amended_path = output / "AuditPlate_extraction_amended.json"
    assert amended["dimensions"][0]["value"] == 4.5
    assert read_json(amended_path)["dimensions"][0]["value"] == 4.5
    assert raw_path.read_bytes() == raw_bytes
    assert log["active_extraction_artifact"] == amended_path.name
    assert log["amended_extraction_artifact"] == amended_path.name


def test_arbitration_cannot_escape_finding_target_or_field(tmp_path: Path, monkeypatch) -> None:
    part = tmp_path / "AuditPlate"
    output = part / "output"
    output.mkdir(parents=True)
    extraction = DrawingExtraction(
        part_id="AuditPlate",
        dimensions=[
            Dimension(dimension_id="D1", kind="linear", value=4.0),
            Dimension(dimension_id="D2", kind="linear", value=8.0),
        ],
    ).model_dump(mode="json")
    monkeypatch.setattr(
        "pipeline.arbitration._call_round",
        lambda *args, **kwargs: ArbitrationResponse.model_validate(
            {
                "rulings": [
                    {
                        "finding_id": "RV-1",
                        "ruling": "amend",
                        "target_id": "D2",
                        "field": "value",
                        "amended_value": 99.0,
                        "reasoning": "Attempted out-of-scope amendment.",
                    }
                ]
            }
        ),
    )
    settings = Settings(parts_dir=tmp_path, anthropic_api_key="test-key", openai_api_key=None)

    amended, log = arbitrate_findings(
        part,
        [],
        extraction,
        [{"id": "RV-1", "target_id": "D1", "field": "value"}],
        max_rounds=1,
        settings=settings,
        client=object(),
        run_id="current-run",
    )

    assert amended == extraction
    assert [item["value"] for item in amended["dimensions"]] == [4.0, 8.0]
    assert log["status"] == "flagged"
    assert "differs" in log["rounds"][0]["rulings"][0]["scope_error"]


def test_arbitration_cannot_create_an_unscoped_field(tmp_path: Path, monkeypatch) -> None:
    part = tmp_path / "AuditPlate"
    (part / "output").mkdir(parents=True)
    extraction = DrawingExtraction(
        part_id="AuditPlate",
        dimensions=[Dimension(dimension_id="D1", kind="linear", value=4.0)],
    ).model_dump(mode="json")
    monkeypatch.setattr(
        "pipeline.arbitration._call_round",
        lambda *args, **kwargs: ArbitrationResponse.model_validate(
            {
                "rulings": [
                    {
                        "finding_id": "RV-1",
                        "ruling": "amend",
                        "target_id": "D1",
                        "field": "invented.value",
                        "amended_value": 99.0,
                        "reasoning": "Attempted field creation.",
                    }
                ]
            }
        ),
    )
    settings = Settings(parts_dir=tmp_path, anthropic_api_key="test-key", openai_api_key=None)

    amended, log = arbitrate_findings(
        part,
        [],
        extraction,
        [{"id": "RV-1", "target_id": "D1", "field": "invented.value"}],
        max_rounds=1,
        settings=settings,
        client=object(),
        run_id="current-run",
    )

    assert amended == extraction
    assert "invented" not in amended["dimensions"][0]
    assert "does not exist" in log["rounds"][0]["rulings"][0]["scope_error"]
