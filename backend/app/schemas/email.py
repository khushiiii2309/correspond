import uuid
from datetime import date, datetime

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import EmailCategory, EmailSource, PriorityLevel, SecurityRisk, TaskStatus


class AnalysisSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # Effective values: the user's choice if they've made one, else the AI's
    # suggestion -- except that a flagged email always reports
    # SECURITY_QUARANTINE, whatever its workflow category.
    category: EmailCategory | None = Field(validation_alias=AliasChoices("effective_category", "category"))
    priority: PriorityLevel | None
    ai_category: EmailCategory | None = None
    ai_priority: PriorityLevel | None = None
    ai_category_confidence: float | None = None
    ai_priority_confidence: float | None = None
    ai_explanation: str | None = None
    category_overridden: bool
    priority_overridden: bool
    summary: str
    # Effective threat level (NONE once the user clears it) and the reasons.
    security_risk: SecurityRisk = SecurityRisk.NONE
    security_reasons: list[str] = []
    security_cleared: bool = False
    is_suspicious: bool = False
    block_links: bool = False
    # Plain-language banner text; null unless the email is flagged.
    security_warning: str | None = None


class SecurityInfo(BaseModel):
    is_suspicious: bool = False
    risk_level: SecurityRisk = SecurityRisk.NONE
    warning_message: str | None = None
    block_links: bool = False


class TaskItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    description: str | None = None
    due_date: date | None = None
    priority: PriorityLevel
    status: TaskStatus
    state: str  # pending | completed | dismissed
    is_user_confirmed: bool
    is_unread: bool = False
    source_entity: str | None = None
    cta_label: str | None = None
    cta_url: str | None = None


class TaskUpdate(BaseModel):
    status: TaskStatus | None = None
    is_unread: bool | None = None

    @model_validator(mode="after")
    def _needs_something(self):
        if self.status is None and self.is_unread is None:
            raise ValueError("Provide a status and/or is_unread")
        return self


class TaskSummary(BaseModel):
    unread: int
    pending: int


class EmailCounts(BaseModel):
    unread: int
    quarantined: int


class TaskListItem(TaskItem):
    source_email_id: uuid.UUID
    email_subject: str
    email_sender: str
    email_received_at: datetime
    created_at: datetime


class SecurityUpdate(BaseModel):
    cleared: bool


class SpamUpdate(BaseModel):
    spam: bool


class AnalyzePendingResult(BaseModel):
    analyzed: int
    remaining: int
    stopped_early: bool = False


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
    security_risk: SecurityRisk = SecurityRisk.NONE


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
    analysis: AnalysisSummary | None = Field(
        default=None, validation_alias=AliasChoices("visible_analysis", "analysis")
    )
    security: SecurityInfo = Field(default_factory=SecurityInfo, validation_alias=AliasChoices("security_info", "security"))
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
