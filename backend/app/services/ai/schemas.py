import enum
from datetime import date
from typing import Annotated

from pydantic import BaseModel, Field

from app.models.enums import PriorityLevel, SecurityRisk

MAX_ACTION_ITEMS = 5


class WorkflowCategory(str, enum.Enum):
    """The categories the model may choose. SECURITY_QUARANTINE is absent on
    purpose: the model reports a threat through security_risk, and code
    derives the quarantine (see EmailAnalysis.effective_category)."""

    PRIMARY = "primary"
    REQUIRES_ACTION = "requires_action"
    UPDATES = "updates"
    REVIEW_LATER = "review_later"


class TaskKind(str, enum.Enum):
    """The only kinds of obligation that may become a task. Anything else
    (promotions, carts, newsletters, profile nudges) has no kind, so it
    cannot be expressed as an action item at all."""

    APPLICATION = "application"  # incomplete job / portal application
    REQUEST = "request"  # a person asks for a deliverable, answer or deadline
    INVOICE = "invoice"  # bill or invoice due
    SIGNATURE = "signature"  # contract or document to sign
    SCHEDULING = "scheduling"  # meeting or calendar confirmation


class AIActionItem(BaseModel):
    """One concrete thing the email asks the recipient to do.

    AI output only -- a suggestion, never a commitment. It is stored as a
    SUGGESTED task that the user must confirm (see classification_ai.py).
    """

    title: str = Field(min_length=1, max_length=200)
    kind: TaskKind
    # Who the reminder comes from or is for, e.g. "Greenhouse / Acme Corp".
    source_entity: str = Field(min_length=1, max_length=120)
    # Only a date stated in (or directly resolvable from) the email itself.
    # Null when the email names no deadline -- the model must not guess one.
    due_date: date | None
    priority: PriorityLevel
    # Short pointer to the part of the email that justifies this item, so the
    # user can check the AI's reading rather than trust it blindly.
    evidence: str = Field(min_length=1, max_length=300)
    # A short button label ("Resume Application") and the link behind it,
    # copied exactly from the email body. Both null when there is no link.
    # Code re-validates the URL (task_filter.safe_cta_url); the model is not trusted.
    cta_label: str | None = Field(max_length=40)
    cta_url: str | None = Field(max_length=2000)


class AIClassificationResult(BaseModel):
    """The exact shape an analysis call must return.

    This is passed to the provider as the structured-output contract: the
    model's response is validated against this schema before any of it is
    trusted, so a malformed or out-of-range response never reaches the
    business logic or the database as if it were valid.

    (The class keeps its original name; it now covers classification,
    summary and action-item extraction in one call, so one email costs one
    provider request.)
    """

    category: WorkflowCategory
    priority: PriorityLevel
    category_confidence: float = Field(ge=0.0, le=1.0)
    priority_confidence: float = Field(ge=0.0, le=1.0)
    explanation: str = Field(min_length=1, max_length=500)
    # The model's own threat judgement. Never trusted alone: analyze_email
    # takes the higher of this and the deterministic checks in security.py.
    security_risk: SecurityRisk
    security_reasons: list[Annotated[str, Field(max_length=160)]] = Field(max_length=4)
    # One or two plain sentences for the person reading the email; empty when
    # security_risk is none. Must not mention AI (code re-checks this).
    security_warning: str = Field(max_length=300)
    # Empty when the email is short enough to read faster than a summary.
    summary: str = Field(max_length=600)
    action_items: list[AIActionItem] = Field(max_length=MAX_ACTION_ITEMS)
