from datetime import datetime

import openai
import pydantic

from app.services.ai.prompts import build_email_payload, CLASSIFICATION_MAX_OUTPUT_TOKENS, CLASSIFICATION_SYSTEM_PROMPT
from app.services.ai.provider import AIProviderError, AIProviderNotConfiguredError, FailureCategory
from app.services.ai.schemas import AIClassificationResult

_PROVIDER_NAME = "openai"


def _error_code(exc: openai.APIStatusError) -> str | None:
    # exc.code/.type stay None for OpenAI's real, nested error body shape
    # ({"error": {"code": ..., ...}}) -- openai.APIError only populates them
    # from a top-level "code" key, which the live API doesn't send. Verified
    # directly against the installed SDK (openai 3.59.0): constructing the
    # exception with a realistic nested body leaves .code as None. Read the
    # nested value from .body instead.
    body = exc.body
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            return str(code) if code is not None else None
    return exc.code


def _classify_status_error(exc: openai.APIStatusError) -> FailureCategory:
    if isinstance(exc, openai.RateLimitError):
        # OpenAI reports both "too many requests" and "out of quota/credits"
        # as the same 429 status; the structured error.code field is what
        # actually distinguishes a transient rate limit from a billing
        # problem, so branch on that rather than the status code alone.
        if _error_code(exc) == "insufficient_quota":
            return FailureCategory.QUOTA_EXCEEDED
        return FailureCategory.RATE_LIMITED
    if isinstance(exc, openai.AuthenticationError):
        return FailureCategory.AUTHENTICATION
    if exc.status_code == 400:
        return FailureCategory.INVALID_REQUEST
    if exc.status_code >= 500:
        return FailureCategory.SERVER_ERROR
    return FailureCategory.UNKNOWN


class OpenAIProvider:
    """AIProvider implementation backed by the OpenAI API.

    Mirrors AnthropicProvider's shape (same prompt, same AIClassificationResult
    contract, same FailureCategory taxonomy) but is otherwise fully
    independent — it has no reference to AnthropicProvider or to the
    orchestrator, and knows nothing about which provider (if any) is primary
    or secondary. See app/services/ai/orchestrator.py for how the two are
    composed.
    """

    def __init__(self, api_key: str | None, model: str, timeout_seconds: float = 30.0) -> None:
        if not api_key:
            raise AIProviderNotConfiguredError(
                "OPENAI_API_KEY is not set. Add it to backend/.env to enable AI analysis.",
                provider=_PROVIDER_NAME,
            )
        self._client = openai.OpenAI(api_key=api_key, timeout=timeout_seconds)
        self._model = model

    def classify_email(
        self, *, sender: str, subject: str, body_text: str, received_at: datetime | None = None
    ) -> AIClassificationResult:
        # Same isolation as AnthropicProvider: the email is serialized as a
        # standalone JSON user message, never blended into the system prompt.
        email_payload = build_email_payload(
            sender=sender, subject=subject, body_text=body_text, received_at=received_at
        )

        try:
            completion = self._client.chat.completions.parse(
                model=self._model,
                max_completion_tokens=CLASSIFICATION_MAX_OUTPUT_TOKENS,
                messages=[
                    {"role": "system", "content": CLASSIFICATION_SYSTEM_PROMPT},
                    {"role": "user", "content": email_payload},
                ],
                response_format=AIClassificationResult,
            )
        except openai.LengthFinishReasonError as exc:
            # The model's output was cut off before it finished the schema —
            # a shape/budget problem, not a transient one, so no fallback.
            raise AIProviderError(
                "OpenAI response was truncated before completing the classification",
                provider=_PROVIDER_NAME,
                category=FailureCategory.RESPONSE_VALIDATION,
            ) from exc
        except openai.ContentFilterFinishReasonError as exc:
            raise AIProviderError(
                "OpenAI's content filter blocked the response",
                provider=_PROVIDER_NAME,
                category=FailureCategory.RESPONSE_VALIDATION,
            ) from exc
        except openai.APITimeoutError as exc:
            raise AIProviderError(
                f"OpenAI request timed out: {exc}", provider=_PROVIDER_NAME, category=FailureCategory.TIMEOUT
            ) from exc
        except openai.APIConnectionError as exc:
            raise AIProviderError(
                f"Could not connect to OpenAI: {exc}", provider=_PROVIDER_NAME, category=FailureCategory.CONNECTION
            ) from exc
        except openai.APIStatusError as exc:
            category = _classify_status_error(exc)
            raise AIProviderError(
                f"OpenAI API request failed ({exc.status_code}): {_error_code(exc) or exc}",
                provider=_PROVIDER_NAME,
                category=category,
                status_code=exc.status_code,
                request_id=exc.request_id,
            ) from exc
        except openai.OpenAIError as exc:
            raise AIProviderError(
                f"OpenAI API request failed: {exc}", provider=_PROVIDER_NAME, category=FailureCategory.UNKNOWN
            ) from exc

        message = completion.choices[0].message
        if message.refusal:
            raise AIProviderError(
                f"OpenAI declined to classify this email: {message.refusal}",
                provider=_PROVIDER_NAME,
                category=FailureCategory.RESPONSE_VALIDATION,
            )
        if message.parsed is None:
            raise AIProviderError(
                "OpenAI response did not contain a parseable classification",
                provider=_PROVIDER_NAME,
                category=FailureCategory.RESPONSE_VALIDATION,
            )

        try:
            return AIClassificationResult.model_validate(message.parsed)
        except pydantic.ValidationError as exc:
            raise AIProviderError(
                f"AI provider returned an invalid classification: {exc}",
                provider=_PROVIDER_NAME,
                category=FailureCategory.RESPONSE_VALIDATION,
            ) from exc
