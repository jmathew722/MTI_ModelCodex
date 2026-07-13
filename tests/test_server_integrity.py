from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from pipeline.config import Settings
from server.app import create_app
from server.sessions import registry


def _part(root: Path, name: str | None = None) -> tuple[str, Path]:
    part_id = name or f"Part_{uuid4().hex}"
    part = root / part_id
    for folder in ("input", "renders", "output"):
        (part / folder).mkdir(parents=True, exist_ok=True)
    (part / "input" / "drawing.pdf").write_bytes(b"drawing")
    return part_id, part


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _settings(root: Path) -> Settings:
    return Settings(
        parts_dir=root,
        anthropic_api_key=None,
        openai_api_key=None,
        enable_solidworks_build=False,
    )


def _state(status: str, *, stage_status: str = "pass") -> dict[str, object]:
    stages = {
        f"S{index}": {
            "status": stage_status,
            "message": f"S{index} persisted",
            "elapsed": float(index),
        }
        for index in range(8)
    }
    return {"status": status, "stages": stages}


def _wait_for_terminal(client: TestClient, run_id: str) -> dict[str, object]:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        payload = client.get(f"/api/runs/{run_id}").json()
        if payload.get("terminal"):
            return payload
        time.sleep(0.01)
    raise AssertionError(f"Run {run_id} did not finish")


def test_disk_status_requires_and_honors_pipeline_state(tmp_path: Path) -> None:
    part_id, part = _part(tmp_path)
    _write_json(part / "output" / f"{part_id}_extraction.json", {"features": [{}]})
    _write_json(part / "output" / f"{part_id}_build_plan.json", {"build_order": []})
    (part / "output" / "prevalidation.stl").write_bytes(b"artifact is not proof")

    app = create_app(settings=_settings(tmp_path), ui_dir=tmp_path / "ui")
    with TestClient(app) as client:
        awaiting = client.get(f"/api/parts/{part_id}/summary")
        assert awaiting.status_code == 200
        assert awaiting.json()["status"] == "AWAITING_RUN"
        assert client.get(f"/api/parts/{part_id}").json()["status"] == "AWAITING_RUN"

        failed = _state("FAILED")
        failed["stages"]["S5"]["status"] = "failed"  # type: ignore[index]
        _write_json(part / "output" / "pipeline_state.json", failed)

        summary = client.get(f"/api/parts/{part_id}/summary").json()
        descriptor = client.get(f"/api/parts/{part_id}").json()
        assert summary["status"] == "FAILED"
        assert descriptor["status"] == "FAILED"
        assert summary["stage_states"]["S5"]["status"] == "failed"
        assert summary["stage_states"]["S5"]["message"] == "S5 persisted"


def test_summary_counts_open_review_and_verification_flags(tmp_path: Path) -> None:
    part_id, part = _part(tmp_path)
    _write_json(part / "output" / "pipeline_state.json", _state("READY"))
    _write_json(
        part / "output" / "review_findings.json",
        {"findings": [{"finding_id": "F1", "severity": "critical"}]},
    )
    _write_json(
        part / "output" / f"{part_id}_feature_verification.json",
        {
            "status": "failed",
            "checks": [
                {"feature_id": "H1", "verdict": "WRONG_SIZE"},
                {"feature_id": "H2", "verdict": "UNMEASURABLE"},
                {"feature_id": "H3", "verdict": "OK"},
            ],
        },
    )

    app = create_app(settings=_settings(tmp_path), ui_dir=tmp_path / "ui")
    with TestClient(app) as client:
        response = client.get(f"/api/parts/{part_id}/summary")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "READY_WITH_OPEN_ITEMS"
    assert payload["flag_counts"] == {
        "critical": 1,
        "error": 1,
        "warning": 1,
        "info": 0,
    }
    assert payload["verification_flag_counts"] == {
        "critical": 0,
        "error": 1,
        "warning": 1,
        "info": 0,
    }


