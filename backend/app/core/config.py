from functools import lru_cache
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_VALID_PROVIDER_NAMES = {"anthropic", "openai", "gemini"}
# Prefixes that belong to this app's AI configuration. A typo'd or
# never-wired-up variable under one of these prefixes (e.g. AI_MODEL instead
# of ANTHROPIC_MODEL) previously failed silently: pydantic-settings only
# reads the env vars it knows about and `extra="ignore"` swallows the rest,
# so the app would quietly fall back to a default instead of erroring. See
# _check_for_unknown_ai_env_vars below, which catches that class of mistake
# specifically (pydantic-settings' own extra="forbid" does not — it was
# verified in this project not to reject stray dotenv/env-var keys).
_AI_ENV_PREFIXES = ("ANTHROPIC_", "OPENAI_", "GEMINI_", "AI_")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "development"
    database_url: str = "postgresql+psycopg://correspond:correspond@localhost:5433/correspond"
    cors_origins: str = "http://localhost:5173"

    # Which provider serves classification requests first, and which one (if
    # any) the orchestrator falls back to on an eligible failure. "none"
    # disables fallback entirely. See app/services/ai/orchestrator.py.
    ai_primary_provider: str = "anthropic"
    ai_fallback_provider: str = "none"

    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-haiku-5-5"
    anthropic_timeout_seconds: float = 30.0

    openai_api_key: str | None = None
    openai_model: str = "gpt-4o-mini"
    openai_timeout_seconds: float = 30.0

    gemini_api_key: str | None = None
    gemini_model: str = "gemini-flash-latest"
    gemini_timeout_seconds: float = 30.0

    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_redirect_uri: str | None = None

    @model_validator(mode="after")
    def _validate_provider_choice(self) -> "Settings":
        if self.ai_primary_provider not in _VALID_PROVIDER_NAMES:
            raise ValueError(
                f"AI_PRIMARY_PROVIDER={self.ai_primary_provider!r} is not valid. "
                f"Must be one of: {sorted(_VALID_PROVIDER_NAMES)}."
            )
        if self.ai_fallback_provider not in (_VALID_PROVIDER_NAMES | {"none"}):
            raise ValueError(
                f"AI_FALLBACK_PROVIDER={self.ai_fallback_provider!r} is not valid. "
                f"Must be one of: {sorted(_VALID_PROVIDER_NAMES)} or 'none'."
            )
        if self.ai_fallback_provider == self.ai_primary_provider:
            raise ValueError(
                "AI_FALLBACK_PROVIDER must differ from AI_PRIMARY_PROVIDER "
                f"(both are {self.ai_primary_provider!r}). Set AI_FALLBACK_PROVIDER=none to disable fallback."
            )
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


def _known_ai_env_names() -> set[str]:
    return {name.upper() for name in Settings.model_fields if name.upper().startswith(_AI_ENV_PREFIXES)}


def _check_for_unknown_ai_env_vars(env_file: Path) -> None:
    """Fail loudly on an AI_*/ANTHROPIC_*/OPENAI_* key in .env that doesn't
    match any real setting -- the exact mistake that silently produced a
    default-model fallback before (AI_MODEL / AI_PROVIDER were never read).
    """
    if not env_file.is_file():
        return

    known = _known_ai_env_names()
    unknown: list[str] = []
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if key.upper().startswith(_AI_ENV_PREFIXES) and key.upper() not in known:
            unknown.append(key)

    if unknown:
        raise ValueError(
            f"Unrecognized AI configuration variable(s) in {env_file}: {', '.join(unknown)}. "
            f"Valid names are: {', '.join(sorted(known))}. "
            "Remove or rename these -- an unrecognized name is silently ignored otherwise."
        )


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    _check_for_unknown_ai_env_vars(Path(str(settings.model_config.get("env_file", ".env"))))
    return settings
