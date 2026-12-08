import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, field_validator

from app.models.enums import EmailCategory, EmailSource, PriorityLevel, TaskStatus


class AnalysisSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # Effective values: the user's choice if they've made one, else the AI's suggestion.
    category: EmailCategory | None
    priority: PriorityLevel | None
    ai_category: EmailCategory | None = None
    ai_priority: PriorityLevel | None = None
    ai_category_confidence: float | None = None
    ai_priority_confidence: float | None = None
    ai_explanation: str | None = None
    category_overridden: bool
    priority_overridden: bool
    summary: str


class TaskItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    description: str | None = None
    due_date: date | None = None
    priority: PriorityLevel
    status: TaskStatus
    is_user_confirmed: bool


class TaskUpdate(BaseModel):
    status: TaskStatus


class ClassificationUpdate(BaseModel):
    category: EmailCategory | None = None
    priority: PriorityLevel | None = None


class EmailListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sender: str
    subject: str
    preview: str
    received_at: datetime
    is_read: bool
    source: EmailSource
    category: EmailCategory | None = None
    priority: PriorityLevel | None = None
    has_analysis: bool


class EmailDetail(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sender: str
    recipient: str
    subject: str
    body_text: str
    received_at: datetime
    is_read: bool
    source: EmailSource
    analysis: AnalysisSummary | None = None
    tasks: list[TaskItem] = []

    @field_validator("tasks", mode="before")
    @classmethod
    def _hide_dismissed(cls, value):
        return [t for t in value if getattr(t, "status", None) is not TaskStatus.DISMISSED]


class EmailAnalyzeResult(EmailDetail):
    """Response for POST /emails/{id}/analyze only.

    Adds the provider-fallback metadata from this one call's
    ClassificationOutcome (app/services/ai/orchestrator.py). These three
    fields are not persisted/database-backed -- they describe only this
    request's outcome -- so a later GET of the same email (EmailDetail) will
    not have them. See classification_ai.analyze_email for why.
    """

    ai_provider_used: str | None = None
    ai_fallback_used: bool = False
    ai_fallback_reason: str | None = None


class ReadStatusUpdate(BaseModel):
    is_read: bool


class DemoSeedResult(BaseModel):
    created: int
    skipped: int
