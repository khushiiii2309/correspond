from sqlalchemy.orm import Session

from app.models.task import Task
from app.models.enums import TaskStatus

from app.models.email import Email
from app.models.email_analysis import EmailAnalysis
from app.services.ai.orchestrator import AIOrchestrator, ClassificationOutcome

ANALYSIS_VERSION = "2b"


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
        received_at=email.received_at,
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
    analysis.summary = result.summary
    # Raw AI output kept as-is for reference; the editable, user-facing
    # records are the Task rows written below.
    analysis.action_items = [item.model_dump(mode="json") for item in result.action_items]
    analysis.model_name = outcome.model_used
    analysis.analysis_version = ANALYSIS_VERSION

    _sync_suggested_tasks(db, email, result)

    db.commit()
    db.refresh(analysis)
    return analysis, outcome


def _normalize_title(title: str) -> str:
    return " ".join(title.lower().split())


def _sync_suggested_tasks(db: Session, email: Email, result) -> None:
    """Refresh this email's AI-suggested tasks without touching the user's.

    - Still-SUGGESTED tasks the user never acted on are replaced by the new
      run's items (so re-analysis doesn't pile up duplicates).
    - Anything the user acted on -- approved, in progress, completed -- is
      left exactly as it is, and an AI item matching one of those is not
      re-added.
    - A DISMISSED task stays dismissed: an AI item with the same title is
      not suggested again.
    """
    existing = db.query(Task).filter(Task.source_email_id == email.id).all()

    for task in existing:
        if task.status is TaskStatus.SUGGESTED and not task.is_user_confirmed:
            db.delete(task)

    already_handled = {_normalize_title(t.title) for t in existing if t.status is not TaskStatus.SUGGESTED}

    seen: set[str] = set()
    for item in result.action_items:
        key = _normalize_title(item.title)
        if key in already_handled or key in seen:
            continue
        seen.add(key)
        db.add(
            Task(
                user_id=email.user_id,
                source_email_id=email.id,
                title=item.title,
                description=item.evidence,
                due_date=item.due_date,
                priority=item.priority,
                status=TaskStatus.SUGGESTED,
                is_user_confirmed=False,
            )
        )
