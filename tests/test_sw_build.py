from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest

from pipeline.schema import BuildPlan
from pipeline.sequencer import deterministic_hash
from pipeline.sw_build import (
    SolidWorksSettings,
    _run_macro,
    current_cad_artifact,
    mark_cad_artifact_verification,
    retire_prior_cad_artifacts,
    run_solidworks_build,
)


class _OwnershipProbeApp:
    def __init__(self, process_id: int | None) -> None:
        self.process_id = process_id
        self.StartupProcessCompleted = True
        self.visible_writes: list[bool] = []
        self.command_writes: list[bool] = []
        self.run_macro_calls: list[tuple[object, ...]] = []
        self.new_part_calls = 0
        self.exit_calls = 0
        self.ActiveDoc: _OwnershipProbeModel | None = None
        self.documents: list[_OwnershipProbeModel] = []
        self.close_calls: list[str] = []

    def GetProcessID(self) -> int | None:
        return self.process_id

    @property
    def Visible(self) -> bool:
        return self.visible_writes[-1] if self.visible_writes else False

    @Visible.setter
    def Visible(self, value: bool) -> None:
        self.visible_writes.append(bool(value))

    @property
    def CommandInProgress(self) -> bool:
        return self.command_writes[-1] if self.command_writes else False

    @CommandInProgress.setter
    def CommandInProgress(self, value: bool) -> None:
        self.command_writes.append(bool(value))

    def RunMacro2(self, *args: object) -> bool:
        self.run_macro_calls.append(args)
        return False

    def GetDocumentTemplate(self, *_args: object) -> str:
        return ""

    def NewPart(self) -> _OwnershipProbeModel:
        self.new_part_calls += 1
        self.ActiveDoc = _OwnershipProbeModel()
        self.documents.append(self.ActiveDoc)
        return self.ActiveDoc

    def GetDocumentCount(self) -> int:
        return len(self.documents)

    def IsSame(self, first: object, second: object) -> int:
        return 1 if first is second else 0

    def CloseDoc(self, title: str) -> None:
        self.close_calls.append(title)
        for document in tuple(self.documents):
            if document.GetTitle() == title:
                self.documents.remove(document)
                if self.ActiveDoc is document:
                    self.ActiveDoc = self.documents[-1] if self.documents else None
                return

    def ExitApp(self) -> None:
        self.exit_calls += 1


class _OwnershipProbeModel:
    def __init__(self, *, title: str = "Part1", document_type: int = 1) -> None:
        self.title = title
        self.document_type = document_type

    def GetType(self) -> int:
        return self.document_type

    def GetTitle(self) -> str:
        return self.title


def _compiled_plan(part_id: str) -> dict[str, object]:
    plan = BuildPlan(part_id=part_id)
    return plan.model_copy(update={"deterministic_hash": deterministic_hash(plan)}).model_dump(
        mode="json"
    )


def _compiled_settings(
    project: Path, plan: dict[str, object], **overrides: object
) -> dict[str, object]:
    return {
        "macro_project": project,
        "macro_project_sha256": hashlib.sha256(project.read_bytes()).hexdigest(),
        "macro_project_build_plan_hash": str(plan["deterministic_hash"]),
        **overrides,
    }


def _compiled_provenance(plan: dict[str, object]) -> dict[str, str]:
    return {
        "run_id": "compiled-test-run",
        "input_hash": "a" * 64,
        "build_plan_hash": str(plan["deterministic_hash"]),
    }


