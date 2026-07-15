"""Environment-backed configuration for Draw2Part.

No API client is constructed here and secrets are never included in the public
configuration returned to the web UI.  Relative paths are always anchored to
the repository, not to the caller's current working directory.
"""

from __future__ import annotations

import os
import platform
from functools import lru_cache
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

ROOT_DIR = Path(__file__).resolve().parents[1]
load_dotenv(ROOT_DIR / ".env", override=False)


def _bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _path_env(name: str, default: str) -> Path:
    path = Path(os.getenv(name, default)).expanduser()
    return path.resolve() if path.is_absolute() else (ROOT_DIR / path).resolve()


def _optional_path_env(name: str) -> Path | None:
    value = os.getenv(name)
    if not value or not value.strip():
        return None
    path = Path(value.strip()).expanduser()
    return path.resolve() if path.is_absolute() else (ROOT_DIR / path).resolve()


class Settings(BaseModel):
    """Validated process configuration.

    API keys are optional so the documented degraded paths remain usable.  The
    ``key_warnings`` property tells the server what banner to display.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    root_dir: Path = ROOT_DIR
    parts_dir: Path = Field(default_factory=lambda: _path_env("PARTS_DIR", "./parts"))
    oda_converter: Path = Field(
        default_factory=lambda: _path_env(
            "ODA_CONVERTER", "C:/Program Files/ODA/ODAFileConverter/ODAFileConverter.exe"
        )
    )
    tesseract_cmd: str | None = Field(default_factory=lambda: os.getenv("TESSERACT_CMD") or None)
    ocr_timeout_seconds: float = Field(
        default_factory=lambda: float(os.getenv("OCR_TIMEOUT_SECONDS", "30")), ge=1, le=300
    )
    ocr_total_timeout_seconds: float = Field(
        default_factory=lambda: float(os.getenv("OCR_TOTAL_TIMEOUT_SECONDS", "120")),
        ge=1,
        le=1800,
    )
    ocr_max_dimension_crops: int = Field(
        default_factory=lambda: int(os.getenv("OCR_MAX_DIMENSION_CROPS", "200")),
        ge=0,
        le=2000,
    )
    ocr_max_total_pixels: int = Field(
        default_factory=lambda: int(os.getenv("OCR_MAX_TOTAL_PIXELS", "50000000")),
        ge=1,
        le=2_000_000_000,
    )
    ocr_max_tokens: int = Field(
        default_factory=lambda: int(os.getenv("OCR_MAX_TOKENS", "5000")), ge=1, le=100_000
    )

    anthropic_api_key: str | None = Field(
        default_factory=lambda: os.getenv("ANTHROPIC_API_KEY") or None
    )
    openai_api_key: str | None = Field(default_factory=lambda: os.getenv("OPENAI_API_KEY") or None)
    claude_model: str = Field(default_factory=lambda: os.getenv("CLAUDE_MODEL", "claude-sonnet-5"))
    codex_model: str = Field(default_factory=lambda: os.getenv("CODEX_MODEL", "gpt-5.3-codex"))
    codex_vision_model: str = Field(
        default_factory=lambda: os.getenv("CODEX_VISION_MODEL", "gpt-5.6")
    )
    openai_reasoning_effort: str = Field(
        default_factory=lambda: os.getenv("OPENAI_REASONING_EFFORT", "medium")
    )

    max_image_long_edge: int = Field(
        default_factory=lambda: int(os.getenv("MAX_IMAGE_LONG_EDGE", "2576")), ge=512, le=8000
    )
    cap_pdf_long_edge: bool = Field(default_factory=lambda: _bool_env("CAP_PDF_LONG_EDGE", True))
    max_pdf_pages: int = Field(
        default_factory=lambda: int(os.getenv("MAX_PDF_PAGES", "25")), ge=1, le=500
    )
    arbitration_max_rounds: int = Field(
        default_factory=lambda: int(os.getenv("ARBITRATION_MAX_ROUNDS", "2")), ge=0, le=5
    )
    commit_mode: bool = Field(default_factory=lambda: _bool_env("COMMIT_MODE", True))
    strict_gate: bool = Field(default_factory=lambda: _bool_env("STRICT_GATE", False))
    macro_advisory_max_calls: int = Field(
        default_factory=lambda: int(os.getenv("MACRO_ADVISORY_MAX_CALLS", "5")), ge=0, le=100
    )
    enable_hole_wizard: bool = Field(
        default_factory=lambda: _bool_env("MTI_ENABLE_HOLE_WIZARD", False)
    )
    enable_solidworks_build: bool = Field(
        default_factory=lambda: _bool_env(
            "MTI_ENABLE_SOLIDWORKS_BUILD", platform.system() == "Windows"
        )
    )
    macro_project: Path | None = Field(
        default_factory=lambda: _optional_path_env("SOLIDWORKS_MACRO_PROJECT")
    )
    macro_project_sha256: str | None = Field(
        default_factory=lambda: os.getenv("SOLIDWORKS_MACRO_PROJECT_SHA256") or None
    )
    macro_project_build_plan_hash: str | None = Field(
        default_factory=lambda: os.getenv("SOLIDWORKS_MACRO_BUILD_PLAN_SHA256") or None
    )
    max_upload_mb: int = Field(
        default_factory=lambda: int(os.getenv("MAX_UPLOAD_MB", "100")), ge=1, le=2048
    )
    api_timeout_seconds: float = Field(
        default_factory=lambda: float(os.getenv("API_TIMEOUT_SECONDS", "300")), ge=10, le=1800
    )

    claude_input_usd_per_mtok: float = Field(
        default_factory=lambda: float(os.getenv("CLAUDE_INPUT_USD_PER_MTOK", "2")), ge=0
    )
    claude_output_usd_per_mtok: float = Field(
        default_factory=lambda: float(os.getenv("CLAUDE_OUTPUT_USD_PER_MTOK", "10")), ge=0
    )
    codex_input_usd_per_mtok: float = Field(
        default_factory=lambda: float(os.getenv("CODEX_INPUT_USD_PER_MTOK", "1.75")), ge=0
    )
    codex_output_usd_per_mtok: float = Field(
        default_factory=lambda: float(os.getenv("CODEX_OUTPUT_USD_PER_MTOK", "14")), ge=0
    )
    codex_vision_input_usd_per_mtok: float = Field(
        default_factory=lambda: float(os.getenv("CODEX_VISION_INPUT_USD_PER_MTOK", "5")), ge=0
    )
    codex_vision_output_usd_per_mtok: float = Field(
        default_factory=lambda: float(os.getenv("CODEX_VISION_OUTPUT_USD_PER_MTOK", "30")), ge=0
    )

    _directories_ready: bool = PrivateAttr(default=False)

    @field_validator("openai_reasoning_effort")
    @classmethod
    def validate_effort(cls, value: str) -> str:
        allowed = {"none", "low", "medium", "high", "xhigh", "max"}
        if value not in allowed:
            raise ValueError(f"must be one of {sorted(allowed)}")
        return value

    def ensure_directories(self) -> None:
        self.parts_dir.mkdir(parents=True, exist_ok=True)
        object.__setattr__(self, "_directories_ready", True)

    @property
    def key_warnings(self) -> list[str]:
        warnings: list[str] = []
        if not self.anthropic_api_key:
            warnings.append(
                "Missing ANTHROPIC_API_KEY in .env: new extraction and arbitration are unavailable."
            )
        if not self.openai_api_key:
            warnings.append(
                "Missing OPENAI_API_KEY in .env: independent Codex drawing review is skipped; "
                + (
                    "Claude will perform advisory S4 macro review."
                    if self.anthropic_api_key
                    else "S4 advisory model review is also skipped."
                )
            )
        return warnings

    def public_dict(self) -> dict[str, Any]:
        return {
            "models": {
                "claude": self.claude_model,
                "codex": self.codex_model,
                "codex_vision": self.codex_vision_model,
            },
            "capabilities": {
                "anthropic": bool(self.anthropic_api_key),
                "openai": bool(self.openai_api_key),
                "solidworks_requested": self.enable_solidworks_build,
                "windows": platform.system() == "Windows",
                "oda_converter": self.oda_converter.is_file(),
            },
            "defaults": {
                "commit_mode": self.commit_mode,
                "strict_gate": self.strict_gate,
                "arbitration_rounds": self.arbitration_max_rounds,
            },
            "warnings": self.key_warnings,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_directories()
    return settings


def reset_settings_cache() -> None:
    """Test helper used after changing environment variables."""

    get_settings.cache_clear()
