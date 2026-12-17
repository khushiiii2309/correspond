from sqlalchemy.orm import Session

from app.models.activity_log import ActivityLog
from app.models.email import Email
from app.models.email_analysis import EmailAnalysis
from app.models.enums import ActorType, EmailCategory, PriorityLevel, SecurityRisk, TaskStatus
from app.models.task import Task
from app.services.ai.orchestrator import AIOrchestrator, ClassificationOutcome
from app.services.ai.schemas import AIActionItem, AIClassificationResult
from app.services.security import assess_security, combine_risk, user_warning
from app.services.task_filter import (
    confirms_completion,
    is_bulk_sender,
    is_noise_email,
    safe_cta_url,
    task_matches_confirmation,
)

ANALYSIS_VERSION = "4"

# Upper bound on how much of one email is sent to a provider: caps cost and
# the amount of attacker-controlled text a single request can carry.
MAX_BODY_CHARS = 20_000

_PENDING = (TaskStatus.SUGGESTED, TaskStatus.APPROVED, TaskStatus.IN_PROGRESS)


def analyze_email(db: Session, email: Email, orchestrator: AIOrchestrator) -> tuple[EmailAnalysis, ClassificationOutcome]:
    """Run analysis for one email and persist the AI's suggestion.

    Writes only the ai_* columns (plus summary, security fields, model and
    version). It never reads or writes user_category, user_priority,
    category_overridden, priority_overridden or security_cleared -- those
    belong to the user, so re-running this is safe on an email the user
    already handled.

    Security is decided in code, not by the model: the verdict is the higher
    of the model's judgement and the deterministic checks in security.py.
    A flagged email is quarantined: it never produces tasks or links.

    Which provider served the request is returned (not persisted) so the
    route can include it in this one response.
    """
    outcome = orchestrator.classify_email(
        sender=email.sender,
        subject=email.subject,
        body_text=email.body_text[:MAX_BODY_CHARS],
        received_at=email.received_at,
    )
    result = outcome.result

    # The deterministic check sees the whole message, not just the capped part.
    heuristic = assess_security(sender=email.sender, subject=email.subject, body_text=email.body_text)
    risk = combine_risk(result.security_risk, heuristic.risk)
    reasons: list[str] = []
    if risk is not SecurityRisk.NONE:
        for reason in [*heuristic.reasons, *result.security_reasons]:
            if reason not in reasons:
                reasons.append(reason)
        reasons = reasons[:6]
    flagged = risk is not SecurityRisk.NONE

    analysis = email.analysis
    if analysis is None:
        analysis = EmailAnalysis(email_id=email.id)
        db.add(analysis)

    analysis.ai_category = EmailCategory(result.category.value)
    analysis.ai_priority = result.priority
    analysis.ai_category_confidence = result.category_confidence
    analysis.ai_priority_confidence = result.priority_confidence
    analysis.ai_explanation = result.explanation
    analysis.ai_security_risk = risk
    analysis.security_flags = reasons
    analysis.security_warning = user_warning(result.security_warning, reasons, risk)
    analysis.summary = result.summary

    # Mandatory override: a flagged email can never carry a task or a CTA.
    items = [] if flagged else _allowed_items(email, result.action_items)
    analysis.action_items = [item.model_dump(mode="json") for item in items]
    analysis.model_name = outcome.model_used
    analysis.analysis_version = ANALYSIS_VERSION

    _sync_suggested_tasks(db, email, items, flagged=flagged)
    if not flagged:
        _ensure_task_for_action_email(db, email, analysis)
        _complete_matching_tasks(db, email)

    db.commit()
    db.refresh(analysis)
    return analysis, outcome


def _allowed_items(email: Email, items: list[AIActionItem]) -> list[AIActionItem]:
    """Apply the noise filter and re-validate every link the model returned."""
    if is_noise_email(sender=email.sender, subject=email.subject, body_text=email.body_text):
        return []
    cleaned = []
    for item in items:
        url = safe_cta_url(item.cta_url, email.body_text)
        cleaned.append(item.model_copy(update={"cta_url": url, "cta_label": item.cta_label if url else None}))
    return cleaned


