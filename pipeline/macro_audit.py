"""Static, deterministic safety gate for generated SolidWorks VBA."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from pipeline.io_utils import atomic_write_json

BANNED_APIS = {
    "GetModelBoundingBox": "unreliable guessed bounding-box API",
    "IGetModelBoundingBox": "unreliable guessed bounding-box API",
}

# These primitives are never needed in model-assembled feature modules.  The
# deterministic support modules have a very small exact allowlist for result
# logging and STL export below.
DANGEROUS_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "process_execution",
        re.compile(
            r"(?i)(?:\bShell\s*(?:\(|[ \t]+)|\bWScript\.Shell\b|\bShell\.Application\b|"
            r"\.(?:Run|Exec)\s*\(|\bCreateProcess\w*\b|\bWinExec\b)"
        ),
        "process execution is forbidden in generated VBA",
    ),
    (
        "native_code",
        re.compile(r"(?i)\bDeclare(?:\s+PtrSafe)?\s+(?:Function|Sub)\b|\bAddressOf\b"),
        "native-library declarations and callbacks are forbidden",
    ),
    (
        "dynamic_code",
        re.compile(
            r"(?i)\b(?:CallByName|ExecuteGlobal|Eval)\b|\b(?:VBProject|VBComponents|"
            r"CodeModule|AddFromString)\b"
        ),
        "dynamic code execution or VBA project mutation is forbidden",
    ),
    (
        "network_access",
        re.compile(
            r"(?i)\b(?:MSXML\w*|XMLHTTP|WinHttp\w*|InternetExplorer\.Application|"
            r"ADODB\.Stream|URLDownloadToFile\w*|WinSock|Socket)\b"
        ),
        "network-capable automation is forbidden",
    ),
    (
        "filesystem_access",
        re.compile(
            r"(?i)\b(?:Kill|FileCopy|MkDir|RmDir|ChDir|ChDrive)\b|"
            r"\bOpen\s+.+\s+For\s+(?:Input|Output|Append|Binary|Random)\b|"
            r"\b(?:Put|Get|Write|Print)\s*#|"
            r"\.(?:DeleteFile|DeleteFolder|CopyFile|CopyFolder|MoveFile|MoveFolder)\b"
        ),
        "arbitrary filesystem access is forbidden",
    ),
    (
        "environment_access",
        re.compile(r"(?i)\bEnviron\$?\s*\("),
        "environment-variable access is forbidden",
    ),
)

_ALLOWED_SETUP_FILESYSTEM_LINES = {
    'Set fso = CreateObject("Scripting.FileSystemObject")',
    "If Not fso.FolderExists(logDir) Then fso.CreateFolder logDir",
    'Set stream = fso.OpenTextFile(logDir & "\\macro_result.jsonl", 8, True)',
    'stream.WriteLine "{""feature_id"":""" & Replace(featureId, """", "\'") & """,""status"":""" & status & """,""detail"":""" & Replace(detail, """", "\'") & """}"',
    "stream.Close",
}

_SAFE_ID_PATTERN = r"[A-Za-z_][A-Za-z0-9_]*"
_NUMBER_PATTERN = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_PLACEHOLDER_RE = re.compile(r"%%([A-Z][A-Z0-9_]*)")


def _template_line_pattern(line: str) -> re.Pattern[str]:
    # Trusted geometry comments are documentation only.  Matching is against
    # the complete executable statement so a forged marker grants nothing.
    line = line.split(" ' D2P_", 1)[0].rstrip()
    parts: list[str] = []
    cursor = 0
    for match in _PLACEHOLDER_RE.finditer(line):
        parts.append(re.escape(line[cursor : match.start()]))
        parts.append(_NUMBER_PATTERN if match.group(1).endswith("_IN") else _SAFE_ID_PATTERN)
        cursor = match.end()
    parts.append(re.escape(line[cursor:]))
    return re.compile("^" + "".join(parts) + "$")


