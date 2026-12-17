"""Tests for AIOrchestrator's fallback policy and diagnostic logging, using
fake AIProvider implementations — no real SDK or network involved."""

import json
import logging

import pytest

from app.models.enums import EmailCategory, PriorityLevel
from app.services.ai.orchestrator import AIOrchestrator
from app.services.ai.provider import AIProviderError, AIProviderNotConfiguredError, FailureCategory
from app.services.ai.schemas import AIClassificationResult

PRIMARY_RESULT = AIClassificationResult(
    category=EmailCategory.PRIMARY,
    priority=PriorityLevel.HIGH,
    category_confidence=0.9,
    priority_confidence=0.8,
    explanation="Primary provider's classification.",
    summary="Test summary.",
    action_items=[],
    security_risk="none",
    security_reasons=[],
    security_warning="",
)

FALLBACK_RESULT = AIClassificationResult(
    category=EmailCategory.UPDATES,
    priority=PriorityLevel.LOW,
    category_confidence=0.6,
    priority_confidence=0.5,
    explanation="Fallback provider's classification.",
    summary="Test summary.",
    action_items=[],
    security_risk="none",
    security_reasons=[],
    security_warning="",
)

EMAIL_KWARGS = {"sender": "a@b.com", "subject": "x", "body_text": "body text that must never be logged"}


class FakeProvider:
    def __init__(self, result: AIClassificationResult | None = None, raise_: AIProviderError | None = None):
        self._result = result
        self._raise = raise_
        self.calls = 0

    def classify_email(self, *, sender, subject, body_text, received_at=None):
        self.calls += 1
        if self._raise is not None:
            raise self._raise
        return self._result


def _error(category: FailureCategory, provider: str = "primary", status_code=None, request_id=None) -> AIProviderError:
    return AIProviderError(
        f"{provider} failed with {category.value}",
        provider=provider,
        category=category,
        status_code=status_code,
        request_id=request_id,
    )


def _orchestrator(primary, fallback=None, *, primary_unavailable=None, fallback_unavailable=None) -> AIOrchestrator:
    return AIOrchestrator(
        primary=primary,
        primary_name="anthropic",
        primary_model="claude-haiku-5-5",
        primary_unavailable=primary_unavailable,
        fallback=fallback,
        fallback_name="openai" if (fallback is not None or fallback_unavailable is not None) else None,
        fallback_model="gpt-4o-mini" if (fallback is not None or fallback_unavailable is not None) else None,
        fallback_unavailable=fallback_unavailable,
    )


def test_primary_succeeds_fallback_never_called():
    primary = FakeProvider(result=PRIMARY_RESULT)
    fallback = FakeProvider(result=FALLBACK_RESULT)
    orchestrator = _orchestrator(primary, fallback)

    outcome = orchestrator.classify_email(**EMAIL_KWARGS)

    assert outcome.result == PRIMARY_RESULT
    assert outcome.provider_used == "anthropic"
    assert outcome.model_used == "claude-haiku-5-5"
    assert outcome.fallback_used is False
    assert fallback.calls == 0


def test_openai_as_primary_succeeds_anthropic_fallback_never_called():
    """Either provider can be primary -- the orchestrator doesn't hardcode
    which vendor goes first."""
    primary = FakeProvider(result=PRIMARY_RESULT)
    fallback = FakeProvider(result=FALLBACK_RESULT)
    orchestrator = AIOrchestrator(
        primary=primary,
        primary_name="openai",
        primary_model="gpt-4o-mini",
        fallback=fallback,
        fallback_name="anthropic",
        fallback_model="claude-haiku-5-5",
    )

    outcome = orchestrator.classify_email(**EMAIL_KWARGS)

    assert outcome.provider_used == "openai"
    assert outcome.fallback_used is False
    assert fallback.calls == 0


