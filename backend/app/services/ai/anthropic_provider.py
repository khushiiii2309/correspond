from datetime import datetime

import anthropic
import pydantic

from app.services.ai.prompts import build_email_payload, CLASSIFICATION_MAX_OUTPUT_TOKENS, CLASSIFICATION_SYSTEM_PROMPT
from app.services.ai.provider import AIProviderError, AIProviderNotConfiguredError, FailureCategory
from app.services.ai.schemas import AIClassificationResult

_PROVIDER_NAME = "anthropic"

# Substrings looked for in the vendor's own structured error fields
# (error.type / error.message from the response body — never the raw,
# unstructured exception string) to recognize credit/quota exhaustion when
# the vendor reports it as a plain 400 instead of a dedicated status code.
# Observed in practice: Anthropic currently returns credit exhaustion as a
# 400 invalid_request_error, not the SDK's dedicated 402 PaymentRequiredError.
_QUOTA_EXHAUSTION_MARKERS = ("credit balance", "insufficient credit", "quota")


def _looks_like_quota_exhaustion(exc: anthropic.APIStatusError) -> bool:
    haystack = " ".join(filter(None, [exc.api_message, exc.type])).lower()
    return any(marker in haystack for marker in _QUOTA_EXHAUSTION_MARKERS)


def _classify_status_error(exc: anthropic.APIStatusError) -> FailureCategory:
    if isinstance(exc, anthropic.RateLimitError):
        return FailureCategory.RATE_LIMITED
    if isinstance(exc, anthropic.AuthenticationError):
        return FailureCategory.AUTHENTICATION
    if isinstance(exc, anthropic.PaymentRequiredError):
        return FailureCategory.QUOTA_EXCEEDED
    if exc.status_code == 400 and _looks_like_quota_exhaustion(exc):
        return FailureCategory.QUOTA_EXCEEDED
    if exc.status_code == 400:
        return FailureCategory.INVALID_REQUEST
    if exc.status_code >= 500:
        return FailureCategory.SERVER_ERROR
    return FailureCategory.UNKNOWN


class AnthropicProvider:
    """AIProvider implementation backed by the Anthropic Claude API."""

    def __init__(self, api_key: str | None, model: str, timeout_seconds: float = 30.0) -> None:
        if not api_key:
            raise AIProviderNotConfiguredError(
                "ANTHROPIC_API_KEY is not set. Add it to backend/.env to enable AI analysis.",
                provider=_PROVIDER_NAME,
            )
        self._client = anthropic.Anthropic(api_key=api_key, timeout=timeout_seconds)
        self._model = model

    def classify_email(
        self, *, sender: str, subject: str, body_text: str, received_at: datetime | None = None
    ) -> AIClassificationResult:
        # The email fields go in as a serialized JSON blob, nothing else in
        # this message — no surrounding natural-language sentence for
        # injected text to try to blend into or "complete".
        email_payload = build_email_payload(
            sender=sender, subject=subject, body_text=body_text, received_at=received_at
        )

        try:
            response = self._client.messages.parse(
                model=self._model,
                max_tokens=CLASSIFICATION_MAX_OUTPUT_TOKENS,
                system=CLASSIFICATION_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": email_payload}],
                output_format=AIClassificationResult,
            )
        except anthropic.APITimeoutError as exc:
            raise AIProviderError(
                f"Anthropic request timed out: {exc}", provider=_PROVIDER_NAME, category=FailureCategory.TIMEOUT
            ) from exc
        except anthropic.APIConnectionError as exc:
            raise AIProviderError(
                f"Could not connect to Anthropic: {exc}", provider=_PROVIDER_NAME, category=FailureCategory.CONNECTION
            ) from exc
        except anthropic.APIStatusError as exc:
            category = _classify_status_error(exc)
            raise AIProviderError(
                f"Anthropic API request failed ({exc.status_code}): {exc.api_message or exc}",
                provider=_PROVIDER_NAME,
                category=category,
                status_code=exc.status_code,
                request_id=exc.request_id,
            ) from exc
        except anthropic.AnthropicError as exc:
            raise AIProviderError(
                f"Anthropic API request failed: {exc}", provider=_PROVIDER_NAME, category=FailureCategory.UNKNOWN
            ) from exc

        for block in response.content:
            parsed = getattr(block, "parsed_output", None)
            if parsed is not None:
                try:
                    return AIClassificationResult.model_validate(parsed)
                except pydantic.ValidationError as exc:
                    raise AIProviderError(
                        f"AI provider returned an invalid classification: {exc}",
                        provider=_PROVIDER_NAME,
                        category=FailureCategory.RESPONSE_VALIDATION,
                    ) from exc

        raise AIProviderError(
            "AI provider response did not contain a parseable classification",
            provider=_PROVIDER_NAME,
            category=FailureCategory.RESPONSE_VALIDATION,
        )
