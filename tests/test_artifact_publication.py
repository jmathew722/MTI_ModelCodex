from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

from starlette.testclient import TestClient

from pipeline.config import Settings
from server.app import create_app


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _plan_hash(plan: dict[str, object]) -> str:
    payload = dict(plan)
    payload.pop("deterministic_hash", None)
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def _approved_workspace(root: Path, part_id: str = "ApprovedPlate") -> tuple[Path, bytes]:
    part = root / part_id
    for name in ("input", "renders", "output"):
        (part / name).mkdir(parents=True, exist_ok=True)
    output = part / "output"
    macro_dir = output / "macros"
    macro_dir.mkdir()
    source_name = "02_BASE_base.vba"
    source = b"Option Explicit\nPublic Sub D2P_BASE()\nEnd Sub\n"
    manifest = {
        "part_id": part_id,
        "files": [
            {
                "name": source_name,
                "role": "deterministic_feature",
                "canonical_sha256": hashlib.sha256(source).hexdigest(),
            }
        ],
    }
    (macro_dir / source_name).write_bytes(source)
    _write_json(macro_dir / "manifest.json", manifest)

    input_hash = "a" * 64
    run_id = "run-approved"
    plan: dict[str, object] = {
        "part_id": part_id,
        "envelope": {"width": 4.0, "height": 3.0, "thickness": 0.5},
        "build_order": [],
        "deterministic_hash": None,
    }
    plan["deterministic_hash"] = _plan_hash(plan)
    manifest["run_id"] = run_id
    manifest["build_plan_hash"] = plan["deterministic_hash"]
    _write_json(macro_dir / "manifest.json", manifest)
    _write_json(output / "render_manifest.json", {"input_hash": input_hash})
    _write_json(output / f"{part_id}_build_plan.json", plan)
    _write_json(
        output / f"{part_id}_audit_report.json",
        {
            "status": "pass",
            "static_audit": {"status": "pass"},
            "echo_check": {"status": "pass"},
            "emission_invariants": {"status": "pass"},
        },
    )
    _write_json(output / "codex_macro_review.json", {"status": "skipped"})

    archive_path = output / f"{part_id}_macros.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(source_name, source)
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("README.md", "Approved deterministic macro package\n")
    archive_bytes = archive_path.read_bytes()
    _write_json(
        output / "pipeline_state.json",
        {
            "part_id": part_id,
            "run_id": run_id,
            "status": "READY_WITH_OPEN_ITEMS",
            "cad_provenance_context": {
                "run_id": run_id,
                "input_hash": input_hash,
                "build_plan_hash": plan["deterministic_hash"],
            },
            "stages": {
                "S4": {
                    "status": "flagged",
                    "details": {"archive": str(archive_path.resolve())},
                }
            },
        },
    )
    return part, archive_bytes


def _client(root: Path) -> TestClient:
    settings = Settings(
        parts_dir=root,
        anthropic_api_key=None,
        openai_api_key=None,
        enable_solidworks_build=False,
    )
    return TestClient(create_app(settings=settings, ui_dir=root / "ui"))


def test_only_approved_immutable_macro_archive_is_published(tmp_path: Path) -> None:
    part_id = "ApprovedPlate"
    part, archive_bytes = _approved_workspace(tmp_path, part_id)

    with _client(tmp_path) as client:
        summary = client.get(f"/api/parts/{part_id}/summary")
        virtual = client.get(f"/api/parts/{part_id}/artifact/macros.zip")
        physical = client.get(f"/api/parts/{part_id}/artifact/{part_id}_macros.zip")
        individual = client.get(f"/api/parts/{part_id}/artifact/macros/02_BASE_base.vba")

    assert summary.status_code == 200
    artifacts = summary.json()["artifacts"]
    assert [item["artifact"] for item in artifacts["Macros"]] == ["macros.zip"]
    assert all(
        item["artifact"] != f"{part_id}_macros.zip"
        for group in artifacts.values()
        for item in group
    )
    assert virtual.status_code == 200
    assert virtual.content == archive_bytes
    assert physical.status_code == 200
    assert physical.content == archive_bytes
    assert individual.status_code == 404
    assert (part / "output" / "macros" / "02_BASE_base.vba").is_file()

    # Advisory model concerns remain visible but cannot overrule the passing
    # deterministic static, echo, and invariant gates.
    _write_json(part / "output" / "codex_macro_review.json", {"status": "flagged"})
    (part / "output" / f"{part_id}_macros.zip").touch()
    with _client(tmp_path) as client:
        assert client.get(f"/api/parts/{part_id}/artifact/macros.zip").status_code == 200


