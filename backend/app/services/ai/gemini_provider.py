from datetime import datetime

import httpx
import httpx2
import pydantic
from google import genai
from google.genai import errors, types

from app.services.ai.prompts import build_email_payload, CLASSIFICATION_MAX_OUTPUT_TOKENS, CLASSIFICATION_SYSTEM_PROMPT
from app.services.ai.provider import AIProviderError, AIProviderNotConfiguredError, FailureCategory
from app.services.ai.schemas import AIClassificationResult

_PROVIDER_NAME = "gemini"

# Substrings looked for in the vendor's own structured error message (never
# the raw, unstructured exception string) to recognize credit/quota
# exhaustion and bad-API-key failures that Gemini reports via an ambiguous
# status rather than a dedicated one -- the same approach anthropic_provider.py
# uses for its own 400-that-really-means-something-else case.
_QUOTA_EXHAUSTION_MARKERS = ("quota", "billing")
_AUTH_FAILURE_MARKERS = ("api key not valid", "api_key_invalid", "invalid api key", "api key expired")


def _message_of(exc: errors.APIError) -> str:
    return (exc.message or "").lower()


def _looks_like_quota_exhaustion(exc: errors.APIError) -> bool:
    return any(marker in _message_of(exc) for marker in _QUOTA_EXHAUSTION_MARKERS)


def _looks_like_auth_failure(exc: errors.APIError) -> bool:
    return any(marker in _message_of(exc) for marker in _AUTH_FAILURE_MARKERS)


def _classify_client_error(exc: errors.ClientError) -> FailureCategory:
    status = (exc.status or "").upper()
    if status in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
        return FailureCategory.AUTHENTICATION
    if status == "RESOURCE_EXHAUSTED":
        return FailureCategory.QUOTA_EXCEEDED if _looks_like_quota_exhaustion(exc) else FailureCategory.RATE_LIMITED
    if exc.code == 400 and _looks_like_auth_failure(exc):
        # Gemini reports an invalid/malformed API key as a plain 400
        # INVALID_ARGUMENT, not a 401/403 -- the structured message is the
        # only thing that distinguishes "bad key" from "bad request".
        return FailureCategory.AUTHENTICATION
    if exc.code == 400:
        return FailureCategory.INVALID_REQUEST
    return FailureCategory.UNKNOWN


class GeminiProvider:
    """AIProvider implementation backed by the Gemini API (google-genai SDK).

    Mirrors AnthropicProvider/OpenAIProvider's shape (same prompt, same
    AIClassificationResult contract, same FailureCategory taxonomy) but is
    otherwise fully independent -- it has no reference to either of them or
    to the orchestrator. See app/services/ai/orchestrator.py for how any two
    of the three providers get composed into a primary/fallback pair.
    """

    def __init__(self, api_key: str | None, model: str, timeout_seconds: float = 30.0) -> None:
        if not api_key:
            raise AIProviderNotConfiguredError(
                "GEMINI_API_KEY is not set. Add it to backend/.env to enable AI analysis.",
                provider=_PROVIDER_NAME,
            )
        # HttpOptions.timeout is in milliseconds, unlike the other two SDKs'
        # second-based timeouts.
        self._client = genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=int(timeout_seconds * 1000))
        )
        self._model = model

    def classify_email(
        self, *, sender: str, subject: str, body_text: str, received_at: datetime | None = None
    ) -> AIClassificationResult:
        # Same isolation as the other providers: the email is serialized as
        # a standalone JSON blob passed as the user turn; the system prompt
        # (with its prompt-injection defenses) is passed separately via
        # system_instruction, never concatenated with the email content.
        email_payload = build_email_payload(
            sender=sender, subject=subject, body_text=body_text, received_at=received_at
        )

        config = types.GenerateContentConfig(
            system_instruction=CLASSIFICATION_SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=AIClassificationResult,
            max_output_tokens=CLASSIFICATION_MAX_OUTPUT_TOKENS,
        )

        try:
            response = self._client.models.generate_content(model=self._model, contents=email_payload, config=config)
        except (httpx.TimeoutException, httpx2.TimeoutException) as exc:
            raise AIProviderError(
                f"Gemini request timed out: {exc}", provider=_PROVIDER_NAME, category=FailureCategory.TIMEOUT
            ) from exc
        except (httpx.ConnectError, httpx2.ConnectError) as exc:
            raise AIProviderError(
                f"Could not connect to Gemini: {exc}", provider=_PROVIDER_NAME, category=FailureCategory.CONNECTION
            ) from exc
        except errors.ClientError as exc:
            category = _classify_client_error(exc)
            raise AIProviderError(
                f"Gemini API request failed ({exc.code} {exc.status}): {exc.message or exc}",
                provider=_PROVIDER_NAME,
                category=category,
                status_code=exc.code,
            ) from exc
        except errors.ServerError as exc:
            raise AIProviderError(
                f"Gemini API request failed ({exc.code} {exc.status}): {exc.message or exc}",
                provider=_PROVIDER_NAME,
                category=FailureCategory.SERVER_ERROR,
                status_code=exc.code,
            ) from exc
        except errors.APIError as exc:
            raise AIProviderError(
                f"Gemini API request failed: {exc.message or exc}",
                provider=_PROVIDER_NAME,
                category=FailureCategory.UNKNOWN,
                status_code=getattr(exc, "code", None),
            ) from exc

        if response.parsed is not None:
            try:
                return AIClassificationResult.model_validate(response.parsed)
            except pydantic.ValidationError as exc:
                raise AIProviderError(
                    f"AI provider returned an invalid classification: {exc}",
                    provider=_PROVIDER_NAME,
                    category=FailureCategory.RESPONSE_VALIDATION,
                ) from exc

        finish_reason = None
        if response.candidates:
            finish_reason = response.candidates[0].finish_reason
        raise AIProviderError(
            f"Gemini response did not contain a parseable classification (finish_reason={finish_reason})",
            provider=_PROVIDER_NAME,
            category=FailureCategory.RESPONSE_VALIDATION,
        )
