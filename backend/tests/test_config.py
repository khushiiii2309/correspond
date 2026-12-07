"""Tests for the AI provider configuration validation in app/core/config.py.

These construct Settings directly (bypassing the lru_cache'd get_settings())
so each test gets a fresh instance from explicit env vars, never from the
real backend/.env.
"""

import pytest
from pydantic import ValidationError

from app.core.config import Settings, _check_for_unknown_ai_env_vars


def _settings(**overrides) -> Settings:
    # extra="ignore" on Settings means unset fields fall back to their
    # defaults; env_file=None so a real .env on disk can't leak into these.
    return Settings(_env_file=None, **overrides)


def test_defaults_are_valid():
    settings = _settings()
    assert settings.ai_primary_provider == "anthropic"
    assert settings.ai_fallback_provider == "none"


def test_valid_explicit_provider_pair():
    settings = _settings(ai_primary_provider="openai", ai_fallback_provider="anthropic")
    assert settings.ai_primary_provider == "openai"
    assert settings.ai_fallback_provider == "anthropic"


def test_fallback_none_is_valid_even_though_not_a_real_provider_name():
    settings = _settings(ai_primary_provider="anthropic", ai_fallback_provider="none")
    assert settings.ai_fallback_provider == "none"


def test_gemini_is_a_valid_primary_provider():
    settings = _settings(ai_primary_provider="gemini", ai_fallback_provider="none")
    assert settings.ai_primary_provider == "gemini"


def test_gemini_is_a_valid_fallback_provider():
    settings = _settings(ai_primary_provider="anthropic", ai_fallback_provider="gemini")
    assert settings.ai_fallback_provider == "gemini"


def test_gemini_default_model_is_set():
    settings = _settings()
    assert settings.gemini_model == "gemini-flash-latest"
    assert settings.gemini_api_key is None


def test_invalid_primary_provider_name_rejected():
    with pytest.raises(ValidationError, match="AI_PRIMARY_PROVIDER"):
        _settings(ai_primary_provider="bedrock")


def test_invalid_fallback_provider_name_rejected():
    with pytest.raises(ValidationError, match="AI_FALLBACK_PROVIDER"):
        _settings(ai_fallback_provider="bedrock")


def test_primary_same_as_fallback_rejected():
    with pytest.raises(ValidationError, match="must differ"):
        _settings(ai_primary_provider="anthropic", ai_fallback_provider="anthropic")


def test_unknown_ai_env_var_in_dotenv_rejected(tmp_path):
    """Reproduces the exact real-world mistake: AI_PROVIDER/AI_MODEL were
    typed instead of AI_PRIMARY_PROVIDER/ANTHROPIC_MODEL, and silently did
    nothing because pydantic-settings ignores unmatched keys by default."""
    env_file = tmp_path / ".env"
    env_file.write_text("AI_PROVIDER=anthropic\nAI_MODEL=claude-sonnet-4-5\nANTHROPIC_API_KEY=sk-ant-test\n")

    with pytest.raises(ValueError, match="AI_PROVIDER, AI_MODEL"):
        _check_for_unknown_ai_env_vars(env_file)


def test_known_ai_env_vars_in_dotenv_pass(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "AI_PRIMARY_PROVIDER=anthropic\nAI_FALLBACK_PROVIDER=openai\n"
        "ANTHROPIC_API_KEY=x\nANTHROPIC_MODEL=claude-haiku-5-5\nOPENAI_API_KEY=y\nOPENAI_MODEL=gpt-4o-mini\n"
        "GEMINI_API_KEY=z\nGEMINI_MODEL=gemini-flash-latest\n"
    )
    _check_for_unknown_ai_env_vars(env_file)  # must not raise


def test_non_ai_unknown_env_vars_in_dotenv_are_not_flagged(tmp_path):
    """The scan is scoped to AI_*/ANTHROPIC_*/OPENAI_* -- an unrelated typo
    elsewhere in .env is out of scope for this check (pydantic-settings'
    own extra="ignore" still governs those, unchanged)."""
    env_file = tmp_path / ".env"
    env_file.write_text("SOME_UNRELATED_FUTURE_FLAG=true\nANTHROPIC_API_KEY=x\n")
    _check_for_unknown_ai_env_vars(env_file)  # must not raise


def test_missing_env_file_is_not_an_error(tmp_path):
    _check_for_unknown_ai_env_vars(tmp_path / "does-not-exist.env")  # must not raise