def test_duplicate_active_part_run_is_rejected(tmp_path: Path, monkeypatch) -> None:
    part_id, _ = _part(tmp_path)
    release = threading.Event()

    def blocking_run_part(**kwargs):
        assert kwargs["part_id"] == part_id
        release.wait(timeout=5)
        return {"status": "READY"}

    monkeypatch.setattr("pipeline.orchestrator.run_part", blocking_run_part)
    app = create_app(settings=_settings(tmp_path), ui_dir=tmp_path / "ui")
    with TestClient(app) as client:
        first = client.post("/api/run", json={"part_id": part_id})
        assert first.status_code == 202

        duplicate = client.post("/api/run", json={"part_id": part_id})
        assert duplicate.status_code == 409
        detail = duplicate.json()["detail"]
        assert detail["conflicts"] == {part_id: first.json()["run_id"]}

        release.set()
        assert _wait_for_terminal(client, first.json()["run_id"])["terminal"] is True


def test_parts_dir_override_is_passed_to_orchestrator(tmp_path: Path, monkeypatch) -> None:
    configured = tmp_path / "configured"
    override = tmp_path / "effective"
    part_id, _ = _part(override)
    captured: dict[str, Path] = {}

    def capture_run_part(**kwargs):
        captured["parts_dir"] = Path(kwargs["settings"].parts_dir).resolve()
        return {"status": "READY"}

    monkeypatch.setattr("pipeline.orchestrator.run_part", capture_run_part)
    app = create_app(
        settings=_settings(configured),
        parts_dir=override,
        ui_dir=tmp_path / "ui",
    )
    with TestClient(app) as client:
        response = client.post("/api/run", json={"part_id": part_id})
        assert response.status_code == 202
        _wait_for_terminal(client, response.json()["run_id"])

    assert captured["parts_dir"] == override.resolve()
    assert app.state.settings.parts_dir == override.resolve()


def test_api_run_id_is_propagated_to_orchestrator(tmp_path: Path, monkeypatch) -> None:
    part_id, _ = _part(tmp_path)
    captured: dict[str, object] = {}

    def capture_run_part(**kwargs):
        captured["run_id"] = kwargs["options"].get("run_id")
        kwargs["emit"](
            {
                "stage": "S0",
                "status": "pass",
                "message": "correlated",
                "run_id": kwargs["options"].get("run_id"),
            }
        )
        return {
            "status": "READY",
            "run_id": kwargs["options"].get("run_id"),
        }

    monkeypatch.setattr("pipeline.orchestrator.run_part", capture_run_part)
    app = create_app(settings=_settings(tmp_path), ui_dir=tmp_path / "ui")
    with TestClient(app) as client:
        response = client.post("/api/run", json={"part_id": part_id})
        assert response.status_code == 202
        api_run_id = response.json()["run_id"]
        terminal = _wait_for_terminal(client, api_run_id)

    assert captured["run_id"] == api_run_id
    assert terminal["results"][part_id]["run_id"] == api_run_id


def test_summary_cost_is_scoped_to_persisted_run(tmp_path: Path) -> None:
    part_id, part = _part(tmp_path)
    state = _state("READY")
    state["run_id"] = "current-run"
    _write_json(part / "output" / "pipeline_state.json", state)
    (part / "output" / "usage_log.txt").write_text(
        "timestamp\trun_id\tprovider\tstage\tmodel\tinput_tokens\tcached_input_tokens\toutput_tokens\tcost_usd\tcache_hit\tnote\n"
        "2026-01-01T00:00:00Z\told-run\topenai\tS2b\tm\t10\t0\t2\t1.25\t0\t\n"
        "2026-01-02T00:00:00Z\tcurrent-run\tanthropic\tS1\tm\t20\t0\t4\t2.5\t0\t\n",
        encoding="utf-8",
    )

    app = create_app(settings=_settings(tmp_path), ui_dir=tmp_path / "ui")
    with TestClient(app) as client:
        payload = client.get(f"/api/parts/{part_id}/summary").json()

    assert payload["cost"]["total_cost_usd"] == 2.5
    assert payload["cost"]["providers"]["openai"]["cost_usd"] == 0.0


