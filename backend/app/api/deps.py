from fastapi import Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.models.user import User
from app.services.ai.anthropic_provider import AnthropicProvider
from app.services.ai.gemini_provider import GeminiProvider
from app.services.ai.openai_provider import OpenAIProvider
from app.services.ai.orchestrator import AIOrchestrator
from app.services.ai.provider import AIProvider, AIProviderNotConfiguredError

# Phase 1 has no login flow yet. Every request resolves to this single seeded
# account so the data model (user_id scoping, isolation) is already real and
# won't need reshaping when real authentication is added.
DEMO_USER_EMAIL = "demo@correspond.app"


def get_current_user(db: Session = Depends(get_db)) -> User:
    user = db.query(User).filter(User.email == DEMO_USER_EMAIL).first()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Demo user not provisioned. Restart the API to run startup seeding.",
        )
    return user


def _build_provider(name: str, settings: Settings) -> AIProvider:
    if name == "anthropic":
        return AnthropicProvider(
            api_key=settings.anthropic_api_key,
            model=settings.anthropic_model,
            timeout_seconds=settings.anthropic_timeout_seconds,
        )
    if name == "openai":
        return OpenAIProvider(
            api_key=settings.openai_api_key,
            model=settings.openai_model,
            timeout_seconds=settings.openai_timeout_seconds,
        )
    if name == "gemini":
        return GeminiProvider(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            timeout_seconds=settings.gemini_timeout_seconds,
        )
    # Unreachable: Settings._validate_provider_choice already restricts
    # ai_primary_provider/ai_fallback_provider to {"anthropic", "openai", "gemini", "none"}.
    raise ValueError(f"Unknown AI provider {name!r}")


_MODEL_SETTING_BY_PROVIDER = {
    "anthropic": "anthropic_model",
    "openai": "openai_model",
    "gemini": "gemini_model",
}


def _model_name_for(name: str, settings: Settings) -> str:
    return getattr(settings, _MODEL_SETTING_BY_PROVIDER[name])


def get_ai_orchestrator(settings: Settings = Depends(get_settings)) -> AIOrchestrator:
    """Builds the primary/fallback provider pair from settings on every
    request, as a real FastAPI dependency rather than a module-level
    singleton -- so tests can swap it out with
    `app.dependency_overrides[get_ai_orchestrator] = ...` without touching
    application code. This is the seam that keeps the route and business
    logic ignorant of which vendor(s) (or fakes) are behind it.

    A provider that fails to construct (missing API key) is not fatal by
    itself -- it's recorded as that provider being unavailable, and the
    orchestrator treats "primary unavailable" as just another
    fallback-eligible condition. Only when *neither* provider is usable does
    this raise AIProviderNotConfiguredError, which the route maps to 503.
    """
    primary_name = settings.ai_primary_provider
    fallback_name = settings.ai_fallback_provider if settings.ai_fallback_provider != "none" else None

    primary: AIProvider | None = None
    primary_unavailable = None
    try:
        primary = _build_provider(primary_name, settings)
    except AIProviderNotConfiguredError as exc:
        primary_unavailable = exc

    fallback: AIProvider | None = None
    fallback_unavailable = None
    if fallback_name is not None:
        try:
            fallback = _build_provider(fallback_name, settings)
        except AIProviderNotConfiguredError as exc:
            fallback_unavailable = exc

    if primary is None and fallback is None:
        detail = f"No AI provider is configured. Primary ({primary_name}): {primary_unavailable}."
        if fallback_name is not None:
            detail += f" Fallback ({fallback_name}): {fallback_unavailable}."
        raise AIProviderNotConfiguredError(detail, provider="none")

    return AIOrchestrator(
        primary=primary,
        primary_name=primary_name,
        primary_model=_model_name_for(primary_name, settings),
        primary_unavailable=primary_unavailable,
        fallback=fallback,
        fallback_name=fallback_name,
        fallback_model=_model_name_for(fallback_name, settings) if fallback_name is not None else None,
        fallback_unavailable=fallback_unavailable,
    )
