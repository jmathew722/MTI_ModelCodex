"""Structured response contracts for provider-owned review stages."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReviewFinding(StrictModel):
    id: str = Field(description="Stable finding id, for example RV-001")
    kind: Literal[
        "value_mismatch",
        "missing_dim",
        "phantom_feature",
        "count_mismatch",
        "unit_error",
        "tolerance_error",
        "other",
    ]
    claude_said: str = ""
    evidence: str
    region: list[float] | None = Field(
        default=None, description="[x0,y0,x1,y1] in normalized image coordinates"
    )
    view_id: str | None = None
    severity: Literal["info", "warning", "error", "critical"] = "warning"
    target_id: str | None = Field(
        default=None, description="Feature or dimension id challenged by this finding"
    )
    field: str | None = Field(
        default=None,
        description=(
            "Exact dotted field relative to target_id that is challenged; required before "
            "arbitration may mechanically amend a value"
        ),
    )


class ReviewFindings(StrictModel):
    findings: list[ReviewFinding] = Field(default_factory=list)


class ArbitrationRuling(StrictModel):
    finding_id: str
    ruling: Literal["confirm", "amend", "unresolved"]
    target_id: str | None = None
    field: str | None = None
    amended_value: float | str | int | None = None
    amended_candidates: list[float] = Field(default_factory=list)
    reasoning: str
    confidence: float = Field(default=0.5, ge=0, le=1)

    @model_validator(mode="after")
    def amendment_has_payload(self) -> ArbitrationRuling:
        if self.ruling == "amend" and not self.field:
            raise ValueError("amend rulings require a target field")
        return self


class ArbitrationResponse(StrictModel):
    rulings: list[ArbitrationRuling] = Field(default_factory=list)


class FragmentUse(StrictModel):
    fragment_id: str
    used_exactly: bool


class MacroAssembly(StrictModel):
    file_text: str
    fragments: list[FragmentUse]
    notes: list[str] = Field(default_factory=list)


class MacroReviewFinding(StrictModel):
    file: str
    severity: Literal["info", "warning", "error"]
    concern: str
    recommendation: str = ""


class MacroPackageReview(StrictModel):
    findings: list[MacroReviewFinding] = Field(default_factory=list)


def schema_without_titles(model: type[BaseModel]) -> dict[str, Any]:
    """Return a provider-friendly JSON schema with cosmetic titles removed."""

    schema = model.model_json_schema()

    def scrub(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: scrub(item) for key, item in value.items() if key != "title"}
        if isinstance(value, list):
            return [scrub(item) for item in value]
        return value

    return scrub(schema)
