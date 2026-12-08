import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from app.services.ai.provider import AIProvider, AIProviderError, FailureCategory, is_fallback_eligible
from app.services.ai.schemas import AIClassificationResult

logger = logging.getLogger("app.ai.orchestrator")

_OPERATION = "classify_email"


@dataclass(frozen=True)
class ClassificationOutcome:
    """What classify_email() actually did, for the caller to persist/display.

    `result` is the validated classification itself; the rest is metadata
    about which provider produced it. Not persisted to the database (see
    app/services/classification_ai.py) -- it's returned so the route can
    show it in the immediate response, per the "UI transparency" requirement,
    without a schema migration.
    """

    result: AIClassificationResult
    provider_used: str
    model_used: str
    fallback_used: bool
    fallback_reason: FailureCategory | None = None


class AIOrchestrator:
    """Coordinates a primary AIProvider and an optional fallback AIProvider
    behind one `classify_email` entry point, with bounded (at most one hop)
    automatic fallback on an eligible failure.

    Neither provider is constructed with any knowledge of the other, or of
    this class -- only the orchestrator (and the factory that builds it in
    app/api/deps.py) knows that a primary/fallback pair exists. A provider
    may also be unavailable at construction time (e.g. missing API key);
    that's passed in as `primary`/`fallback` being None plus the
    corresponding *_unavailable error, so a "not configured" primary is
    handled by the exact same fallback path as a runtime failure, rather
    than needing special-cased branching.
    """

    def __init__(
        self,
        *,
        primary: AIProvider | None,
        primary_name: str,
        primary_model: str,
        primary_unavailable: AIProviderError | None = None,
        fallback: AIProvider | None = None,
        fallback_name: str | None = None,
        fallback_model: str | None = None,
        fallback_unavailable: AIProviderError | None = None,
    ) -> None:
        self._primary = primary
        self._primary_name = primary_name
        self._primary_model = primary_model
        self._primary_unavailable = primary_unavailable
        self._fallback = fallback
        self._fallback_name = fallback_name
        self._fallback_model = fallback_model
        self._fallback_unavailable = fallback_unavailable

    def classify_email(
        self, *, sender: str, subject: str, body_text: str, received_at: datetime | None = None
    ) -> ClassificationOutcome:
        email = {"sender": sender, "subject": subject, "body_text": body_text, "received_at": received_at}
        outcome, primary_error = self._run_primary(**email)
        if outcome is not None:
            return outcome
        assert primary_error is not None

        if not self._fallback_available(primary_error):
            raise primary_error

        return self._run_fallback(**email, primary_error=primary_error)

    def _fallback_available(self, primary_error: AIProviderError) -> bool:
        if self._fallback_name is None:
            return False  # fallback disabled (AI_FALLBACK_PROVIDER=none)
        if self._fallback is None:
            return False  # fallback configured by name but not usable (e.g. missing key)
        return is_fallback_eligible(primary_error.category)

    def _run_primary(
        self, *, sender: str, subject: str, body_text: str, received_at: datetime | None
    ) -> tuple[ClassificationOutcome | None, AIProviderError | None]:
        if self._primary is None:
            assert self._primary_unavailable is not None
            self._log_attempt(
                provider=self._primary_name,
                model=self._primary_model,
                duration_s=0.0,
                error=self._primary_unavailable,
                fallback_triggered=False,
            )
            return None, self._primary_unavailable

        started = time.monotonic()
        try:
            result = self._primary.classify_email(
                sender=sender, subject=subject, body_text=body_text, received_at=received_at
            )
        except AIProviderError as exc:
            self._log_attempt(
                provider=self._primary_name,
                model=self._primary_model,
                duration_s=time.monotonic() - started,
                error=exc,
                fallback_triggered=False,
            )
            return None, exc

        self._log_attempt(
            provider=self._primary_name,
            model=self._primary_model,
            duration_s=time.monotonic() - started,
            error=None,
            fallback_triggered=False,
        )
        outcome = ClassificationOutcome(
            result=result, provider_used=self._primary_name, model_used=self._primary_model, fallback_used=False
        )
        return outcome, None

    def _run_fallback(
        self, *, sender: str, subject: str, body_text: str, received_at: datetime | None, primary_error: AIProviderError
    ) -> ClassificationOutcome:
        assert self._fallback is not None and self._fallback_name is not None and self._fallback_model is not None

        started = time.monotonic()
        try:
            result = self._fallback.classify_email(
                sender=sender, subject=subject, body_text=body_text, received_at=received_at
            )
        except AIProviderError as fallback_error:
            self._log_attempt(
                provider=self._fallback_name,
                model=self._fallback_model,
                duration_s=time.monotonic() - started,
                error=fallback_error,
                fallback_triggered=True,
                fallback_reason=primary_error.category,
            )
            raise AIProviderError(
                f"Both providers failed. Primary ({self._primary_name}): {primary_error.category.value}. "
                f"Fallback ({self._fallback_name}): {fallback_error.category.value}.",
                provider=f"{self._primary_name}+{self._fallback_name}",
                category=FailureCategory.UNKNOWN,
            ) from fallback_error

        self._log_attempt(
            provider=self._fallback_name,
            model=self._fallback_model,
            duration_s=time.monotonic() - started,
            error=None,
            fallback_triggered=True,
            fallback_reason=primary_error.category,
        )
        return ClassificationOutcome(
            result=result,
            provider_used=self._fallback_name,
            model_used=self._fallback_model,
            fallback_used=True,
            fallback_reason=primary_error.category,
        )

    def _log_attempt(
        self,
        *,
        provider: str,
        model: str,
        duration_s: float,
        error: AIProviderError | None,
        fallback_triggered: bool,
        fallback_reason: FailureCategory | None = None,
    ) -> None:
        """Emits one structured, pre-sanitized log line per provider attempt.

        Deliberately logs only fields that cannot carry secrets or email
        content: provider/model names (our own config values, not SDK
        output), a category enum value, an integer status code, and a
        request id (an opaque vendor-issued token, not user data). Never
        logs the raw exception message/body -- "SDK exception messages may
        contain sensitive request information" per the brief -- an API key,
        an Authorization header, or anything derived from the email being
        classified (sender/subject/body_text never appear here at all).
        """
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "operation": _OPERATION,
            "primary_provider": self._primary_name,
            "provider_called": provider,
            "model": model,
            "duration_ms": round(duration_s * 1000, 1),
            "fallback_triggered": fallback_triggered,
            "fallback_reason": fallback_reason.value if fallback_reason else None,
            "success": error is None,
            "exception_type": type(error).__name__ if error else None,
            "status_code": error.status_code if error else None,
            "request_id": error.request_id if error else None,
            "error_category": error.category.value if error else None,
        }
        line = json.dumps(entry)

        if error is None:
            logger.info(line)
        elif error.category is FailureCategory.AUTHENTICATION:
            # Authentication failures don't self-resolve like a timeout or a
            # rate limit does -- surfacing them only at the default level
            # risks them scrolling past unnoticed, so they get elevated.
            logger.error(line)
        else:
            logger.warning(line)