def test_source_only_macro_handoff_does_not_start_solidworks(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    (macros / "RUN_ALL.vba").write_text("Option Explicit\n", encoding="utf-8")
    calls: list[str] = []

    def forbidden_com_factory(progid: str):
        calls.append(progid)
        raise AssertionError("source-only handoff must not open SOLIDWORKS")

    result = run_solidworks_build(
        {
            "part_id": "SourceOnly",
            "envelope": {"width": 2.0, "height": 1.0, "thickness": 0.25},
            "build_order": [],
        },
        macros,
        tmp_path / "output",
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=forbidden_com_factory,
    )

    assert result.status == "manual_required"
    assert result.automated is False
    assert calls == []
    assert "source-only VBA requires manual import" in result.warnings[0]


def test_unattested_compiled_macro_is_never_auto_discovered(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    (macros / "RUN_ALL.vba").write_text("Option Explicit\n", encoding="utf-8")
    (macros / "RUN_ALL.swp").write_bytes(b"untrusted-stale-binary")
    calls: list[str] = []

    result = run_solidworks_build(
        {"part_id": "Unattested", "build_order": []},
        macros,
        tmp_path / "output",
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda progid: calls.append(progid),
    )

    assert result.status == "manual_required"
    assert result.automated is False
    assert calls == []
    assert "never auto-executed" in result.warnings[0]


def test_explicit_compiled_macro_without_hash_and_plan_attestation_is_refused(
    tmp_path: Path,
) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "configured-but-unpinned.swp"
    project.write_bytes(b"unattested-compiled-macro")
    calls: list[str] = []
    plan = _compiled_plan("Unpinned")

    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings={"macro_project": project},
        provenance=_compiled_provenance(plan),
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda progid: calls.append(progid),
    )

    assert result.status == "manual_required"
    assert calls == []
    assert "SHA-256 pin" in result.warnings[0]


def test_compiled_macro_with_wrong_binary_hash_is_refused_before_com(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "wrong-hash.swp"
    project.write_bytes(b"compiled-macro")
    plan = _compiled_plan("WrongHash")
    calls: list[str] = []

    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings=_compiled_settings(project, plan, macro_project_sha256="0" * 64),
        provenance=_compiled_provenance(plan),
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda progid: calls.append(progid),
    )

    assert result.status == "manual_required"
    assert calls == []
    assert "does not match its SHA-256 pin" in result.warnings[0]


def test_compiled_macro_attestation_must_match_recomputed_active_plan(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "wrong-plan.swp"
    project.write_bytes(b"compiled-macro")
    plan = _compiled_plan("OriginalPlan")
    plan["part_id"] = "ChangedAfterAttestation"
    calls: list[str] = []

    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings=_compiled_settings(project, plan),
        provenance=_compiled_provenance(plan),
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda progid: calls.append(progid),
    )

    assert result.status == "manual_required"
    assert calls == []
    assert "not attested to the active build plan" in result.warnings[0]


def test_compiled_macro_requires_complete_provenance_before_com(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "incomplete-provenance.swp"
    project.write_bytes(b"compiled-macro")
    plan = _compiled_plan("IncompleteProvenance")
    provenance = _compiled_provenance(plan)
    provenance.pop("run_id")
    calls: list[str] = []

    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings=_compiled_settings(project, plan),
        provenance=provenance,
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda progid: calls.append(progid),
    )

    assert result.status == "manual_required"
    assert calls == []
    assert "provenance is incomplete" in result.warnings[0]


def test_compiled_macro_refuses_attached_pid_without_mutating_or_exiting(
    tmp_path: Path,
) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "explicitly-configured.swp"
    project.write_bytes(b"configured-compiled-macro")
    app = _OwnershipProbeApp(4100)
    snapshots = iter(({4100}, {4100}))
    plan = _compiled_plan("AttachedSession")

    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings=_compiled_settings(project, plan),
        provenance=_compiled_provenance(plan),
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: next(snapshots),
    )

    assert result.status == "existing_session_refused"
    assert result.automated is False
    assert app.visible_writes == []
    assert app.command_writes == []
    assert app.run_macro_calls == []
    assert app.exit_calls == 0
    assert "no document or application state was modified" in result.warnings[0]


def test_compiled_macro_refuses_when_pre_activation_snapshot_fails(
    tmp_path: Path,
) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "explicitly-configured.swp"
    project.write_bytes(b"configured-compiled-macro")
    factory_calls: list[str] = []

    def failed_snapshot() -> set[int]:
        raise OSError("process inventory unavailable")

    plan = _compiled_plan("UnknownOwnership")
    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings=_compiled_settings(project, plan),
        provenance=_compiled_provenance(plan),
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda progid: factory_calls.append(progid),
        process_snapshot=failed_snapshot,
    )

    assert result.status == "manual_required"
    assert result.automated is False
    assert factory_calls == []
    assert "ownership could not be checked before COM activation" in result.warnings[0]


