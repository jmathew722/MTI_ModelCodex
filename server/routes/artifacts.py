"""Traversal-safe output artifact catalogue and streaming."""

from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import FileResponse

from server.deps import safe_child, safe_part_dir

router = APIRouter(prefix="/api", tags=["outputs"])


_MEDIA_TYPES = {
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".stl": "model/stl",
    ".sldprt": "application/octet-stream",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".vba": "text/plain; charset=utf-8",
    ".zip": "application/zip",
}


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return dict(value) if isinstance(value, dict) else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


_MACRO_ARCHIVE_FILE_LIMIT = 512
_MACRO_ARCHIVE_SIZE_LIMIT = 50 * 1024 * 1024
_MACRO_PACKAGE_SUFFIXES = {".json", ".jsonl", ".md", ".txt", ".vba"}
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _build_plan_hash(plan: Mapping[str, Any]) -> str | None:
    """Recompute the sequencer hash without trusting its persisted field."""

    payload = dict(plan)
    payload.pop("deterministic_hash", None)
    try:
        serialized = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(serialized).hexdigest()


def _archive_has_approved_macro_payload(
    archive_path: Path,
    part_id: str,
    *,
    run_id: str,
    build_plan_hash: str,
) -> bool:
    """Validate the immutable S4 archive and its embedded canonical hashes."""

    try:
        with zipfile.ZipFile(archive_path) as archive:
            infos = archive.infolist()
            if not infos or len(infos) > _MACRO_ARCHIVE_FILE_LIMIT:
                return False
            total_size = 0
            names: set[str] = set()
            for info in infos:
                raw_name = info.filename
                if "\\" in raw_name or info.flag_bits & 0x1:
                    return False
                name = raw_name.rstrip("/")
                if not name:
                    continue
                parsed = PurePosixPath(name)
                if parsed.is_absolute() or any(part in {"", ".", ".."} for part in parsed.parts):
                    return False
                collision_key = name.casefold()
                if collision_key in names:
                    return False
                names.add(collision_key)
                if info.is_dir():
                    continue
                if parsed.suffix.casefold() not in _MACRO_PACKAGE_SUFFIXES:
                    return False
                total_size += info.file_size
                if total_size > _MACRO_ARCHIVE_SIZE_LIMIT:
                    return False

            manifest_info = archive.getinfo("manifest.json")
            if manifest_info.file_size > 2 * 1024 * 1024:
                return False
            manifest_value = json.loads(archive.read(manifest_info).decode("utf-8"))
            if (
                not isinstance(manifest_value, dict)
                or manifest_value.get("part_id") != part_id
                or manifest_value.get("run_id") != run_id
                or manifest_value.get("build_plan_hash") != build_plan_hash
            ):
                return False
            records = manifest_value.get("files")
            if not isinstance(records, list) or not records:
                return False

            expected: dict[str, tuple[str, str]] = {}
            for record in records:
                if not isinstance(record, dict):
                    return False
                name = record.get("name")
                canonical_hash = record.get("canonical_sha256")
                if (
                    not isinstance(name, str)
                    or PurePosixPath(name).name != name
                    or not name.casefold().endswith(".vba")
                    or not isinstance(canonical_hash, str)
                    or _SHA256_RE.fullmatch(canonical_hash) is None
                    or name.casefold() in expected
                ):
                    return False
                expected[name.casefold()] = (name, canonical_hash)

            archived_vba = {
                info.filename.casefold()
                for info in infos
                if not info.is_dir()
                and PurePosixPath(info.filename).parent == PurePosixPath(".")
                and info.filename.casefold().endswith(".vba")
            }
            if archived_vba != set(expected):
                return False
            for name, expected_hash in expected.values():
                if hashlib.sha256(archive.read(name)).hexdigest() != expected_hash:
                    return False
    except (KeyError, OSError, UnicodeError, ValueError, zipfile.BadZipFile, json.JSONDecodeError):
        return False
    return True


