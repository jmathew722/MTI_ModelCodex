from __future__ import annotations

from pathlib import Path
from typing import Any

from pipeline.sw_direct import run_direct_solidworks_build


class FakeFeature:
    def __init__(self) -> None:
        self.Name = "generated"


class FakeSketchManager:
    def __init__(self) -> None:
        self.AddToDB = False
        self.DisplayWhenAdded = True
        self.insert_calls: list[bool] = []
        self.lines: list[tuple[Any, ...]] = []
        self.circles: list[tuple[Any, ...]] = []
        self.slots: list[tuple[Any, ...]] = []

    def InsertSketch(self, update_edit_rebuild: bool) -> None:
        self.insert_calls.append(update_edit_rebuild)

    def CreateLine(self, *args: Any) -> object:
        self.lines.append(args)
        return object()

    def CreateCircleByRadius(self, *args: Any) -> object:
        self.circles.append(args)
        return object()

    def CreateSketchSlot(self, *args: Any) -> list[object]:
        self.slots.append(args)
        return [object()]


class FakeFeatureManager:
    def __init__(self) -> None:
        self.extrusions: list[tuple[Any, ...]] = []
        self.cuts: list[tuple[Any, ...]] = []

    def FeatureExtrusion3(self, *args: Any) -> FakeFeature:
        self.extrusions.append(args)
        return FakeFeature()

    def FeatureCut4(self, *args: Any) -> FakeFeature:
        self.cuts.append(args)
        return FakeFeature()


class FakeExtension:
    def __init__(self, model: FakeModel) -> None:
        self.model = model
        self.selections: list[tuple[Any, ...]] = []

    def SelectByID2(self, *args: Any) -> bool:
        self.selections.append(args)
        return True

    def SaveAs(self, path: str, *_args: Any) -> bool:
        Path(path).write_bytes(b"fake-solidworks-output")
        return True


class FakeModel:
    def __init__(self, title: str = "Part1") -> None:
        self.title = title
        self.SketchManager = FakeSketchManager()
        self.FeatureManager = FakeFeatureManager()
        self.Extension = FakeExtension(self)
        self.clear_selection_calls = 0
        self.rebuilt = False
        self.rebuild_result = True

    def ClearSelection2(self, _all: bool) -> None:
        self.clear_selection_calls += 1

    def SaveAs3(self, path: str, *_args: Any) -> bool:
        Path(path).write_bytes(b"fake-solidworks-output")
        return True

    def EditRebuild3(self) -> bool:
        self.rebuilt = True
        return self.rebuild_result

    def GetTitle(self) -> str:
        return self.title

    def GetType(self) -> int:
        return 1

    def GetPartBox(self, _include_hidden: bool) -> list[float]:
        return [0.0, 0.0, 0.0, 0.1016, 0.0762, 0.0127]

    def GetBodies2(self, _body_type: int, _visible_only: bool) -> list[object]:
        return [object()]


class FakeApp:
    def __init__(self, process_id: int = 987_654) -> None:
        self.process_id = process_id
        self.StartupProcessCompleted = True
        self.Visible = True
        self.UserControl = True
        self.CommandInProgress = False
        self.model = FakeModel()
        self.ActiveDoc: FakeModel | None = None
        self.new_document_calls: list[tuple[Any, ...]] = []
        self.closed_documents: list[str] = []
        self.exited = False

    def GetProcessID(self) -> int:
        return self.process_id

    def GetDocumentTemplate(self, *_args: Any) -> str:
        return "C:/templates/Part.prtdot"

    def NewDocument(self, *args: Any) -> FakeModel:
        self.new_document_calls.append(args)
        self.ActiveDoc = self.model
        return self.model

    def GetDocumentCount(self) -> int:
        return 1 if self.ActiveDoc is not None else 0

    def IsSame(self, first: object, second: object) -> int:
        return 1 if first is second else 0

    def CloseDoc(self, title: str) -> None:
        self.closed_documents.append(title)
        if self.ActiveDoc is not None and self.ActiveDoc.GetTitle() == title:
            self.ActiveDoc = None

    def ExitApp(self) -> None:
        self.exited = True