def test_ui_promotes_only_hash_bound_s7_verified_final_stl(tmp_path: Path) -> None:
    part_id, part = _part(tmp_path)
    output = part / "output"
    state = _state("READY")
    state.update(part_id=part_id, run_id="run-current")
    _write_json(output / "pipeline_state.json", state)
    _write_json(output / "render_manifest.json", {"input_hash": "input-current"})
    _write_json(
        output / f"{part_id}_build_plan.json",
        {"deterministic_hash": "plan-current", "build_order": []},
    )
    final_part = output / f"{part_id}.SLDPRT"
    final_stl = output / f"{part_id}.STL"
    preview = output / "prevalidation.stl"
    final_part.write_bytes(b"final-part")
    final_stl.write_bytes(b"final-stl")
    preview.write_bytes(b"preview")

    app = create_app(settings=_settings(tmp_path), ui_dir=tmp_path / "ui")
    with TestClient(app) as client:
        unproven = client.get(f"/api/parts/{part_id}").json()
        unproven_summary = client.get(f"/api/parts/{part_id}/summary").json()

        assert unproven["model"] is None
        assert unproven_summary["artifacts"]["Model"] == []

        preview_record = {
            "path": preview.name,
            "sha256": _sha256(preview),
            "size_bytes": preview.stat().st_size,
            "provisional": True,
            "verification_status": "s5_passed",
        }
        _write_json(
            output / "cad_artifact_provenance.json",
            {
                "run_id": "run-current",
                "input_hash": "input-current",
                "build_plan_hash": "plan-current",
                "prevalidation_stl": preview_record,
            },
        )
        current_preview = client.get(f"/api/parts/{part_id}").json()
        assert current_preview["model"]["filename"] == "prevalidation.stl"
        assert current_preview["model_source"] == "Headless prevalidation"

        records = {
            "sldprt": {
                "path": final_part.name,
                "sha256": _sha256(final_part),
                "size_bytes": final_part.stat().st_size,
            },
            "stl": {
                "path": final_stl.name,
                "sha256": _sha256(final_stl),
                "size_bytes": final_stl.stat().st_size,
            },
        }
        _write_json(
            output / "cad_artifact_provenance.json",
            {
                "run_id": "run-current",
                "input_hash": "input-current",
                "build_plan_hash": "plan-current",
                "prevalidation_stl": preview_record,
                "artifacts": records,
                "final_stl": {
                    **records["stl"],
                    "verified": True,
                    "verification_status": "passed",
                },
            },
        )
        current = client.get(f"/api/parts/{part_id}").json()
        current_summary = client.get(f"/api/parts/{part_id}/summary").json()

        assert current["model"]["filename"] == final_stl.name
        assert current["model_source"] == "SolidWorks build"
        assert {item["filename"] for item in current_summary["artifacts"]["Model"]} == {
            final_part.name,
            final_stl.name,
            preview.name,
        }

        final_stl.write_bytes(b"tampered-after-verification")
        tampered = client.get(f"/api/parts/{part_id}").json()
        assert tampered["model"]["filename"] == "prevalidation.stl"


def test_active_run_blocks_every_part_workspace_mutation(tmp_path: Path) -> None:
    part_id, part = _part(tmp_path)
    original_spec = part / "must_meet_spec.txt"
    original_spec.write_text("original", encoding="utf-8")
    run_id = registry.create([part_id])
    app = create_app(settings=_settings(tmp_path), ui_dir=tmp_path / "ui")
    try:
        with TestClient(app) as client:
            responses = [
                client.post(
                    "/api/upload",
                    data={"part_name": part_id},
                    files={"files": ("new.pdf", b"new drawing", "application/pdf")},
                ),
                client.post("/api/convert-dwg", json={"part_id": part_id}),
                client.post("/api/convert-edrw", json={"part_id": part_id}),
                client.patch(f"/api/parts/{part_id}", json={"name": "Renamed"}),
                client.post(f"/api/parts/{part_id}/spec", json={"text": "changed"}),
            ]
    finally:
        registry.finish(run_id)

    assert all(response.status_code == 409 for response in responses)
    assert all(response.json()["detail"]["active_run_id"] == run_id for response in responses)
    assert original_spec.read_text(encoding="utf-8") == "original"
    assert not (part / "display_name.txt").exists()
    assert not (part / "input" / "new.pdf").exists()