def test_failed_partial_and_stale_macro_outputs_are_not_downloadable(tmp_path: Path) -> None:
    part_id = "RejectedPlate"
    part, _ = _approved_workspace(tmp_path, part_id)
    output = part / "output"

    state_path = output / "pipeline_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["stages"]["S4"]["status"] = "failed"
    _write_json(state_path, state)
    with _client(tmp_path) as client:
        assert client.get(f"/api/parts/{part_id}/summary").json()["artifacts"]["Macros"] == []
        assert client.get(f"/api/parts/{part_id}/artifact/macros.zip").status_code == 404
        assert client.get(f"/api/parts/{part_id}/artifact/{part_id}_macros.zip").status_code == 404

    state["stages"]["S4"]["status"] = "pass"
    _write_json(state_path, state)
    _write_json(output / "render_manifest.json", {"input_hash": "newer-input"})
    with _client(tmp_path) as client:
        assert client.get(f"/api/parts/{part_id}/artifact/macros.zip").status_code == 404

    _write_json(output / "render_manifest.json", {"input_hash": "a" * 64})
    archive_path = output / f"{part_id}_macros.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("02_BASE_base.vba", "tampered")
        archive.writestr(
            "manifest.json",
            (output / "macros" / "manifest.json").read_text(encoding="utf-8"),
        )
        archive.writestr("README.md", "partial")
    with _client(tmp_path) as client:
        assert client.get(f"/api/parts/{part_id}/artifact/macros.zip").status_code == 404


def test_live_partial_macro_directory_is_never_treated_as_a_package(tmp_path: Path) -> None:
    part_id = "PartialPlate"
    part = tmp_path / part_id
    macro_dir = part / "output" / "macros"
    macro_dir.mkdir(parents=True)
    (part / "input").mkdir()
    (part / "renders").mkdir()
    (macro_dir / "02_partial.vba").write_text("Option Explicit\n", encoding="utf-8")
    _write_json(
        part / "output" / "pipeline_state.json",
        {"part_id": part_id, "run_id": "partial", "stages": {"S4": {"status": "running"}}},
    )

    with _client(tmp_path) as client:
        summary = client.get(f"/api/parts/{part_id}/summary")
        package = client.get(f"/api/parts/{part_id}/artifact/macros.zip")
        source = client.get(f"/api/parts/{part_id}/artifact/macros/02_partial.vba")

    assert summary.json()["artifacts"]["Macros"] == []
    assert package.status_code == 404
    assert source.status_code == 404


def test_archive_manifest_must_match_current_run_and_build_plan(tmp_path: Path) -> None:
    for part_id, key, stale_value in (
        ("StaleRun", "run_id", "older-run"),
        ("StalePlan", "build_plan_hash", "f" * 64),
    ):
        part, _ = _approved_workspace(tmp_path, part_id)
        archive_path = part / "output" / f"{part_id}_macros.zip"
        with zipfile.ZipFile(archive_path) as archive:
            entries = {item.filename: archive.read(item) for item in archive.infolist()}
        manifest = json.loads(entries["manifest.json"].decode("utf-8"))
        manifest[key] = stale_value
        entries["manifest.json"] = json.dumps(manifest).encode("utf-8")
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, payload in entries.items():
                archive.writestr(name, payload)

        with _client(tmp_path) as client:
            assert client.get(f"/api/parts/{part_id}/artifact/macros.zip").status_code == 404