def _full_plan() -> dict[str, Any]:
    return {
        "part_id": "golden_direct",
        "envelope": {"width": 4.0, "height": 3.0, "thickness": 0.5, "units": "inch"},
        "build_order": [
            {
                "step_number": 1,
                "feature_id": "BASE",
                "feature_type": "base_profile",
                "operation": "extrude_base_solid",
                "key_values": {},
                "placement": {},
                "disposition": "BUILT",
            },
            {
                "step_number": 2,
                "feature_id": "BOSS1",
                "feature_type": "boss",
                "operation": "extrude_boss",
                "key_values": {"size.diameter": 0.75, "size.depth": 0.25},
                "placement": {"x": 2.0, "y": 1.5},
                "disposition": "BUILT",
            },
            {
                "step_number": 3,
                "feature_id": "NOTCH1",
                "feature_type": "notch",
                "operation": "cut_edge_notch",
                "key_values": {"notch.span": 0.5, "notch.depth": 0.4},
                "placement": {"x_min": 0.0, "y_min": 1.25, "x_max": 0.4, "y_max": 1.75},
                "disposition": "BUILT",
            },
            {
                "step_number": 4,
                "feature_id": "CUT1",
                "feature_type": "cut",
                "operation": "cut_profile",
                "key_values": {"size.width": 0.5, "size.height": 0.4},
                "placement": {"x": 3.0, "y": 2.2},
                "end_condition": "thru_all",
                "disposition": "BUILT",
            },
            {
                "step_number": 5,
                "feature_id": "SLOT1",
                "feature_type": "slot",
                "operation": "cut_slot",
                "key_values": {
                    "slot.slot_type": "straight",
                    "slot.length": 1.0,
                    "slot.width": 0.25,
                },
                "placement": {"x": 2.0, "y": 0.6},
                "end_condition": "thru_all",
                "disposition": "BUILT",
            },
            {
                "step_number": 6,
                "feature_id": "H_THROUGH",
                "feature_type": "hole",
                "operation": "cut_hole_plain",
                "key_values": {"hole.diameter": 0.25},
                "placement": {"x": 0.8, "y": 0.8},
                "end_condition": "thru_all",
                "disposition": "BUILT",
            },
            {
                "step_number": 7,
                "feature_id": "H_BLIND",
                "feature_type": "hole",
                "operation": "cut_hole_plain",
                "key_values": {"hole.diameter": 0.2, "hole.depth": 0.3},
                "placement": {"x": 3.2, "y": 0.8},
                "end_condition": "blind",
                "disposition": "BUILT",
            },
        ],
    }


def test_direct_builder_uses_verified_signatures_and_cleans_owned_app(tmp_path: Path) -> None:
    app = FakeApp()

    result = run_direct_solidworks_build(
        _full_plan(),
        tmp_path,
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: set(),
    )

    assert result.status == "passed"
    assert result.automated is True
    assert result.owned_session is True
    assert result.sldprt_path and result.sldprt_path.is_file()
    assert result.stl_path and result.stl_path.is_file()
    assert result.report_path.is_file()
    assert app.closed_documents == ["Part1"]
    assert app.exited is True
    assert app.CommandInProgress is False
    assert app.model.rebuilt is True

    # Base plus boss; every call must match FeatureExtrusion3's 23 arguments.
    assert len(app.model.FeatureManager.extrusions) == 2
    assert all(len(args) == 23 for args in app.model.FeatureManager.extrusions)
    # Notch, rectangle cut, slot, through hole, blind hole. FeatureCut4 has 27.
    assert len(app.model.FeatureManager.cuts) == 5
    assert all(len(args) == 27 for args in app.model.FeatureManager.cuts)
    assert len(app.model.SketchManager.slots) == 1
    assert len(app.model.SketchManager.slots[0]) == 14

    through_args = app.model.FeatureManager.cuts[-2]
    blind_args = app.model.FeatureManager.cuts[-1]
    assert through_args[2] is True
    assert through_args[3] == 1
    assert through_args[23] == 0
    assert blind_args[2] is False
    assert blind_args[3] == 0
    assert blind_args[23] == 3
    assert blind_args[24] == 0.5 * 0.0254


