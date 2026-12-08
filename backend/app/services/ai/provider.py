from datetime import datetime
from enum import Enum
from typing import Protocol

from app.services.ai.schemas import AIClassificationResult


class FailureCategory(str, Enum):
    """Vendor-neutral classification of why a provider call failed.

    Each AIProvider implementation maps its own SDK's exceptions onto this
    enum (see anthropic_provider.py / openai_provider.py); the orchestrator
    (app/services/ai/orchestrator.py) only ever reasons about this shared
    vocabulary, never about a specific vendor's exception types. That's what
    keeps the two providers mutually unaware of each other.
    """

    TIMEOUT = "timeout"
    CONNECTION = "connection"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"
    QUOTA_EXCEEDED = "quota_exceeded"
    AUTHENTICATION = "authentication"
    INVALID_REQUEST = "invalid_request"
    RESPONSE_VALIDATION = "response_validation"
    NOT_CONFIGURED = "not_configured"
    UNKNOWN = "unknown"


# Fallback policy: transient/capacity failures and "this provider can't even
# be used right now" conditions are worth retrying on the other provider.
# AUTHENTICATION is included deliberately -- a broken key on the primary
# shouldn't take down classification entirely -- but callers are expected to
# log it at a higher severity (see orchestrator._log_attempt) since, unlike
# a timeout, it won't self-resolve and needs a human to fix the key.
#
# Deliberately NOT eligible: INVALID_REQUEST (a malformed request is a bug
# in our code/prompt, not a transient provider issue -- retrying against a
# second vendor would just reproduce the same bug against different billing)
# and RESPONSE_VALIDATION (the provider answered, but not in the shape we
# asked for -- a schema/prompt problem, not something a different vendor is
# more likely to get right, and retrying it doubles cost for no expected
# gain). UNKNOWN also stays out: an uncategorized exception might be a
# programming error, so the safe default is to surface it rather than mask
# it behind a second, equally blind attempt.
FALLBACK_ELIGIBLE_CATEGORIES = frozenset(
    {
        FailureCategory.TIMEOUT,
        FailureCategory.CONNECTION,
        FailureCategory.RATE_LIMITED,
        FailureCategory.SERVER_ERROR,
        FailureCategory.QUOTA_EXCEEDED,
        FailureCategory.AUTHENTICATION,
        FailureCategory.NOT_CONFIGURED,
    }
)


def is_fallback_eligible(category: FailureCategory) -> bool:
    return category in FALLBACK_ELIGIBLE_CATEGORIES


# Generic, vendor-agnostic messages safe to return to the frontend. Never the
# raw SDK exception text -- that can echo back request/response details that
# aren't ours to expose (see AIProviderError.user_message below).
_SAFE_MESSAGES: dict[FailureCategory, str] = {
    FailureCategory.TIMEOUT: "The AI provider did not respond in time. Please try again.",
    FailureCategory.CONNECTION: "Could not reach the AI provider. Please try again.",
    FailureCategory.RATE_LIMITED: "The AI provider is rate-limiting requests right now. Please try again shortly.",
    FailureCategory.SERVER_ERROR: "The AI provider is experiencing problems. Please try again later.",
    FailureCategory.QUOTA_EXCEEDED: "The AI provider account has run out of quota/credits.",
    FailureCategory.AUTHENTICATION: "The AI provider rejected the request due to a server-side configuration problem.",
    FailureCategory.INVALID_REQUEST: "The AI provider could not process this request.",
    FailureCategory.RESPONSE_VALIDATION: "The AI provider's response could not be understood.",
    FailureCategory.NOT_CONFIGURED: "AI analysis is not configured on the server.",
    FailureCategory.UNKNOWN: "The AI provider was unable to complete the request.",
}


class AIProviderError(Exception):
    """Base class for any failure to get a classification back from an AI provider.

    Covers network/timeout failures, non-2xx API responses, and responses
    that don't validate against AIClassificationResult. Carries enough
    structured, pre-sanitized metadata (category/status_code/request_id) for
    the orchestrator to decide on fallback and for logging, without either
    of those call sites needing to inspect a raw SDK exception or its
    message text (which can contain echoed request details).

    `str(error)` stays as the detailed, technical message -- useful in
    server logs and tests -- while `.user_message` is the safe, generic
    string the route layer / frontend may show. The route layer maps this
    to a 502 ("the AI backend had a problem").
    """

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        category: FailureCategory = FailureCategory.UNKNOWN,
        status_code: int | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.category = category
        self.status_code = status_code
        self.request_id = request_id

    @property
    def user_message(self) -> str:
        return _SAFE_MESSAGES[self.category]


class AIProviderNotConfiguredError(AIProviderError):
    """Raised when a provider can't even be constructed (e.g. no API key).

    Kept distinct from a generic AIProviderError because this is a
    deployment/config problem, not a transient failure -- when it's the last
    error standing (no fallback available or fallback also unconfigured) the
    route maps it to 503 instead of 502. category is always NOT_CONFIGURED.
    """

    def __init__(self, message: str, *, provider: str) -> None:
        super().__init__(message, provider=provider, category=FailureCategory.NOT_CONFIGURED)


class AIProvider(Protocol):
    """What any AI classification backend must implement.

    Business logic (app/services/classification_ai.py) and the orchestrator
    (app/services/ai/orchestrator.py) only ever talk to this interface, never
    to a specific vendor's SDK. That keeps "how do we call the AI" fully
    separate from "what do we do with the result" and "which provider do we
    use, with what fallback", and means swapping/adding providers -- or using
    a fake one in tests -- never touches business logic or orchestration.
    """

    def classify_email(
        self, *, sender: str, subject: str, body_text: str, received_at: datetime | None = None
    ) -> AIClassificationResult:
        """Classify one email. Raises AIProviderError on any failure."""
        ...