def test_compiled_macro_runs_and_exits_only_for_pid_created_during_activation(
    tmp_path: Path,
) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "explicitly-configured.swp"
    project.write_bytes(b"configured-compiled-macro")
    app = _OwnershipProbeApp(5200)
    snapshots = iter(({4100}, {4100, 5200}))
    plan = _compiled_plan("OwnedSession")

    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings=_compiled_settings(project, plan),
        provenance=_compiled_provenance(plan),
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: next(snapshots),
    )

    assert result.status == "failed"
    assert result.automated is True
    assert len(app.run_macro_calls) == 1
    assert app.new_part_calls == 1
    assert app.visible_writes == [False]
    assert app.command_writes == [True, False]
    assert app.close_calls == ["Part1"]
    assert app.exit_calls == 1
    assert "RunMacro2 returned false" in result.errors[0]


def test_compiled_macro_never_runs_when_new_part_creation_fails(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "explicitly-configured.swp"
    project.write_bytes(b"configured-compiled-macro")
    app = _OwnershipProbeApp(5200)
    app.NewPart = lambda: None  # type: ignore[method-assign,assignment]
    snapshots = iter(({4100}, {4100, 5200}))
    plan = _compiled_plan("NoPart")

    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings=_compiled_settings(project, plan),
        provenance=_compiled_provenance(plan),
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: next(snapshots),
    )

    assert result.status == "failed"
    assert result.automated is True
    assert app.run_macro_calls == []
    assert app.visible_writes == []
    assert app.command_writes == []
    assert app.exit_calls == 1
    assert "did not create a new part document" in result.errors[0]


def test_compiled_macro_never_runs_when_startup_readiness_times_out(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "explicitly-configured.swp"
    project.write_bytes(b"configured-compiled-macro")
    app = _OwnershipProbeApp(5200)
    app.StartupProcessCompleted = False
    snapshots = iter(({4100}, {4100, 5200}))
    plan = _compiled_plan("NotReady")

    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings=_compiled_settings(project, plan, startup_timeout_seconds=0),
        provenance=_compiled_provenance(plan),
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: next(snapshots),
    )

    assert result.status == "failed"
    assert app.new_part_calls == 0
    assert app.run_macro_calls == []
    assert app.visible_writes == []
    assert app.command_writes == []
    assert app.exit_calls == 1
    assert "did not finish startup" in result.errors[0]


def test_compiled_macro_refuses_owned_process_with_recovered_document(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "explicitly-configured.swp"
    project.write_bytes(b"configured-compiled-macro")
    app = _OwnershipProbeApp(5200)
    recovered = _OwnershipProbeModel(title="RecoveredPart")
    app.documents.append(recovered)
    app.ActiveDoc = recovered
    snapshots = iter(({4100}, {4100, 5200}))
    plan = _compiled_plan("Recovered")

    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings=_compiled_settings(project, plan),
        provenance=_compiled_provenance(plan),
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: next(snapshots),
    )

    assert result.status == "failed"
    assert app.new_part_calls == 0
    assert app.run_macro_calls == []
    assert app.close_calls == []
    assert app.exit_calls == 0
    assert "already contains 1 document" in result.errors[0]