def test_direct_builder_rejects_model_with_rebuild_errors(tmp_path: Path) -> None:
    app = FakeApp()
    app.model.rebuild_result = False
    plan = _full_plan()
    plan["build_order"] = plan["build_order"][:1]

    result = run_direct_solidworks_build(
        plan,
        tmp_path,
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: set(),
    )

    assert result.status == "failed"
    assert any("rebuild errors" in error.lower() for error in result.errors)
    assert result.sldprt_path is None and result.stl_path is None
    assert not list(tmp_path.glob("*.SLDPRT"))
    assert not list(tmp_path.glob("*.STL"))
    assert app.closed_documents == ["Part1"]
    assert app.exited is True


def test_injected_application_is_never_exited_but_created_doc_is_closed(tmp_path: Path) -> None:
    app = FakeApp()
    plan = _full_plan()
    plan["build_order"] = plan["build_order"][:1]

    result = run_direct_solidworks_build(
        plan,
        tmp_path,
        platform_name="Windows",
        sw_app=app,
    )

    assert result.status == "passed"
    assert result.owned_session is False
    assert app.exited is False
    assert app.closed_documents == ["Part1"]


def test_direct_builder_uses_committed_closed_base_profile(tmp_path: Path) -> None:
    app = FakeApp()
    plan = _full_plan()
    plan["build_order"] = plan["build_order"][:1]
    plan["build_order"][0]["key_values"] = {
        "profile": {
            "closed": True,
            "points": [{"x": 0, "y": 0}, {"x": 4, "y": 0}, {"x": 2, "y": 3}],
            "arcs": [],
            "circles": [],
        }
    }

    result = run_direct_solidworks_build(
        plan,
        tmp_path,
        platform_name="Windows",
        sw_app=app,
    )

    assert result.status == "passed"
    assert len(app.model.SketchManager.lines) == 3
    endpoints = {(round(args[0], 6), round(args[1], 6)) for args in app.model.SketchManager.lines}
    assert endpoints == {(0.0, 0.0), (0.1016, 0.0), (0.0508, 0.0762)}


def test_attached_existing_session_is_refused_without_modification(tmp_path: Path) -> None:
    app = FakeApp(process_id=1234)

    result = run_direct_solidworks_build(
        _full_plan(),
        tmp_path,
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: {1234},
    )

    assert result.status == "existing_session_refused"
    assert result.automated is False
    assert result.owned_session is False
    assert app.new_document_calls == []
    assert app.closed_documents == []
    assert app.exited is False


def test_owned_direct_session_with_recovered_doc_is_left_untouched(tmp_path: Path) -> None:
    app = FakeApp()
    app.ActiveDoc = FakeModel("RecoveredPart")

    result = run_direct_solidworks_build(
        _full_plan(),
        tmp_path,
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: set(),
    )

    assert result.status == "existing_session_refused"
    assert result.automated is False
    assert app.new_document_calls == []
    assert app.closed_documents == []
    assert app.exited is False
    assert app.ActiveDoc.GetTitle() == "RecoveredPart"