def approved_macro_archive(part_id: str, output_dir: Path) -> Path | None:
    """Return the current mechanically approved S4 package, if provable."""

    try:
        output = output_dir.resolve()
        archive_path = (output / f"{part_id}_macros.zip").resolve()
        if archive_path.parent != output or not archive_path.is_file():
            return None

        state_path = output / "pipeline_state.json"
        render_path = output / "render_manifest.json"
        plan_path = output / f"{part_id}_build_plan.json"
        audit_path = output / f"{part_id}_audit_report.json"
        review_path = output / "codex_macro_review.json"
        state = _read_json(state_path)
        render = _read_json(render_path)
        plan = _read_json(plan_path)
        audit = _read_json(audit_path)
        review = _read_json(review_path)
        if any(value is None for value in (state, render, plan, audit, review)):
            return None
        assert state is not None and render is not None and plan is not None
        assert audit is not None and review is not None

        stages = state.get("stages")
        s4 = stages.get("S4") if isinstance(stages, dict) else None
        details = s4.get("details") if isinstance(s4, dict) else None
        context = state.get("cad_provenance_context")
        if (
            state.get("part_id") != part_id
            or not isinstance(s4, dict)
            or str(s4.get("status") or "").casefold() not in {"pass", "flagged"}
            or not isinstance(details, dict)
            or not isinstance(context, dict)
        ):
            return None

        declared_archive = details.get("archive")
        if not isinstance(declared_archive, str) or not declared_archive.strip():
            return None
        declared_path = Path(declared_archive).expanduser()
        if not declared_path.is_absolute():
            declared_path = output / declared_path
        if declared_path.resolve() != archive_path:
            return None

        run_id = str(state.get("run_id") or "")
        input_hash = str(render.get("input_hash") or "")
        recorded_plan_hash = str(plan.get("deterministic_hash") or "")
        if (
            not run_id
            or not input_hash
            or not recorded_plan_hash
            or plan.get("part_id") != part_id
            or context.get("run_id") != run_id
            or context.get("input_hash") != input_hash
            or context.get("build_plan_hash") != recorded_plan_hash
            or _build_plan_hash(plan) != recorded_plan_hash
        ):
            return None

        mechanical_reports = (
            audit.get("static_audit"),
            audit.get("echo_check"),
            audit.get("emission_invariants"),
        )
        if audit.get("status") != "pass" or any(
            not isinstance(report, dict) or report.get("status") != "pass"
            for report in mechanical_reports
        ):
            return None
        # Model review is advisory; only the deterministic static/echo/invariant
        # gates above control package publication. Preserve error-severity model
        # concerns as a flagged S4 review instead of treating them as executable proof.
        if review.get("status") not in {"pass", "flagged", "skipped"}:
            return None

        # Generation writes each of these records before atomically creating
        # the archive.  An older package cannot be current for newer evidence.
        if archive_path.stat().st_mtime_ns < max(
            path.stat().st_mtime_ns for path in (render_path, plan_path, audit_path, review_path)
        ):
            return None
        if not _archive_has_approved_macro_payload(
            archive_path,
            part_id,
            run_id=run_id,
            build_plan_hash=recorded_plan_hash,
        ):
            return None
    except (OSError, TypeError, ValueError):
        return None
    return archive_path


def current_cad_artifacts(output_dir: Path) -> dict[str, dict[str, Any]]:
    """Return hash-bound current S5 preview and S7-verified final records."""

    output = output_dir.resolve()
    state = _read_json(output / "pipeline_state.json")
    render = _read_json(output / "render_manifest.json")
    provenance = _read_json(output / "cad_artifact_provenance.json")
    if state is None or render is None or provenance is None:
        return {}
    part_id = str(state.get("part_id") or output.parent.name)
    plan = _read_json(output / f"{part_id}_build_plan.json")
    if plan is None:
        return {}
    identity = {
        "run_id": str(state.get("run_id") or ""),
        "input_hash": str(render.get("input_hash") or ""),
        "build_plan_hash": str(plan.get("deterministic_hash") or ""),
    }
    if not all(identity.values()) or any(
        str(provenance.get(key) or "") != value for key, value in identity.items()
    ):
        return {}
    result: dict[str, dict[str, Any]] = {}

    def validated(
        record: Any, *, suffix: str, kind: str, extra: Mapping[str, Any]
    ) -> tuple[str, dict[str, Any]] | None:
        if not isinstance(record, dict):
            return None
        relative = record.get("path")
        if not isinstance(relative, str):
            return None
        candidate = (output / relative).resolve()
        try:
            candidate.relative_to(output)
        except ValueError:
            return None
        if candidate.parent != output or candidate.suffix.casefold() != suffix:
            return None
        try:
            if not candidate.is_file() or _sha256(candidate) != str(record.get("sha256") or ""):
                return None
        except OSError:
            return None
        return relative, {**record, "kind": kind, "path": candidate, **extra}

    preview = provenance.get("prevalidation_stl")
    if (
        isinstance(preview, dict)
        and preview.get("provisional") is True
        and str(preview.get("verification_status") or "").casefold() == "s5_passed"
    ):
        item = validated(
            preview,
            suffix=".stl",
            kind="prevalidation",
            extra={"provisional": True, "final_verified": False},
        )
        if item is not None:
            result[item[0]] = item[1]

    final = provenance.get("final_stl")
    records = provenance.get("artifacts")
    if (
        not isinstance(final, dict)
        or final.get("verified") is not True
        or str(final.get("verification_status") or "").casefold() != "passed"
        or not isinstance(records, dict)
    ):
        return result
    final_records: dict[str, dict[str, Any]] = {}
    for kind, suffix in (("sldprt", ".sldprt"), ("stl", ".stl")):
        record = records.get(kind)
        item = validated(
            record,
            suffix=suffix,
            kind=kind,
            extra={"provisional": False, "final_verified": True},
        )
        if item is None:
            return result
        final_records[item[0]] = item[1]
    stl_record = records.get("stl")
    if not isinstance(stl_record, dict) or any(
        final.get(key) != stl_record.get(key) for key in ("path", "sha256")
    ):
        return result
    result.update(final_records)
    return result