def test_compiled_macro_is_rehashed_immediately_before_invocation(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    project = tmp_path / "replaced-after-attestation.swp"
    project.write_bytes(b"compiled-macro")
    plan = _compiled_plan("ReplacedMacro")
    app = _OwnershipProbeApp(5200)
    original_new_part = app.NewPart

    def replace_macro_after_part_creation() -> _OwnershipProbeModel:
        model = original_new_part()
        project.write_bytes(b"different-compiled-macro")
        return model

    app.NewPart = replace_macro_after_part_creation  # type: ignore[method-assign]
    snapshots = iter(({4100}, {4100, 5200}))

    result = run_solidworks_build(
        plan,
        macros,
        tmp_path / "output",
        settings=_compiled_settings(project, plan),
        provenance=_compiled_provenance(plan),
        prevalidation={"status": "passed", "can_continue_to_s6": True},
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: next(snapshots),
    )

    assert result.status == "failed"
    assert app.run_macro_calls == []
    assert app.close_calls == ["Part1"]
    assert app.exit_calls == 1
    assert "changed after attestation" in result.errors[0]


def test_run_macro_is_not_retried_after_com_invocation_raises(tmp_path: Path) -> None:
    class _Variant:
        value = 0

    class _Client:
        @staticmethod
        def VARIANT(*_args: object) -> _Variant:
            return _Variant()

    class _PythonCom:
        VT_BYREF = 1
        VT_I4 = 2

    class _RaisingApp:
        calls = 0

        def RunMacro2(self, *_args: object) -> bool:
            self.calls += 1
            raise RuntimeError("COM return failure")

    app = _RaisingApp()
    with pytest.raises(RuntimeError, match="COM return failure"):
        _run_macro(
            app,
            tmp_path / "macro.swp",
            SolidWorksSettings(),
            _Client(),
            _PythonCom(),
        )
    assert app.calls == 1


def test_unproven_existing_cad_is_preserved_but_never_accepted(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    output = tmp_path / "output"
    macros.mkdir()
    output.mkdir()
    part = output / "Legacy.SLDPRT"
    stl = output / "Legacy.STL"
    part.write_bytes(b"old-user-part")
    stl.write_bytes(b"old-user-stl")

    result = run_solidworks_build(
        {"part_id": "Legacy", "build_order": []},
        macros,
        output,
        platform_name="Windows",
    )

    assert result.status == "manual_required"
    assert result.sldprt_path is None and result.stl_path is None
    assert "not proven current" in result.warnings[0]
    assert part.read_bytes() == b"old-user-part"
    assert stl.read_bytes() == b"old-user-stl"


def test_fresh_external_cad_is_bound_then_promoted_only_by_s7(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    output = tmp_path / "output"
    macros.mkdir()
    output.mkdir()
    context = {
        "run_id": "run-current",
        "input_hash": "input-current",
        "build_plan_hash": "plan-current",
        "artifact_epoch_ns": time.time_ns(),
    }
    part = output / "External.SLDPRT"
    stl = output / "External.STL"
    part.write_bytes(b"new-user-part")
    stl.write_bytes(b"new-user-stl")

    result = run_solidworks_build(
        {"part_id": "External", "build_order": []},
        macros,
        output,
        provenance=context,
        platform_name="Windows",
    )

    assert result.status == "completed_external"
    provenance = json.loads((output / "cad_artifact_provenance.json").read_text())
    assert provenance["run_id"] == context["run_id"]
    assert provenance["input_hash"] == context["input_hash"]
    assert provenance["build_plan_hash"] == context["build_plan_hash"]
    assert provenance["final_stl"]["verified"] is False
    assert current_cad_artifact(output, context=context, kind="stl") == stl
    assert current_cad_artifact(output, context=context, kind="stl", require_verified=True) is None

    report = output / "External_feature_verification.json"
    report.write_text('{"status":"passed"}', encoding="utf-8")
    mark_cad_artifact_verification(
        output,
        context=context,
        status="passed",
        verification_report=report,
    )
    assert current_cad_artifact(output, context=context, kind="stl", require_verified=True) == stl


def test_prior_cad_is_safely_retired_with_hash_manifest(tmp_path: Path) -> None:
    output = tmp_path / "output"
    output.mkdir()
    (output / "Part.SLDPRT").write_bytes(b"part-data")
    (output / "Part.STL").write_bytes(b"stl-data")
    (output / "prevalidation.stl").write_bytes(b"preview-data")
    (output / "cad_artifact_provenance.json").write_text("{}", encoding="utf-8")

    retirement = retire_prior_cad_artifacts(output, "run-next")

    assert len(retirement["retired"]) == 4
    assert not any(output.glob("*.stl"))
    assert not any(output.glob("*.SLDPRT"))
    archive = output / retirement["archive"]
    assert (archive / "Part.SLDPRT").read_bytes() == b"part-data"
    assert (archive / "Part.STL").read_bytes() == b"stl-data"
    assert (archive / "prevalidation.stl").read_bytes() == b"preview-data"
    assert (archive / "retirement_manifest.json").is_file()