def _trusted_cad_patterns() -> tuple[re.Pattern[str], ...]:
    template_dir = Path(__file__).with_name("macro_templates")
    patterns: list[re.Pattern[str]] = []
    for path in sorted(template_dir.glob("*.vba.tmpl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if re.search(r"(?i)\b(?:SketchManager|FeatureManager)\.[A-Za-z_]", stripped):
                patterns.append(_template_line_pattern(stripped))
    # These direct API calls live only in the deterministic helper module.
    for line in (
        "ok = swFeature.Select2(False, 0)",
        'ok = swModel.Extension.SelectByID2("Front Plane", "PLANE", 0#, 0#, 0#, False, 0, Nothing, 0)',
        "Set D2P_ExtrudeBoss = swModel.FeatureManager.FeatureExtrusion3(True, False, False, 0, 0, depthM, 0#, False, False, False, False, 0#, 0#, False, False, False, False, True, True, True, 0, 0#, False) ' D2P_VERIFIED_API",
        "Set D2P_CutThroughAll = swModel.FeatureManager.FeatureCut4(True, False, True, 1, 0, 0.01, 0.01, False, False, False, False, 0#, 0#, False, False, False, False, False, True, True, True, True, False, 0, 0#, False, False) ' D2P_VERIFIED_API",
        "Set D2P_CutBlind = swModel.FeatureManager.FeatureCut4(True, False, False, 0, 0, depthM, 0#, False, False, False, False, 0#, 0#, False, False, False, False, False, True, True, True, True, False, 3, startOffsetM, False, False) ' D2P_VERIFIED_API",
    ):
        line = line.split(" ' D2P_", 1)[0].rstrip()
        patterns.append(re.compile("^" + re.escape(line) + "$"))
    return tuple(patterns)


TRUSTED_CAD_PATTERNS = _trusted_cad_patterns()
CAD_CALL_RE = re.compile(
    r"(?i)\b(?:SketchManager|FeatureManager)\.[A-Za-z_]\w*|\.(?:SelectByID2|Select2)\s*\("
)
GEOMETRY_APIS = (
    "CreateLine",
    "CreateCircleByRadius",
    "CreateSketchSlot",
    "FeatureExtrusion3",
    "FeatureCut4",
    "FeatureCircularPattern5",
    "FeatureCircularPattern4",
)


class MacroAuditError(RuntimeError):
    def __init__(self, report: dict[str, Any]):
        super().__init__(f"macro static audit failed with {report['error_count']} error(s)")
        self.report = report


def _issue(file: Path, line: int, severity: str, code: str, message: str) -> dict[str, Any]:
    return {
        "file": file.name,
        "line": line,
        "severity": severity,
        "code": code,
        "message": message,
    }


def _without_comment(line: str) -> str:
    """Remove a VBA apostrophe comment while respecting doubled string quotes."""

    in_string = False
    index = 0
    while index < len(line):
        char = line[index]
        if char == '"':
            if in_string and index + 1 < len(line) and line[index + 1] == '"':
                index += 2
                continue
            in_string = not in_string
        elif char == "'" and not in_string:
            return line[:index]
        index += 1
    return line


def _logical_lines(lines: list[str]) -> list[tuple[int, str]]:
    """Join VBA continuation lines so a newline cannot bypass a signature."""

    result: list[tuple[int, str]] = []
    pending = ""
    start = 1
    for number, physical in enumerate(lines, start=1):
        code = _without_comment(physical).rstrip()
        if not pending:
            start = number
        if re.search(r"\s_$", code):
            pending += code[:-1].rstrip() + " "
            continue
        result.append((start, (pending + code).strip()))
        pending = ""
    if pending:
        result.append((start, pending.strip()))
    return result


def _trusted_cad_line(line: str) -> bool:
    return any(pattern.fullmatch(line) for pattern in TRUSTED_CAD_PATTERNS)


def audit_macro_file(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    issues: list[dict[str, Any]] = []
    if not any(line.strip().lower() == "option explicit" for line in lines[:8]):
        issues.append(
            _issue(path, 1, "error", "missing_option_explicit", "Option Explicit is required")
        )

    sub_starts = 0
    sub_ends = 0
    for number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if re.match(r"(?i)^(public\s+|private\s+)?sub\s+[A-Za-z_]", stripped):
            sub_starts += 1
        if re.match(r"(?i)^end\s+sub\b", stripped):
            sub_ends += 1
        if re.search(r"SelectByID2\s*\([^\r\n]*[\"']SKETCH[\"']", line, re.IGNORECASE):
            issues.append(
                _issue(
                    path,
                    number,
                    "error",
                    "closed_sketch_reselection",
                    "generated code must not re-select a closed sketch by name",
                )
            )

    for number, code in _logical_lines(lines):
        if not code:
            continue
        for api, reason in BANNED_APIS.items():
            if re.search(rf"\b{re.escape(api)}\b", code, re.IGNORECASE):
                issues.append(_issue(path, number, "error", "banned_api", f"{api}: {reason}"))
        for issue_code, pattern, reason in DANGEROUS_PATTERNS:
            if pattern.search(code):
                issues.append(_issue(path, number, "error", issue_code, reason))

        if re.search(r"(?i)\b(?:CreateObject|GetObject)\s*\(", code):
            allowed = path.name == "00_setup.vba" and code in _ALLOWED_SETUP_FILESYSTEM_LINES
            if not allowed:
                issues.append(
                    _issue(
                        path,
                        number,
                        "error",
                        "automation_object_creation",
                        "automation-object creation is forbidden outside the exact logging helper",
                    )
                )
        if re.search(
            r"(?i)\b(?:FolderExists|CreateFolder|OpenTextFile)\b|\bstream\.(?:WriteLine|Close)\b",
            code,
        ):
            allowed = path.name == "00_setup.vba" and code in _ALLOWED_SETUP_FILESYSTEM_LINES
            if not allowed:
                issues.append(
                    _issue(
                        path,
                        number,
                        "error",
                        "filesystem_access",
                        "filesystem access is outside the exact deterministic logging helper",
                    )
                )

        if CAD_CALL_RE.search(code) and not _trusted_cad_line(code):
            issues.append(
                _issue(
                    path,
                    number,
                    "error",
                    "untrusted_cad_call",
                    "CAD call does not exactly match a trusted template/helper statement; comments are not authority",
                )
            )
    if sub_starts != sub_ends:
        issues.append(
            _issue(
                path,
                len(lines),
                "error",
                "unbalanced_sub",
                f"found {sub_starts} Sub declarations and {sub_ends} End Sub statements",
            )
        )
    if path.name not in {"00_setup.vba", "RUN_ALL.vba"} and "On Error GoTo" not in text:
        issues.append(
            _issue(path, 1, "error", "missing_error_handler", "feature macro lacks On Error GoTo")
        )
    return issues


def audit_macro_package(
    macro_dir: Path,
    report_path: Path | None = None,
    *,
    enforce: bool = True,
) -> dict[str, Any]:
    issues: list[dict[str, Any]] = []
    files = sorted(macro_dir.glob("*.vba"))
    for path in files:
        issues.extend(audit_macro_file(path))
    report = {
        "status": "pass" if not any(i["severity"] == "error" for i in issues) else "failed",
        "files_checked": len(files),
        "error_count": sum(i["severity"] == "error" for i in issues),
        "warning_count": sum(i["severity"] == "warning" for i in issues),
        "issues": issues,
    }
    if report_path is not None:
        atomic_write_json(report_path, report)
    if enforce and report["error_count"]:
        raise MacroAuditError(report)
    return report
