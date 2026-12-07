from pydantic import BaseModel, Field

from app.models.enums import EmailCategory, PriorityLevel


class AIClassificationResult(BaseModel):
    """The exact shape a classification call must return.

    This is passed to the provider as the structured-output contract: the
    model's response is validated against this schema before any of it is
    trusted, so a malformed or out-of-range response never reaches the
    business logic or the database as if it were valid.
    """

    category: EmailCategory
    priority: PriorityLevel
    category_confidence: float = Field(ge=0.0, le=1.0)
    priority_confidence: float = Field(ge=0.0, le=1.0)
    explanation: str = Field(min_length=1, max_length=500)
