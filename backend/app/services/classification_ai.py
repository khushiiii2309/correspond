from sqlalchemy.orm import Session

from app.models.email import Email
from app.models.email_analysis import EmailAnalysis
from app.services.ai.orchestrator import AIOrchestrator, ClassificationOutcome

ANALYSIS_VERSION = "2a"


def analyze_email(db: Session, email: Email, orchestrator: AIOrchestrator) -> tuple[EmailAnalysis, ClassificationOutcome]:
    """Run AI classification for one email and persist the AI's suggestion.

    This writes only to the ai_* columns (plus model_name/analysis_version).
    It never reads or writes user_category, user_priority,
    category_overridden, or priority_overridden — those belong exclusively
    to the user, and re-running this function is always safe to do on an
    email the user has already classified themselves: the AI's suggestion is
    recorded for reference, but EmailAnalysis.category/priority (the
    "effective" values the rest of the app reads) keep preferring the user's
    choice, by construction (see app/models/email_analysis.py).

    model_name records whichever model actually served the request (primary
    or fallback) -- not necessarily the configured primary's model. Which
    provider served it and whether fallback was used are *not* persisted
    (see ClassificationOutcome / orchestrator.py); they're returned here
    alongside the analysis so the route can include them in this one
    response for the "UI transparency" requirement, without a schema
    migration. A later GET of the same email won't be able to show them.
    """
    outcome = orchestrator.classify_email(
        sender=email.sender,
        subject=email.subject,
        body_text=email.body_text,
    )
    result = outcome.result

    analysis = email.analysis
    if analysis is None:
        analysis = EmailAnalysis(email_id=email.id)
        db.add(analysis)

    analysis.ai_category = result.category
    analysis.ai_priority = result.priority
    analysis.ai_category_confidence = result.category_confidence
    analysis.ai_priority_confidence = result.priority_confidence
    analysis.ai_explanation = result.explanation
    analysis.model_name = outcome.model_used
    analysis.analysis_version = ANALYSIS_VERSION

    db.commit()
    db.refresh(analysis)
    return analysis, outcome
