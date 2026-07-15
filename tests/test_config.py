from __future__ import annotations

from pipeline.config import Settings


def test_public_configuration_never_exposes_keys(tmp_path) -> None:
    settings = Settings(
        parts_dir=tmp_path,
        anthropic_api_key="anthropic-secret",
        openai_api_key="openai-secret",
    )
    public = str(settings.public_dict())
    assert "anthropic-secret" not in public
    assert "openai-secret" not in public
    assert settings.key_warnings == []


def test_missing_keys_report_both_degraded_paths(tmp_path) -> None:
    settings = Settings(parts_dir=tmp_path, anthropic_api_key=None, openai_api_key=None)
    assert len(settings.key_warnings) == 2