def _category(relative: str, path: Path) -> str:
    lowered = relative.lower()
    if lowered.startswith("macros/"):
        return "Macros"
    if path.suffix.lower() in {".stl", ".sldprt"}:
        return "Model"
    if any(
        token in lowered for token in ("usage_log", "lessons_learned", "/logs/", "macro_result")
    ):
        return "Logs"
    if any(
        token in lowered
        for token in (
            "engineering_review",
            "verification",
            "audit_report",
            "prevalidation_report",
            "model_check",
            "review_findings",
            "arbitration_log",
            "reconciliation",
        )
    ):
        return "Reports"
    return "Data"


def catalog_artifacts(part_id: str, output_dir: Path) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {
        "Model": [],
        "Macros": [],
        "Reports": [],
        "Data": [],
        "Logs": [],
    }
    if not output_dir.is_dir():
        return groups
    current_cad = current_cad_artifacts(output_dir)
    macro_archive = approved_macro_archive(part_id, output_dir)
    if macro_archive is not None:
        try:
            archive_size = macro_archive.stat().st_size
        except OSError:
            archive_size = None
        if archive_size is not None:
            groups["Macros"].append(
                {
                    "name": "Macro package",
                    "filename": f"{part_id}_macros.zip",
                    "artifact": "macros.zip",
                    "url": f"/api/parts/{quote(part_id, safe='')}/artifact/macros.zip",
                    "size_bytes": archive_size,
                    "kind": "zip",
                }
            )
    resolved_output = output_dir.resolve()
    candidates: list[Path] = []
    for root, directories, filenames in os.walk(output_dir, followlinks=False):
        directories[:] = sorted(
            (
                name
                for name in directories
                if not name.startswith(".")
                and name.casefold() not in {"macros", "_stale_cad_artifacts"}
            ),
            key=str.casefold,
        )
        candidates.extend(Path(root) / name for name in filenames)
    for path in sorted(candidates, key=lambda item: item.as_posix().lower()):
        try:
            if not path.is_file():
                continue
            relative = path.resolve().relative_to(resolved_output).as_posix()
            size_bytes = path.stat().st_size
        except (OSError, ValueError):
            continue
        # The approved package is represented once by the virtual macros.zip
        # route.  Never bypass its provenance and integrity checks by listing
        # the physical archive as a generic artifact.
        if relative.casefold() == f"{part_id}_macros.zip".casefold():
            continue
        is_cad = path.suffix.casefold() in {".stl", ".sldprt"}
        if is_cad and relative not in current_cad:
            continue
        category = _category(relative, path)
        item = {
            "name": path.name,
            "filename": path.name,
            "artifact": relative,
            "url": (f"/api/parts/{quote(part_id, safe='')}/artifact/{quote(relative, safe='/')}"),
            "size_bytes": size_bytes,
            "kind": path.suffix.lower().lstrip(".") or "file",
        }
        if relative in current_cad:
            current = current_cad[relative]
            item.update(
                provenance_current=True,
                provisional=bool(current.get("provisional")),
                final_verified=bool(current.get("final_verified")),
            )
        groups[category].append(item)
    return groups


def _macro_zip(part_id: str, output_dir: Path) -> FileResponse:
    archive = approved_macro_archive(part_id, output_dir)
    if archive is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Macro package is not available")
    return FileResponse(
        archive,
        media_type="application/zip",
        filename=f"{part_id}_macros.zip",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/parts/{part_id}/artifact/{name:path}")
async def get_artifact(part_id: str, name: str, request: Request):
    part = safe_part_dir(request, part_id)
    output = part / "output"
    if name == "macros.zip":
        return _macro_zip(part_id, output)
    path = safe_child(output, name)
    try:
        relative = path.resolve().relative_to(output.resolve())
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unsafe artifact path") from exc
    if relative.parts and relative.parts[0].casefold() == "macros":
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "Macro source is available only as a package"
        )
    if len(relative.parts) == 1 and relative.name.casefold() == f"{part_id}_macros.zip".casefold():
        return _macro_zip(part_id, output)
    media_type = _MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(
        path,
        media_type=media_type,
        filename=path.name,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


__all__ = [
    "approved_macro_archive",
    "catalog_artifacts",
    "current_cad_artifacts",
    "router",
]
