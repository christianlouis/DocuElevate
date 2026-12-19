"""Tests for the single default AI model constant."""

from app.config import DEFAULT_AI_MODEL, Settings


def test_default_model_is_not_retired_model():
    assert DEFAULT_AI_MODEL != "gpt-4o-mini"


def test_settings_default_uses_constant():
    assert Settings.model_fields["openai_model"].default == DEFAULT_AI_MODEL


def test_no_retired_model_in_app_sources():
    import pathlib

    offenders = [str(p) for p in pathlib.Path("app").rglob("*.py") if "gpt-4o-mini" in p.read_text(encoding="utf-8")]
    assert offenders == []
