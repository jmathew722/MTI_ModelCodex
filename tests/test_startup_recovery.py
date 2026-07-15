from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from starlette.testclient import TestClient

from pipeline.config import Settings
from server.app import create_app
from server.sessions import registry


def _settings(root: Path) -> Settings:
    return Settings(
        parts_dir=root,
        anthropic_api_key=None,
        openai_api_key=None,
        enable_solidworks_build=False,
    )


def _part(root: Path, part_id: str) -> Path:
    part = root / part_id
    for folder in ("input", "renders", "output"):
        (part / folder).mkdir(parents=True, exist_ok=True)
    (part / "input" / "drawing.pdf").write_bytes(b"drawing")
    return part


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def test_startup_marks_stale_running_state_failed_without_losing_stage_evidence(
    tmp_path: Path,
) -> None:
    part_id = "Restarted_Part"
    state_path = _part(tmp_path, part_id) / "output" / "pipeline_state.json"
    state = {
        "part_id": part_id,
        "run_id": "crashed-run",
        "status": "running",
        "started_at": "2026-07-15T12:00:00+00:00",
        "updated_at": "2026-07-15T12:01:00+00:00",
        "options": {"strict_gate": True},
        "custom_evidence": {"artifact_epoch_ns": 12345},
        "stages": {
            "S0": {
                "status": "pass",
                "message": "Inputs normalized",
                "elapsed": 1.25,
                "details": {"input_hash": "preserved-hash"},
            },
            "S1": {
                "status": "running",
                "message": "Extracting drawing evidence",
                "elapsed": 2.5,
                "details": {"provider": "anthropic"},
                "substages": {
                    "S1a": {"status": "pass", "message": "Tile one complete"},
                    "S1b": {"status": "running", "message": "Reading tile two"},
                },
            },
            "S2": {"status": "queued", "message": "Waiting", "elapsed": 0.0},
            "S3": {
                "status": "failed",
                "message": "Previously recorded engineering failure",
                "elapsed": 0.5,
                "details": {"finding": "preserve-me"},
            },
        },
    }
    completed_stage = deepcopy(state["stages"]["S0"])
    failed_stage = deepcopy(state["stages"]["S3"])
    _write_json(state_path, state)

    app = create_app(settings=_settings(tmp_path), ui_dir=tmp_path / "ui")
    with TestClient(app) as client:
        assert app.state.reconciled_pipeline_states == [part_id]
        summary = client.get(f"/api/parts/{part_id}/summary")

    assert summary.status_code == 200
    assert summary.json()["status"] == "FAILED"
    recovered = json.loads(state_path.read_text(encoding="utf-8"))
    assert recovered["status"] == "FAILED"
    assert recovered["run_id"] == "crashed-run"
    assert recovered["options"] == {"strict_gate": True}
    assert recovered["custom_evidence"] == {"artifact_epoch_ns": 12345}
    assert recovered["interruption"]["kind"] == "server_restart"
    assert recovered["interruption"]["previous_status"] == "running"
    assert recovered["finished_at"] == recovered["interruption"]["reconciled_at"]

    assert recovered["stages"]["S0"] == completed_stage
    assert recovered["stages"]["S3"] == failed_stage
    interrupted = recovered["stages"]["S1"]
    assert interrupted["status"] == "failed"
    assert interrupted["elapsed"] == 2.5
    assert interrupted["details"]["provider"] == "anthropic"
    assert interrupted["details"]["interruption"]["previous_message"] == (
        "Extracting drawing evidence"
    )
    assert interrupted["substages"]["S1a"] == {
        "status": "pass",
        "message": "Tile one complete",
    }
    assert interrupted["substages"]["S1b"]["status"] == "failed"
    assert (
        interrupted["substages"]["S1b"]["details"]["interruption"]["previous_message"]
        == "Reading tile two"
    )
    assert recovered["stages"]["S2"]["status"] == "skipped"
    assert recovered["stages"]["S2"]["details"]["interruption"]["previous_status"] == ("queued")

    first_recovery = state_path.read_bytes()
    second_app = create_app(settings=_settings(tmp_path), ui_dir=tmp_path / "ui")
    with TestClient(second_app):
        assert second_app.state.reconciled_pipeline_states == []
    assert state_path.read_bytes() == first_recovery


def test_startup_failure_before_first_stage_marks_s0_failed_and_later_stages_skipped(
    tmp_path: Path, monkeypatch
) -> None:
    part_id = "Restarted_Before_S0"
    state_path = _part(tmp_path, part_id) / "output" / "pipeline_state.json"
    _write_json(
        state_path,
        {
            "part_id": part_id,
            "run_id": "pre-s0-crash",
            "status": "running",
            "stages": {
                "S0": {"status": "queued", "message": "Waiting", "elapsed": 0.0},
                "S1": {"status": "queued", "message": "Waiting", "elapsed": 0.0},
                "S2": {"status": "queued", "message": "Waiting", "elapsed": 0.0},
            },
        },
    )

    # Exercise the production startup path, where settings are resolved lazily
    # by the lifespan rather than injected into create_app.
    monkeypatch.setattr("pipeline.config.get_settings", lambda: _settings(tmp_path))
    app = create_app(ui_dir=tmp_path / "ui")
    with TestClient(app):
        assert app.state.reconciled_pipeline_states == [part_id]

    recovered = json.loads(state_path.read_text(encoding="utf-8"))
    assert recovered["status"] == "FAILED"
    assert recovered["stages"]["S0"]["status"] == "failed"
    assert recovered["stages"]["S1"]["status"] == "skipped"
    assert recovered["stages"]["S2"]["status"] == "skipped"


def test_startup_leaves_terminal_invalid_and_in_process_active_states_untouched(
    tmp_path: Path,
) -> None:
    terminal_path = _part(tmp_path, "Terminal_Part") / "output" / "pipeline_state.json"
    terminal = {
        "status": "READY",
        "run_id": "finished-run",
        # A contradictory old stage must not make a terminal record stale.
        "stages": {"S7": {"status": "running", "message": "historical evidence"}},
    }
    _write_json(terminal_path, terminal)
    terminal_bytes = terminal_path.read_bytes()

    invalid_path = _part(tmp_path, "Invalid_Part") / "output" / "pipeline_state.json"
    invalid_path.write_text("{not valid json", encoding="utf-8")
    invalid_bytes = invalid_path.read_bytes()

    active_id = "Active_In_Process_Part"
    active_path = _part(tmp_path, active_id) / "output" / "pipeline_state.json"
    active = {
        "status": "running",
        "run_id": "live-registry-run",
        "stages": {"S0": {"status": "running", "message": "Still owned"}},
    }
    _write_json(active_path, active)
    active_bytes = active_path.read_bytes()
    registry_run_id = registry.create([active_id])

    app = create_app(settings=_settings(tmp_path), ui_dir=tmp_path / "ui")
    try:
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
            assert app.state.reconciled_pipeline_states == []
    finally:
        registry.finish(registry_run_id)

    assert terminal_path.read_bytes() == terminal_bytes
    assert invalid_path.read_bytes() == invalid_bytes
    assert active_path.read_bytes() == active_bytes