def _normalize_title(title: str) -> str:
    return " ".join(title.lower().split())


def _sync_suggested_tasks(db: Session, email: Email, items, *, flagged: bool) -> None:
    """Refresh this email's AI-created tasks without touching the user's.

    - Pending tasks the user never acted on are replaced by the new run's
      items (so re-analysis doesn't pile up duplicates). If the email is now
      flagged they are removed and none are added.
    - Anything the user acted on -- approved, in progress, completed -- is
      left exactly as it is, and an AI item matching one of those is not
      re-added.
    - A DISMISSED task stays dismissed: an item with the same title is not
      created again.
    - A replaced task the user had already opened stays "seen", so
      re-analysis doesn't make old tasks look new again.
    """
    db.flush()
    existing = db.query(Task).filter(Task.source_email_id == email.id).all()

    seen_titles: set[str] = set()
    for task in existing:
        if task.status is TaskStatus.SUGGESTED and not task.is_user_confirmed:
            if not task.is_unread:
                seen_titles.add(_normalize_title(task.title))
            db.delete(task)

    if flagged:
        return

    already_handled = {_normalize_title(t.title) for t in existing if t.status is not TaskStatus.SUGGESTED}

    created: set[str] = set()
    for item in items:
        key = _normalize_title(item.title)
        if key in already_handled or key in created:
            continue
        created.add(key)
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
                is_unread=key not in seen_titles,
                source_entity=item.source_entity,
                cta_label=item.cta_label,
                cta_url=item.cta_url,
            )
        )


def _ensure_task_for_action_email(db: Session, email: Email, analysis: EmailAnalysis) -> None:
    """A real Requires Action email should not leave the Tasks view empty.

    If it is a Requires Action email (the user's category wins over the AI's),
    is not bulk or promotional mail, and has no tasks at all -- not even
    dismissed ones, which would mean the user already decided -- add one
    "respond" task.
    """
    if analysis.category is not EmailCategory.REQUIRES_ACTION:
        return
    if is_noise_email(sender=email.sender, subject=email.subject, body_text=email.body_text):
        return
    if is_bulk_sender(email.sender):
        return
    db.flush()
    if db.query(Task).filter(Task.source_email_id == email.id).count() > 0:
        return
    subject = email.subject.strip() or "(no subject)"
    db.add(
        Task(
            user_id=email.user_id,
            source_email_id=email.id,
            title=f"Respond: {subject}"[:300],
            description="This email needs a response or action from you.",
            priority=analysis.priority or PriorityLevel.MEDIUM,
            status=TaskStatus.SUGGESTED,
            is_user_confirmed=False,
            is_unread=True,
            source_entity=email.sender.split("<")[0].strip().strip('"') or email.sender,
        )
    )


def _complete_matching_tasks(db: Session, email: Email) -> None:
    """Close pending tasks that this email confirms are done.

    Only for a confirmation ("thank you for submitting your application")
    that arrives after the task's own email, from the same sender domain or
    naming the same entity, and about the same topic. Each closure is written
    to the activity log so the user can see what happened and why.
    """
    if not confirms_completion(email.subject, email.body_text):
        return
    db.flush()
    candidates = (
        db.query(Task)
        .join(Email, Task.source_email_id == Email.id)
        .filter(
            Task.user_id == email.user_id,
            Task.status.in_(_PENDING),
            Task.source_email_id != email.id,
            Email.received_at <= email.received_at,
        )
        .all()
    )
    for task in candidates:
        if not task_matches_confirmation(
            task_title=task.title,
            task_entity=task.source_entity,
            task_sender=task.source_email.sender,
            conf_sender=email.sender,
            conf_subject=email.subject,
            conf_body=email.body_text,
        ):
            continue
        task.status = TaskStatus.COMPLETED
        task.is_unread = False
        task.completed_at = email.received_at
        db.add(
            ActivityLog(
                user_id=email.user_id,
                email_id=email.id,
                action_type="task_auto_completed",
                description=f'Marked "{task.title}" as done because of "{email.subject}".',
                actor=ActorType.SYSTEM,
                metadata_json={"task_id": str(task.id)},
            )
        )