def test_direct_builder_refuses_when_created_part_is_not_active(tmp_path: Path) -> None:
    app = FakeApp()

    def mismatched_new_document(*args: Any) -> FakeModel:
        app.new_document_calls.append(args)
        app.ActiveDoc = FakeModel("Part2")
        return app.model

    app.NewDocument = mismatched_new_document  # type: ignore[method-assign]

    result = run_direct_solidworks_build(
        _full_plan(),
        tmp_path,
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: set(),
    )

    assert result.status == "failed"
    assert result.automated is False
    assert "active direct-build target" in result.errors[0]
    assert app.model.FeatureManager.extrusions == []
    assert app.closed_documents == ["Part1"]
    assert app.exited is False
    assert app.ActiveDoc.GetTitle() == "Part2"


def test_non_windows_returns_explicit_unavailable_state(tmp_path: Path) -> None:
    called = False

    def factory(_progid: str) -> FakeApp:
        nonlocal called
        called = True
        return FakeApp()

    result = run_direct_solidworks_build(
        _full_plan(),
        tmp_path,
        platform_name="Linux",
        com_factory=factory,
    )

    assert result.status == "unavailable"
    assert result.automated is False
    assert called is False
    assert result.report_path.is_file()


def test_nonstraight_slot_is_hard_gated_in_direct_s6(tmp_path: Path) -> None:
    app = FakeApp()
    plan = _full_plan()
    slot = plan["build_order"][4]
    slot["key_values"]["slot.slot_type"] = "arc"
    plan["build_order"] = [plan["build_order"][0], slot]

    result = run_direct_solidworks_build(
        plan,
        tmp_path,
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: set(),
    )

    assert result.status == "failed"
    assert any("supports only straight slots" in error for error in result.errors)
    assert app.model.SketchManager.slots == []
    assert result.sldprt_path is None


def test_notch_depth_remains_xy_and_notch_is_through_all_in_direct_s6(
    tmp_path: Path,
) -> None:
    app = FakeApp()
    plan = _full_plan()
    notch = plan["build_order"][2]
    notch["end_condition"] = "blind"
    plan["build_order"] = [plan["build_order"][0], notch]

    result = run_direct_solidworks_build(
        plan,
        tmp_path,
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: set(),
    )

    assert result.status == "passed"
    assert len(app.model.FeatureManager.cuts) == 1
    cut_args = app.model.FeatureManager.cuts[0]
    assert cut_args[2] is True
    assert cut_args[3] == 1
    assert cut_args[23] == 0


def test_rectangular_boss_uses_size_depth_as_z_height_in_direct_s6(tmp_path: Path) -> None:
    app = FakeApp()
    plan = _full_plan()
    boss = plan["build_order"][1]
    boss["key_values"] = {
        "size.width": 1.0,
        "size.height": 1.5,
        "size.depth": 0.2,
    }
    plan["build_order"] = [plan["build_order"][0], boss]

    result = run_direct_solidworks_build(
        plan,
        tmp_path,
        platform_name="Windows",
        com_factory=lambda _progid: app,
        process_snapshot=lambda: set(),
    )

    assert result.status == "passed"
    assert len(app.model.FeatureManager.extrusions) == 2
    boss_args = app.model.FeatureManager.extrusions[1]
    assert boss_args[5] == (0.5 + 0.2) * 0.0254
    assert boss_args[5] != (0.5 + 1.5) * 0.0254


def test_noninch_profile_coordinates_are_not_guessed_in_direct_s6(tmp_path: Path) -> None:
    app = FakeApp()
    plan = _full_plan()
    plan["build_order"] = [plan["build_order"][0]]
    plan["build_order"][0]["key_values"]["profile"] = {
        "closed": True,
        "units": "mm",
        "points": [{"x": 0, "y": 0}, {"x": 101.6, "y": 0}, {"x": 0, "y": 76.2}],
    }

    result = run_direct_solidworks_build(
        plan,
        tmp_path,
        platform_name="Windows",
        sw_app=app,
    )

    assert result.status == "failed"
    assert any("refusing to guess a scale" in error for error in result.errors)
    assert app.new_document_calls == []
