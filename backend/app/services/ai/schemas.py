from datetime import date

from pydantic import BaseModel, Field

from app.models.enums import EmailCategory, PriorityLevel

MAX_ACTION_ITEMS = 5


class AIActionItem(BaseModel):
    """One concrete thing the email asks the recipient to do.

    AI output only -- a suggestion, never a commitment. It is stored as a
    SUGGESTED task that the user must confirm (see classification_ai.py).
    """

    title: str = Field(min_length=1, max_length=200)
    # Only a date stated in (or directly resolvable from) the email itself.
    # Null when the email names no deadline -- the model must not guess one.
    due_date: date | None
    priority: PriorityLevel
    # Short pointer to the part of the email that justifies this item, so the
    # user can check the AI's reading rather than trust it blindly.
    evidence: str = Field(min_length=1, max_length=300)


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

    category: EmailCategory
    priority: PriorityLevel
    category_confidence: float = Field(ge=0.0, le=1.0)
    priority_confidence: float = Field(ge=0.0, le=1.0)
    explanation: str = Field(min_length=1, max_length=500)
    summary: str = Field(min_length=1, max_length=600)
    action_items: list[AIActionItem] = Field(max_length=MAX_ACTION_ITEMS)
