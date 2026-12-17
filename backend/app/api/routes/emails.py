import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import asc, desc
from sqlalchemy.orm import Session

from app.api.deps import get_ai_orchestrator, get_current_user
from app.core.database import get_db
from app.models.email import Email
from app.models.activity_log import ActivityLog
from app.models.email_analysis import EmailAnalysis
from app.models.enums import ActorType, EmailCategory, PriorityLevel, SecurityRisk
from app.models.user import User
from app.schemas.email import (
    AnalyzePendingResult,
    ClassificationUpdate,
    DemoSeedResult,
    EmailAnalyzeResult,
    EmailCounts,
    EmailDetail,
    EmailListItem,
    ReadStatusUpdate,
    SecurityUpdate,
    SpamUpdate,
)
from app.services.ai.orchestrator import AIOrchestrator
from app.services.ai.provider import AIProviderError
from app.services.classification import set_user_classification
from app.services.classification_ai import analyze_email
from app.services.baseline_security import ensure_baseline_security
from app.services.demo_seed import ensure_demo_user, seed_demo_emails

router = APIRouter(prefix="/emails", tags=["emails"])

_PRIORITY_ORDER = {PriorityLevel.HIGH: 0, PriorityLevel.MEDIUM: 1, PriorityLevel.LOW: 2}
_MAX_ANALYZE_BATCH = 20


def _preview(body_text: str, length: int = 140) -> str:
    collapsed = " ".join(body_text.split())
    return collapsed[:length] + ("…" if len(collapsed) > length else "")


def _to_list_item(email: Email) -> EmailListItem:
    analysis = email.analysis
    # A flagged email is quarantined: it reports Security Quarantine instead of
    # a workflow category and has no priority, so a threat is never presented
    # as ordinary "needs action" mail.
    risk = analysis.security_risk if analysis else SecurityRisk.NONE
    flagged = risk is not SecurityRisk.NONE
    return EmailListItem(
        id=email.id,
        sender=email.sender,
        subject=email.subject,
        preview=_preview(email.body_text),
        received_at=email.received_at,
        is_read=email.is_read,
        source=email.source,
        category=None if not analysis else analysis.effective_category,
        priority=None if flagged or not analysis else analysis.priority,
        # Same definition as Email.visible_analysis: real AI or user content,
        # not just a security-baseline placeholder (which only fills in the
        # fields read above, via `analysis`/`risk`, never ai_category alone).
        has_analysis=email.visible_analysis is not None,
        security_risk=risk,
    )


@router.post("/analyze-pending", response_model=AnalyzePendingResult)
def analyze_pending(
    limit: int = Query(default=5, ge=1, le=_MAX_ANALYZE_BATCH),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    orchestrator: AIOrchestrator = Depends(get_ai_orchestrator),
) -> AnalyzePendingResult:
    """Analyze the newest emails that have never been analyzed.

    Bounded per call (each email is one provider request) so a click can't
    run up an unbounded bill. This is what fills the Tasks view from a fresh
    inbox. If the provider fails after at least one success, the batch stops
    and reports what it did; if it fails on the first email, the normal
    502/503 handling applies.
    """
    pending_filter = (Email.user_id == current_user.id) & Email.is_spam.is_(False) & (
        ~Email.analysis.has() | Email.analysis.has(EmailAnalysis.ai_category.is_(None))
    )
    pending = db.query(Email).filter(pending_filter).order_by(desc(Email.received_at)).limit(limit).all()

    analyzed = 0
    stopped_early = False
    for email in pending:
        try:
            analyze_email(db, email, orchestrator)
        except AIProviderError:
            if analyzed == 0:
                raise
            db.rollback()
            stopped_early = True
            break
        analyzed += 1

    remaining = db.query(Email).filter(pending_filter).count()
    return AnalyzePendingResult(analyzed=analyzed, remaining=remaining, stopped_early=stopped_early)


@router.post("/demo/seed", response_model=DemoSeedResult)
def seed_demo_inbox(db: Session = Depends(get_db)) -> DemoSeedResult:
    user = ensure_demo_user(db)
    return seed_demo_emails(db, user)


