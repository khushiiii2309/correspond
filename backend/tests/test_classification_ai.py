"""Tests for the AI business-logic layer (classification_ai.analyze_email),
using a fake AIOrchestrator — no Anthropic/OpenAI SDK or network involved."""

import uuid
from datetime import datetime, timezone

import pytest

from app.models.email import Email
from app.models.email_analysis import EmailAnalysis
from app.models.enums import EmailCategory, EmailSource, PriorityLevel
from app.services.ai.orchestrator import AIOrchestrator
from app.services.ai.provider import AIProviderError, FailureCategory
from app.services.ai.schemas import AIClassificationResult
from app.services.classification_ai import ANALYSIS_VERSION, analyze_email


class FakeAIProvider:
    def __init__(self, result: AIClassificationResult | None = None, raise_: Exception | None = None):
        self._result = result
        self._raise = raise_
        self.calls = []

    def classify_email(self, *, sender, subject, body_text, received_at=None):
        self.calls.append({"sender": sender, "subject": subject, "body_text": body_text})
        if self._raise is not None:
            raise self._raise
        return self._result


def _orchestrator(provider: FakeAIProvider, *, model_name: str = "claude-haiku-5-5") -> AIOrchestrator:
    """Wraps a single fake provider as the primary with no fallback
    configured — analyze_email only talks to AIOrchestrator now, never to a
    bare AIProvider, so every test needs one of these."""
    return AIOrchestrator(primary=provider, primary_name="anthropic", primary_model=model_name)


RESULT = AIClassificationResult(
    category=EmailCategory.REVIEW_LATER,
    priority=PriorityLevel.LOW,
    category_confidence=0.75,
    priority_confidence=0.6,
    explanation="Marketing language and a discount code suggest a promotional email.",
    summary="Test summary.",
    action_items=[],
    security_risk="none",
    security_reasons=[],
    security_warning="",
)


@pytest.fixture
def email(db_session, demo_user) -> Email:
    email = Email(
        user_id=demo_user.id,
        sender="offers@shop.example",
        recipient=demo_user.email,
        subject="50% off everything",
        body_text="Big sale this weekend only!",
        received_at=datetime.now(timezone.utc),
        is_read=False,
        source=EmailSource.SAMPLE,
    )
    db_session.add(email)
    db_session.commit()
    db_session.refresh(email)
    return email


def test_analyze_email_creates_analysis_with_ai_fields(db_session, email):
    orchestrator = _orchestrator(FakeAIProvider(result=RESULT))

    analysis, outcome = analyze_email(db_session, email, orchestrator)

    assert analysis.ai_category == EmailCategory.REVIEW_LATER
    assert analysis.ai_priority == PriorityLevel.LOW
    assert analysis.ai_category_confidence == 0.75
    assert analysis.ai_priority_confidence == 0.6
    assert analysis.ai_explanation == RESULT.explanation
    assert analysis.model_name == "claude-haiku-5-5"
    assert analysis.analysis_version == ANALYSIS_VERSION
    # No user override exists yet, so the effective values follow the AI.
    assert analysis.category == EmailCategory.REVIEW_LATER
    assert analysis.priority == PriorityLevel.LOW
    # Outcome metadata reflects which provider actually served the request.
    assert outcome.provider_used == "anthropic"
    assert outcome.model_used == "claude-haiku-5-5"
    assert outcome.fallback_used is False


def test_analyze_email_sends_the_actual_email_fields(db_session, email):
    provider = FakeAIProvider(result=RESULT)
    analyze_email(db_session, email, _orchestrator(provider))

    assert provider.calls == [{"sender": email.sender, "subject": email.subject, "body_text": email.body_text}]


def test_analyze_email_never_overwrites_user_override(db_session, email):
    # The user has already made an explicit choice before the AI ever runs.
    existing = EmailAnalysis(
        email_id=email.id,
        user_category=EmailCategory.PRIMARY,
        user_priority=PriorityLevel.HIGH,
        category_overridden=True,
        priority_overridden=True,
    )
    db_session.add(existing)
    db_session.commit()

    orchestrator = _orchestrator(FakeAIProvider(result=RESULT))
    analysis, _ = analyze_email(db_session, email, orchestrator)

    # AI suggestion is recorded...
    assert analysis.ai_category == EmailCategory.REVIEW_LATER
    assert analysis.ai_priority == PriorityLevel.LOW
    # ...but the user's explicit choice is untouched, and still wins.
    assert analysis.user_category == EmailCategory.PRIMARY
    assert analysis.user_priority == PriorityLevel.HIGH
    assert analysis.category_overridden is True
    assert analysis.priority_overridden is True
    assert analysis.category == EmailCategory.PRIMARY
    assert analysis.priority == PriorityLevel.HIGH


def test_analyze_email_reuses_existing_analysis_row(db_session, email):
    existing = EmailAnalysis(email_id=email.id, summary="old summary")
    db_session.add(existing)
    db_session.commit()
    existing_id = existing.id

    orchestrator = _orchestrator(FakeAIProvider(result=RESULT))
    analysis, _ = analyze_email(db_session, email, orchestrator)

    assert analysis.id == existing_id
    # Analysis now owns the summary: a re-run refreshes it.
    assert analysis.summary == "Test summary."


def test_analyze_email_propagates_provider_error_without_partial_write(db_session, email):
    error = AIProviderError("boom", provider="anthropic", category=FailureCategory.SERVER_ERROR)
    orchestrator = _orchestrator(FakeAIProvider(raise_=error))

    with pytest.raises(AIProviderError):
        analyze_email(db_session, email, orchestrator)

    db_session.expire_all()
    refreshed = db_session.query(Email).filter(Email.id == email.id).one()
    assert refreshed.analysis is None


def test_analyze_email_records_whichever_model_actually_served_the_request(db_session, email):
    """model_name must reflect the provider/model that actually produced the
    result, not a value the caller happens to pass in -- relevant once a
    fallback provider (a different model) can be the one that succeeds."""
    fallback_provider = FakeAIProvider(result=RESULT)
    orchestrator = AIOrchestrator(
        primary=FakeAIProvider(raise_=AIProviderError("down", provider="anthropic", category=FailureCategory.TIMEOUT)),
        primary_name="anthropic",
        primary_model="claude-haiku-5-5",
        fallback=fallback_provider,
        fallback_name="openai",
        fallback_model="gpt-4o-mini",
    )

    analysis, outcome = analyze_email(db_session, email, orchestrator)

    assert analysis.model_name == "gpt-4o-mini"
    assert outcome.provider_used == "openai"
    assert outcome.fallback_used is True
    assert outcome.fallback_reason is FailureCategory.TIMEOUT
