"""Deterministic engineering and learning-loop reports for stage S7."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_SEVERITY_RANK = {"CRITICAL": 5, "HIGH": 4, "MEDIUM": 3, "LOW": 2, "INFO": 1}
_BAD_VERDICTS = {"MISSING", "MISPLACED", "WRONG_SIZE", "EXTRA"}


@dataclass(frozen=True, slots=True)
class EngineeringReviewResult:
    status: str
    engineering_review_path: Path
    learning_report_path: Path
    issue_counts: Mapping[str, int]
    open_issue_count: int

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["engineering_review_path"] = str(self.engineering_review_path)
        result["learning_report_path"] = str(self.learning_report_path)
        return result


def _plain(value: Any) -> Any:
    if hasattr(value, "model_dump") and callable(value.model_dump):
        value = value.model_dump(mode="json")
    elif hasattr(value, "dict") and callable(value.dict) and not isinstance(value, dict):
        value = value.dict()
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _load(value: Any, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, (str, os.PathLike)):
        path = Path(value)
        if not path.is_file():
            return default
        try:
            with path.open("r", encoding="utf-8-sig") as stream:
                return _plain(json.load(stream))
        except (OSError, json.JSONDecodeError):
            return default
    return _plain(value)


def _atomic_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text.rstrip() + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _safe_part_id(value: Any) -> str:
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "part")).strip(" ._-")
    return (normalized or "part")[:80]


def _severity(value: Any, *, default: str = "MEDIUM") -> str:
    normalized = str(value or default).upper()
    aliases = {"WARNING": "MEDIUM", "ERROR": "HIGH", "PASS": "INFO"}
    normalized = aliases.get(normalized, normalized)
    return normalized if normalized in _SEVERITY_RANK else default


def _summarize(value: Any, limit: int = 320) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        rendered = json.dumps(value, sort_keys=True, ensure_ascii=False)
    else:
        rendered = str(value).replace("\n", " ").strip()
    return rendered if len(rendered) <= limit else rendered[: limit - 1] + "…"


def _finding_id(item: Mapping[str, Any], fallback: str) -> str:
    return str(
        item.get("finding_id")
        or item.get("id")
        or item.get("check_id")
        or item.get("feature_id")
        or fallback
    )


def _review_findings(payload: Any) -> list[Mapping[str, Any]]:
    if isinstance(payload, Mapping):
        raw = payload.get("findings") or payload.get("review_findings") or []
    else:
        raw = payload or []
    return [item for item in raw if isinstance(item, Mapping)]


def _verification_checks(payload: Any) -> list[Mapping[str, Any]]:
    if isinstance(payload, Mapping):
        raw = payload.get("checks") or payload.get("feature_results") or []
        return [item for item in raw if isinstance(item, Mapping)]
    return []


def _disposition_records(payload: Any) -> list[Mapping[str, Any]]:
    if isinstance(payload, Mapping):
        raw = payload.get("dispositions") or payload.get("records") or []
    else:
        raw = payload or []
    return [item for item in raw if isinstance(item, Mapping)]


def _arbitration_records(payload: Any) -> list[Mapping[str, Any]]:
    if isinstance(payload, Mapping):
        raw = payload.get("rulings") or payload.get("decisions") or payload.get("results") or []
        if not raw and isinstance(payload.get("rounds"), list):
            raw = [
                {"round": round_record.get("round"), **dict(ruling)}
                for round_record in payload["rounds"]
                if isinstance(round_record, Mapping)
                for ruling in (round_record.get("rulings") or [])
                if isinstance(ruling, Mapping)
            ]
    else:
        raw = payload or []
    return [item for item in raw if isinstance(item, Mapping)]


def _collect_issues(
    *,
    verification: Any,
    prevalidation: Any,
    model_review: Any,
    arbitration: Any,
    dispositions: Any,
    sw_build: Any,
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for index, finding in enumerate(_review_findings(model_review), 1):
        severity = _severity(finding.get("severity"), default="HIGH")
        issues.append(
            {
                "source": "S2_REVIEW",
                "id": _finding_id(finding, f"review_{index}"),
                "severity": severity,
                "kind": str(finding.get("kind") or "model_discrepancy"),
                "message": _summarize(finding.get("evidence") or finding.get("message") or finding),
            }
        )

    ruled_ids = {
        str(item.get("finding_id") or item.get("id"))
        for item in _arbitration_records(arbitration)
        if str(item.get("ruling") or item.get("outcome") or "").lower()
        in {"confirm", "amend", "amended"}
    }
    # Confirmed/amended S2 findings remain audit entries, but only residual ones
    # need to drive the open-item count.
    for issue in issues:
        issue["resolved"] = issue["id"] in ruled_ids

    for index, check in enumerate(_verification_checks(verification), 1):
        verdict = str(check.get("verdict") or check.get("status") or "UNMEASURABLE").upper()
        if verdict == "OK" or verdict == "PASS":
            continue
        severity = _severity(
            check.get("severity"), default="HIGH" if verdict == "UNMEASURABLE" else "CRITICAL"
        )
        issues.append(
            {
                "source": "S7_VERIFY",
                "id": _finding_id(check, f"verification_{index}"),
                "severity": severity,
                "kind": verdict,
                "message": _summarize(check.get("message") or check),
                "resolved": False,
            }
        )

    for stage, payload in (("S5_PREVALIDATION", prevalidation), ("S6_SOLIDWORKS", sw_build)):
        if not isinstance(payload, Mapping):
            continue
        for index, message in enumerate(payload.get("errors") or [], 1):
            issues.append(
                {
                    "source": stage,
                    "id": f"{stage.lower()}_error_{index}",
                    "severity": "CRITICAL",
                    "kind": "stage_error",
                    "message": _summarize(message),
                    "resolved": False,
                }
            )
        for index, message in enumerate(payload.get("warnings") or [], 1):
            issues.append(
                {
                    "source": stage,
                    "id": f"{stage.lower()}_warning_{index}",
                    "severity": "MEDIUM",
                    "kind": "stage_warning",
                    "message": _summarize(message),
                    "resolved": False,
                }
            )
        status = str(payload.get("status") or "").lower()
        if status in {
            "unavailable",
            "manual_required",
            "blocked_prevalidation",
        } and not payload.get("warnings"):
            issues.append(
                {
                    "source": stage,
                    "id": f"{stage.lower()}_{status}",
                    "severity": "MEDIUM" if status == "manual_required" else "HIGH",
                    "kind": status,
                    "message": _summarize(
                        payload.get("manual_instructions") or f"Stage status is {status}"
                    ),
                    "resolved": False,
                }
            )

    for index, record in enumerate(_disposition_records(dispositions), 1):
        disposition = str(record.get("disposition") or "")
        overlays = [str(item) for item in record.get("overlays") or []]
        needs_human = bool(record.get("needs_human_input")) or "NEEDS_HUMAN_INPUT" in overlays
        if disposition == "EXCLUDED_INCOMPLETE" or needs_human:
            issues.append(
                {
                    "source": "S3_RESOLUTION",
                    "id": str(record.get("feature_id") or f"disposition_{index}"),
                    "severity": "CRITICAL" if disposition == "EXCLUDED_INCOMPLETE" else "HIGH",
                    "kind": disposition or "NEEDS_HUMAN_INPUT",
                    "message": _summarize(
                        record.get("reasons") or "Resolution requires human review"
                    ),
                    "resolved": False,
                }
            )
    return sorted(
        issues,
        key=lambda item: (-_SEVERITY_RANK[item["severity"]], item["source"], item["id"]),
    )


def _stage_line(label: str, payload: Any, *, missing: str = "not provided") -> str:
    if not isinstance(payload, Mapping):
        return f"{label}: {missing}"
    status = str(payload.get("status") or "unknown").upper()
    detail = ""
    if label == "S5 PREVALIDATION":
        detail = f"; watertight={payload.get('watertight')}; holes={payload.get('built_hole_count', '?')}/{payload.get('expected_hole_count', '?')}"
    elif label == "S6 SOLIDWORKS":
        detail = f"; automated={payload.get('automated', False)}"
    elif label == "S7 VERIFICATION":
        counts = payload.get("verdict_counts") or {}
        detail = (
            "; " + ", ".join(f"{key}={value}" for key, value in sorted(counts.items()))
            if counts
            else ""
        )
    return f"{label}: {status}{detail}"


def _overall_status(
    issues: Sequence[Mapping[str, Any]], prevalidation: Any, verification: Any, sw_build: Any
) -> str:
    stage_statuses = {
        str(payload.get("status") or "").lower()
        for payload in (prevalidation, verification, sw_build)
        if isinstance(payload, Mapping)
    }
    if stage_statuses & {"failed", "blocked_prevalidation", "unavailable"}:
        return "NOT_READY"
    open_issues = [item for item in issues if not item.get("resolved")]
    if any(item["severity"] in {"CRITICAL", "HIGH"} for item in open_issues):
        return "READY_WITH_OPEN_ITEMS"
    if "manual_required" in stage_statuses:
        return "READY_FOR_MANUAL_SOLIDWORKS"
    if open_issues:
        return "READY_WITH_OPEN_ITEMS"
    return "READY"


def _fix_brief(part_id: str, issues: Sequence[Mapping[str, Any]]) -> str:
    open_issues = [item for item in issues if not item.get("resolved")]
    lines = [
        "PASTE-READY FIXES BRIEF",
        f"Part: {part_id}",
        "Use only the committed build-plan numbers; do not invent replacement dimensions.",
    ]
    if not open_issues:
        lines.append("No unresolved engineering fixes were identified in this run.")
    else:
        for item in open_issues:
            lines.append(
                f"- [{item['severity']}] {item['source']} / {item['id']} / {item['kind']}: {item['message']}"
            )
    lines.append(
        "Re-run S5-S7 after each geometry or macro correction and retain the prior reports for comparison."
    )
    return "\n".join(lines)


def generate_engineering_review(
    part_id: str,
    output_dir: str | os.PathLike[str],
    *,
    verification: Any = None,
    prevalidation: Any = None,
    review_findings: Any = None,
    arbitration_log: Any = None,
    dispositions: Any = None,
    sw_build: Any = None,
    engineering_review_path: str | os.PathLike[str] | None = None,
    learning_report_path: str | os.PathLike[str] | None = None,
) -> EngineeringReviewResult:
    """Write the read-first engineering report and per-run learning report."""

    safe_id = _safe_part_id(part_id)
    output = Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    engineering_path = (
        Path(engineering_review_path).expanduser().resolve()
        if engineering_review_path
        else output / f"{safe_id}_engineering_review.txt"
    )
    learning_path = (
        Path(learning_report_path).expanduser().resolve()
        if learning_report_path
        else output / f"{safe_id}_learning_loop.txt"
    )

    verification_data = _load(verification, {})
    prevalidation_data = _load(prevalidation, {})
    findings_data = _load(review_findings, [])
    arbitration_data = _load(arbitration_log, [])
    disposition_data = _load(dispositions, [])
    sw_data = _load(sw_build, {})
    issues = _collect_issues(
        verification=verification_data,
        prevalidation=prevalidation_data,
        model_review=findings_data,
        arbitration=arbitration_data,
        dispositions=disposition_data,
        sw_build=sw_data,
    )
    open_issues = [item for item in issues if not item.get("resolved")]
    counts = {severity: 0 for severity in _SEVERITY_RANK}
    for issue in open_issues:
        counts[issue["severity"]] += 1
    status = _overall_status(issues, prevalidation_data, verification_data, sw_data)

    lines = [
        "DRAW2PART ENGINEERING REVIEW — READ THIS FIRST",
        f"PART: {safe_id}",
        f"OVERALL STATUS: {status}",
        f"OPEN ITEMS: {len(open_issues)} (CRITICAL {counts['CRITICAL']} / HIGH {counts['HIGH']} / MEDIUM {counts['MEDIUM']} / LOW {counts['LOW']})",
        "",
        "STAGE OUTCOMES",
        _stage_line("S5 PREVALIDATION", prevalidation_data),
        _stage_line("S6 SOLIDWORKS", sw_data),
        _stage_line("S7 VERIFICATION", verification_data),
        "",
        "SEVERITY-RANKED OPEN ITEMS",
    ]
    if not open_issues:
        lines.append("- None.")
    else:
        for item in open_issues:
            lines.append(
                f"- [{item['severity']}] {item['source']} | {item['id']} | {item['kind']}: {item['message']}"
            )

    model_findings = _review_findings(findings_data)
    rulings = _arbitration_records(arbitration_data)
    lines.extend(
        (
            "",
            "CODEX ↔ CLAUDE REVIEW TRAIL",
            f"Codex findings: {len(model_findings)}",
            f"Claude arbitration records: {len(rulings)}",
        )
    )
    for index, finding in enumerate(model_findings, 1):
        identifier = _finding_id(finding, f"review_{index}")
        ruling = next(
            (
                item
                for item in rulings
                if str(item.get("finding_id") or item.get("id")) == identifier
            ),
            None,
        )
        outcome = str(
            (ruling or {}).get("ruling") or (ruling or {}).get("outcome") or "UNRESOLVED"
        ).upper()
        lines.append(
            f"- {identifier}: {finding.get('kind', 'discrepancy')} → {outcome}; evidence={_summarize(finding.get('evidence'))}"
        )

    verification_checks = _verification_checks(verification_data)
    lines.extend(("", "FEATURE VERIFICATION", f"Checks recorded: {len(verification_checks)}"))
    for check in verification_checks:
        lines.append(
            f"- {_finding_id(check, '(unnamed)')}: {str(check.get('verdict') or check.get('status') or 'UNMEASURABLE').upper()} — {_summarize(check.get('message'))}"
        )
    lines.extend(("", _fix_brief(safe_id, issues)))
    _atomic_text(engineering_path, "\n".join(lines))

    learning_lines = [
        "DRAW2PART LEARNING-LOOP REPORT",
        f"PART: {safe_id}",
        f"RUN OUTCOME: {status}",
        "",
        "WHAT THE REVIEW GATE CHALLENGED",
    ]
    if model_findings:
        for finding in model_findings:
            learning_lines.append(
                f"- {_finding_id(finding, '(unnamed)')}: {finding.get('kind', 'discrepancy')} — {_summarize(finding.get('evidence'))}"
            )
    else:
        learning_lines.append("- No Codex discrepancies were recorded.")
    learning_lines.extend(("", "WHAT ARBITRATION CHANGED OR CONFIRMED"))
    if rulings:
        for ruling in rulings:
            learning_lines.append(
                f"- {_finding_id(ruling, '(unnamed)')}: {str(ruling.get('ruling') or ruling.get('outcome') or 'unknown').upper()} — {_summarize(ruling.get('reasoning'))}"
            )
    else:
        learning_lines.append("- No arbitration records were present.")
    learning_lines.extend(("", "WHAT GEOMETRY VERIFICATION FOUND"))
    geometry_issues = [
        item
        for item in open_issues
        if item["source"] in {"S5_PREVALIDATION", "S6_SOLIDWORKS", "S7_VERIFY"}
    ]
    if geometry_issues:
        learning_lines.extend(
            f"- [{item['severity']}] {item['id']}: {item['message']}" for item in geometry_issues
        )
    else:
        learning_lines.append("- No unresolved geometry/build findings were recorded.")
    # Required terminal section: keep this literally last for copy/paste use.
    learning_lines.extend(("", _fix_brief(safe_id, issues)))
    learning_text = "\n".join(learning_lines)
    _atomic_text(learning_path, learning_text)

    # The canonical path is the UI's latest report; retain an immutable copy
    # keyed by the shared pipeline run id so learning history is genuinely
    # per-run instead of being overwritten by the next execution.
    run_id = ""
    if isinstance(arbitration_data, Mapping):
        run_id = str(arbitration_data.get("run_id") or "")
    if not run_id and isinstance(sw_data, Mapping):
        run_id = str(sw_data.get("run_id") or "")
    safe_run_id = re.sub(r"[^A-Za-z0-9._-]+", "_", run_id).strip("._-")
    if safe_run_id:
        history_path = output / "run_history" / f"{safe_run_id}_{safe_id}_learning_loop.txt"
        _atomic_text(history_path, learning_text)

    return EngineeringReviewResult(
        status, engineering_path, learning_path, counts, len(open_issues)
    )


write_engineering_review = generate_engineering_review
generate_review = generate_engineering_review


__all__ = [
    "EngineeringReviewResult",
    "generate_engineering_review",
    "generate_review",
    "write_engineering_review",
]