@pytest.mark.parametrize(
    "category",
    [
        FailureCategory.TIMEOUT,
        FailureCategory.CONNECTION,
        FailureCategory.RATE_LIMITED,
        FailureCategory.SERVER_ERROR,
        FailureCategory.QUOTA_EXCEEDED,
        FailureCategory.AUTHENTICATION,
    ],
)
def test_eligible_primary_failure_falls_back_successfully(category):
    primary = FakeProvider(raise_=_error(category))
    fallback = FakeProvider(result=FALLBACK_RESULT)
    orchestrator = _orchestrator(primary, fallback)

    outcome = orchestrator.classify_email(**EMAIL_KWARGS)

    assert outcome.result == FALLBACK_RESULT
    assert outcome.provider_used == "openai"
    assert outcome.fallback_used is True
    assert outcome.fallback_reason is category
    assert fallback.calls == 1


@pytest.mark.parametrize("category", [FailureCategory.INVALID_REQUEST, FailureCategory.RESPONSE_VALIDATION])
def test_ineligible_primary_failure_does_not_fall_back(category):
    """Malformed requests and schema-invalid responses are treated as bugs,
    not transient provider trouble -- retrying a second vendor would just
    reproduce the same failure against different billing."""
    primary = FakeProvider(raise_=_error(category))
    fallback = FakeProvider(result=FALLBACK_RESULT)
    orchestrator = _orchestrator(primary, fallback)

    with pytest.raises(AIProviderError) as exc_info:
        orchestrator.classify_email(**EMAIL_KWARGS)

    assert exc_info.value.category is category
    assert fallback.calls == 0


def test_primary_fails_and_fallback_also_fails_raises_combined_error():
    primary = FakeProvider(raise_=_error(FailureCategory.TIMEOUT, provider="anthropic"))
    fallback = FakeProvider(raise_=_error(FailureCategory.SERVER_ERROR, provider="openai"))
    orchestrator = _orchestrator(primary, fallback)

    with pytest.raises(AIProviderError) as exc_info:
        orchestrator.classify_email(**EMAIL_KWARGS)

    message = str(exc_info.value)
    assert "anthropic" in message and "timeout" in message
    assert "openai" in message and "server_error" in message
    assert fallback.calls == 1


def test_fallback_disabled_raises_primary_error_without_calling_anyone_else():
    primary = FakeProvider(raise_=_error(FailureCategory.SERVER_ERROR))
    orchestrator = _orchestrator(primary, fallback=None)  # AI_FALLBACK_PROVIDER=none

    with pytest.raises(AIProviderError) as exc_info:
        orchestrator.classify_email(**EMAIL_KWARGS)

    assert exc_info.value.category is FailureCategory.SERVER_ERROR


def test_both_providers_not_configured_raises_not_configured():
    primary_unavailable = AIProviderNotConfiguredError("ANTHROPIC_API_KEY is not set.", provider="anthropic")
    fallback_unavailable = AIProviderNotConfiguredError("OPENAI_API_KEY is not set.", provider="openai")
    orchestrator = _orchestrator(
        primary=None, fallback=None, primary_unavailable=primary_unavailable, fallback_unavailable=fallback_unavailable
    )

    with pytest.raises(AIProviderNotConfiguredError) as exc_info:
        orchestrator.classify_email(**EMAIL_KWARGS)

    assert exc_info.value.category is FailureCategory.NOT_CONFIGURED


def test_primary_not_configured_falls_back_to_configured_fallback():
    """A missing primary key is treated as just another fallback-eligible
    condition -- the orchestrator doesn't special-case construction-time
    failures differently from a runtime failure."""
    primary_unavailable = AIProviderNotConfiguredError("ANTHROPIC_API_KEY is not set.", provider="anthropic")
    fallback = FakeProvider(result=FALLBACK_RESULT)
    orchestrator = _orchestrator(primary=None, fallback=fallback, primary_unavailable=primary_unavailable)

    outcome = orchestrator.classify_email(**EMAIL_KWARGS)

    assert outcome.result == FALLBACK_RESULT
    assert outcome.fallback_used is True
    assert outcome.fallback_reason is FailureCategory.NOT_CONFIGURED


