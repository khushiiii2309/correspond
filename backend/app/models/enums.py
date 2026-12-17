import enum

from sqlalchemy import Enum as SAEnum


class EmailSource(str, enum.Enum):
    SAMPLE = "sample"
    GMAIL = "gmail"


class EmailCategory(str, enum.Enum):
    """Where an email belongs in the inbox.

    PRIMARY, REQUIRES_ACTION, UPDATES and REVIEW_LATER are workflow buckets
    that analysis (or the user) can store. SECURITY_QUARANTINE is never
    stored: it is derived whenever SecurityRisk is above NONE, so a threat
    can't be outvoted by a workflow label and "Looks safe" simply restores
    the underlying category. Urgency lives in PriorityLevel, threat level in
    SecurityRisk; see the security_risk migration for how old rows were remapped.
    """

    PRIMARY = "primary"
    REQUIRES_ACTION = "requires_action"
    UPDATES = "updates"
    REVIEW_LATER = "review_later"
    SECURITY_QUARANTINE = "security_quarantine"


class PriorityLevel(str, enum.Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class SecurityRisk(str, enum.Enum):
    """Threat level, independent of category and priority.

    LOW means suspicious, HIGH means likely phishing. Anything above NONE
    quarantines the email: no tasks, no live links.
    """

    NONE = "none"
    LOW = "low"
    HIGH = "high"


class TaskStatus(str, enum.Enum):
    SUGGESTED = "suggested"
    APPROVED = "approved"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    DISMISSED = "dismissed"


class ReplyStatus(str, enum.Enum):
    DRAFT = "draft"
    EDITED = "edited"
    APPROVED = "approved"


class ConnectionStatus(str, enum.Enum):
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    ERROR = "error"


class ActorType(str, enum.Enum):
    AI = "ai"
    USER = "user"
    SYSTEM = "system"


# Shared SQLAlchemy Enum instances for types referenced by more than one table,
# so Alembic/metadata only ever see a single "CREATE TYPE" for each Postgres enum.
priority_level_enum = SAEnum(PriorityLevel, name="priority_level")
email_category_enum = SAEnum(EmailCategory, name="email_category")
security_risk_enum = SAEnum(SecurityRisk, name="security_risk")
