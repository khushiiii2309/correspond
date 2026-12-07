"""Tests for app/api/deps.py's AI provider construction.

get_ai_orchestrator() wires Settings into AnthropicProvider/OpenAIProvider/
GeminiProvider and an AIOrchestrator. These call it directly as a plain
function (bypassing FastAPI's Depends() resolution, same style as
test_config.py calling _check_for_unknown_ai_env_vars directly) and
construct providers with a dummy key -- none of the three SDKs makes a
network call at construction time, so no real API key or network access is
needed.
"""

import pytest

from app.api.deps import get_ai_orchestrator
from app.core.config import Settings
from app.services.ai.anthropic_provider import AnthropicProvider
from app.services.ai.gemini_provider import GeminiProvider
from app.services.ai.openai_provider import OpenAIProvider
from app.services.ai.provider import AIProviderNotConfiguredError

_KEY_FIELD = {"anthropic": "anthropic_api_key", "openai": "openai_api_key", "gemini": "gemini_api_key"}
_MODEL_FIELD = {"anthropic": "anthropic_model", "openai": "openai_model", "gemini": "gemini_model"}


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


@pytest.mark.parametrize(
    "primary_name,expected_cls",
    [("anthropic", AnthropicProvider), ("openai", OpenAIProvider), ("gemini", GeminiProvider)],
)
def test_each_provider_can_be_primary_with_no_fallback(primary_name, expected_cls):
    settings = _settings(
        ai_primary_provider=primary_name,
        ai_fallback_provider="none",
        **{_KEY_FIELD[primary_name]: "dummy-test-key"},
    )

    orchestrator = get_ai_orchestrator(settings)

    assert isinstance(orchestrator._primary, expected_cls)
    assert orchestrator._primary_name == primary_name
    assert orchestrator._primary_model == getattr(settings, _MODEL_FIELD[primary_name])
    assert orchestrator._fallback is None
    assert orchestrator._fallback_name is None


@pytest.mark.parametrize(
    "primary_name,fallback_name",
    [
        ("gemini", "anthropic"),
        ("gemini", "openai"),
        ("anthropic", "gemini"),
        ("openai", "gemini"),
    ],
)
def test_gemini_pairs_with_either_other_provider_in_either_direction(primary_name, fallback_name):
    settings = _settings(
        ai_primary_provider=primary_name,
        ai_fallback_provider=fallback_name,
        **{_KEY_FIELD[primary_name]: "dummy-test-key", _KEY_FIELD[fallback_name]: "dummy-test-key"},
    )

    orchestrator = get_ai_orchestrator(settings)

    assert orchestrator._primary_name == primary_name
    assert orchestrator._fallback_name == fallback_name
    assert orchestrator._fallback is not None


def test_gemini_primary_missing_key_falls_back_to_configured_anthropic():
    """A missing GEMINI_API_KEY is a construction-time failure, not fatal by
    itself -- get_ai_orchestrator records it as "primary unavailable" and the
    orchestrator treats it like any other fallback-eligible condition."""
    settings = _settings(
        ai_primary_provider="gemini", ai_fallback_provider="anthropic", anthropic_api_key="dummy-test-key"
    )

    orchestrator = get_ai_orchestrator(settings)

    assert orchestrator._primary is None
    assert orchestrator._primary_unavailable is not None
    assert isinstance(orchestrator._fallback, AnthropicProvider)


def test_neither_gemini_primary_nor_fallback_configured_raises_not_configured():
    settings = _settings(ai_primary_provider="gemini", ai_fallback_provider="none")

    with pytest.raises(AIProviderNotConfiguredError):
        get_ai_orchestrator(settings)


def test_gemini_api_key_never_appears_in_not_configured_error():
    """Even the config-error path must not echo back whatever happened to be
    in the key field (there's nothing there when it's unset, but the
    message text itself must name the env var, not any secret value)."""
    settings = _settings(ai_primary_provider="gemini", ai_fallback_provider="none")

    with pytest.raises(AIProviderNotConfiguredError) as exc_info:
        get_ai_orchestrator(settings)

    assert "GEMINI_API_KEY" in str(exc_info.value)