def test_fallback_configured_but_also_unavailable_raises_primary_error():
    primary = FakeProvider(raise_=_error(FailureCategory.TIMEOUT))
    fallback_unavailable = AIProviderNotConfiguredError("OPENAI_API_KEY is not set.", provider="openai")
    orchestrator = _orchestrator(primary, fallback=None, fallback_unavailable=fallback_unavailable)

    with pytest.raises(AIProviderError) as exc_info:
        orchestrator.classify_email(**EMAIL_KWARGS)

    assert exc_info.value.category is FailureCategory.TIMEOUT


def test_fallback_only_attempted_once_even_if_it_would_also_be_eligible():
    """At most one fallback hop per operation -- if the fallback provider
    itself fails with an eligible category, there's no third attempt."""
    primary = FakeProvider(raise_=_error(FailureCategory.TIMEOUT, provider="anthropic"))
    fallback = FakeProvider(raise_=_error(FailureCategory.TIMEOUT, provider="openai"))
    orchestrator = _orchestrator(primary, fallback)

    with pytest.raises(AIProviderError):
        orchestrator.classify_email(**EMAIL_KWARGS)

    assert fallback.calls == 1  # never retried


def test_correct_provider_and_model_metadata_on_success():
    primary = FakeProvider(result=PRIMARY_RESULT)
    orchestrator = _orchestrator(primary, fallback=None)

    outcome = orchestrator.classify_email(**EMAIL_KWARGS)

    assert outcome.provider_used == "anthropic"
    assert outcome.model_used == "claude-haiku-5-5"
    assert outcome.fallback_used is False
    assert outcome.fallback_reason is None


def test_correct_provider_and_model_metadata_on_fallback():
    primary = FakeProvider(raise_=_error(FailureCategory.RATE_LIMITED))
    fallback = FakeProvider(result=FALLBACK_RESULT)
    orchestrator = _orchestrator(primary, fallback)

    outcome = orchestrator.classify_email(**EMAIL_KWARGS)

    assert outcome.provider_used == "openai"
    assert outcome.model_used == "gpt-4o-mini"
    assert outcome.fallback_used is True
    assert outcome.fallback_reason is FailureCategory.RATE_LIMITED


def test_logs_never_contain_email_content_or_secrets(caplog):
    primary = FakeProvider(raise_=_error(FailureCategory.SERVER_ERROR, status_code=500, request_id="req_abc123"))
    fallback = FakeProvider(result=FALLBACK_RESULT)
    orchestrator = _orchestrator(primary, fallback)

    secret_body = "the quarterly earnings are SECRET-API-KEY-sk-ant-do-not-log-this"
    with caplog.at_level(logging.INFO, logger="app.ai.orchestrator"):
        orchestrator.classify_email(sender="ceo@corp.com", subject="Q3 numbers", body_text=secret_body)

    full_log_text = "\n".join(record.message for record in caplog.records)
    assert "SECRET-API-KEY" not in full_log_text
    assert "ceo@corp.com" not in full_log_text
    assert "Q3 numbers" not in full_log_text
    assert "do-not-log-this" not in full_log_text

    # but the structured diagnostic fields the brief asked for ARE present
    entries = [json.loads(record.message) for record in caplog.records]
    assert any(e["provider_called"] == "anthropic" and e["success"] is False for e in entries)
    assert any(e["provider_called"] == "openai" and e["success"] is True and e["fallback_triggered"] for e in entries)
    failed_entry = next(e for e in entries if e["provider_called"] == "anthropic")
    assert failed_entry["status_code"] == 500
    assert failed_entry["request_id"] == "req_abc123"
    assert failed_entry["error_category"] == "server_error"


def test_authentication_failure_logged_at_error_level(caplog):
    primary = FakeProvider(raise_=_error(FailureCategory.AUTHENTICATION))
    fallback = FakeProvider(result=FALLBACK_RESULT)
    orchestrator = _orchestrator(primary, fallback)

    with caplog.at_level(logging.INFO, logger="app.ai.orchestrator"):
        orchestrator.classify_email(**EMAIL_KWARGS)

    auth_records = [r for r in caplog.records if '"error_category": "authentication"' in r.message]
    assert len(auth_records) == 1
    assert auth_records[0].levelno == logging.ERROR