@router.get("", response_model=list[EmailListItem])
def list_emails(
    category: EmailCategory | None = Query(default=None),
    priority: PriorityLevel | None = Query(default=None),
    security: bool = Query(default=False, description="Only emails flagged as a security risk"),
    unread_only: bool = Query(default=False),
    search: str | None = Query(default=None, max_length=200),
    sort: str = Query(default="date", pattern="^(date|priority)$"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[EmailListItem]:
    ensure_baseline_security(db, current_user.id)
    query = db.query(Email).filter(Email.user_id == current_user.id, Email.is_spam.is_(False))

    if category is EmailCategory.SECURITY_QUARANTINE:
        category = None
        security = True

    if unread_only:
        query = query.filter(Email.is_read.is_(False))

    if search:
        like = f"%{search}%"
        query = query.filter((Email.subject.ilike(like)) | (Email.sender.ilike(like)) | (Email.body_text.ilike(like)))

    if security:
        query = query.filter(
            Email.analysis.has(
                (EmailAnalysis.ai_security_risk != SecurityRisk.NONE) & (EmailAnalysis.security_cleared.is_(False))
            )
        )

    if category is not None or priority is not None:
        # Flagged emails are excluded from workflow filters: a phishing mail
        # must not show up under "Requires Action".
        query = query.filter(
            ~Email.analysis.has(
                (EmailAnalysis.ai_security_risk != SecurityRisk.NONE) & (EmailAnalysis.security_cleared.is_(False))
            )
            | ~Email.analysis.has()
        )

    if category is not None:
        query = query.filter(Email.analysis.has(EmailAnalysis.category == category))

    if priority is not None:
        query = query.filter(Email.analysis.has(EmailAnalysis.priority == priority))

    if sort == "date":
        query = query.order_by(desc(Email.received_at))
    else:
        query = query.order_by(asc(Email.received_at))

    emails = query.all()

    items = [_to_list_item(email) for email in emails]
    if sort == "priority":
        items.sort(key=lambda item: _PRIORITY_ORDER.get(item.priority, 99))

    return items


@router.get("/counts", response_model=EmailCounts)
def email_counts(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> EmailCounts:
    """Numbers for the sidebar: unread mail, and flagged mail still quarantined."""
    ensure_baseline_security(db, current_user.id)
    base = db.query(Email).filter(Email.user_id == current_user.id, Email.is_spam.is_(False))
    flagged = Email.analysis.has(
        (EmailAnalysis.ai_security_risk != SecurityRisk.NONE) & (EmailAnalysis.security_cleared.is_(False))
    )
    return EmailCounts(
        unread=base.filter(Email.is_read.is_(False)).count(),
        quarantined=base.filter(flagged).count(),
    )


@router.get("/{email_id}", response_model=EmailDetail)
def get_email(
    email_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> EmailDetail:
    ensure_baseline_security(db, current_user.id)
    email = db.query(Email).filter(Email.id == email_id, Email.user_id == current_user.id).first()
    if email is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email not found")
    return email


@router.patch("/{email_id}/read-status", response_model=EmailDetail)
def update_read_status(
    email_id: uuid.UUID,
    payload: ReadStatusUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> EmailDetail:
    email = db.query(Email).filter(Email.id == email_id, Email.user_id == current_user.id).first()
    if email is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email not found")

    email.is_read = payload.is_read
    db.commit()
    db.refresh(email)
    return email


@router.patch("/{email_id}/analysis", response_model=EmailDetail)
def update_classification(
    email_id: uuid.UUID,
    payload: ClassificationUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> EmailDetail:
    if payload.category is None and payload.priority is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Provide a category and/or a priority to update"
        )

    if payload.category is EmailCategory.SECURITY_QUARANTINE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Security Quarantine is set by the security check, not chosen by hand",
        )

    email = db.query(Email).filter(Email.id == email_id, Email.user_id == current_user.id).first()
    if email is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email not found")

    set_user_classification(db, email, payload.category, payload.priority)
    db.expire(email, ["analysis"])
    return email


@router.patch("/{email_id}/security", response_model=EmailDetail)
def update_security(
    email_id: uuid.UUID,
    payload: SecurityUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> EmailDetail:
    """The user's call on a security flag: mark it safe (a false positive) or restore it."""
    email = db.query(Email).filter(Email.id == email_id, Email.user_id == current_user.id).first()
    if email is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email not found")
    if email.analysis is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This email has not been analyzed")
    email.analysis.security_cleared = payload.cleared
    db.commit()
    db.expire(email, ["analysis"])
    return email


@router.patch("/{email_id}/spam", response_model=EmailDetail)
def update_spam(
    email_id: uuid.UUID,
    payload: SpamUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> EmailDetail:
    """Report & move to spam (or undo). Local only: nothing is sent to a provider yet."""
    email = db.query(Email).filter(Email.id == email_id, Email.user_id == current_user.id).first()
    if email is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email not found")
    email.is_spam = payload.spam
    db.add(
        ActivityLog(
            user_id=current_user.id,
            email_id=email.id,
            action_type="email_spam" if payload.spam else "email_unspam",
            description=f'{"Moved to spam" if payload.spam else "Restored from spam"}: "{email.subject}".',
            actor=ActorType.USER,
        )
    )
    db.commit()
    db.refresh(email)
    return email


@router.post("/{email_id}/analyze", response_model=EmailAnalyzeResult)
def analyze_email_route(
    email_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    orchestrator: AIOrchestrator = Depends(get_ai_orchestrator),
) -> EmailAnalyzeResult:
    email = db.query(Email).filter(Email.id == email_id, Email.user_id == current_user.id).first()
    if email is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Email not found")

    # AIProviderNotConfiguredError/AIProviderError are turned into 503/502
    # responses by the exception handlers registered in app/main.py — that
    # covers both this call and get_ai_orchestrator() raising during
    # dependency resolution, above, with one consistent mapping.
    _, outcome = analyze_email(db, email, orchestrator)

    db.expire(email, ["analysis"])
    return EmailAnalyzeResult(
        **EmailDetail.model_validate(email).model_dump(),
        ai_provider_used=outcome.provider_used,
        ai_fallback_used=outcome.fallback_used,
        ai_fallback_reason=outcome.fallback_reason.value if outcome.fallback_reason else None,
    )
