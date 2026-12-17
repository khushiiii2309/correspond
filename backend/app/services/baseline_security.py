"""Instant, model-free security screening for mail that has not been analyzed yet.

Without this, a phishing email would look like ordinary mail until someone
spent an AI call on it. The deterministic checks are free, so every email
gets a baseline analysis row with only the security fields filled in
(ai_category stays null, so the email still counts as "pending analysis").
analyze_email later overwrites these fields with max(model, heuristics).
"""

from sqlalchemy.orm import Session

from app.models.email import Email
from app.models.email_analysis import EmailAnalysis
from app.models.enums import SecurityRisk
from app.services.security import assess_security, user_warning


def ensure_baseline_security(db: Session, user_id, limit: int = 200) -> int:
    """Create the baseline row for any of this user's emails that lack one. Idempotent."""
    emails = (
        db.query(Email)
        .filter(Email.user_id == user_id, ~Email.analysis.has())
        .order_by(Email.received_at.desc())
        .limit(limit)
        .all()
    )
    for email in emails:
        assessment = assess_security(sender=email.sender, subject=email.subject, body_text=email.body_text)
        flagged = assessment.risk is not SecurityRisk.NONE
        db.add(
            EmailAnalysis(
                email_id=email.id,
                ai_security_risk=assessment.risk,
                security_flags=assessment.reasons,
                security_warning=user_warning(None, assessment.reasons, assessment.risk) if flagged else None,
                summary="",
            )
        )
    if emails:
        db.commit()
    return len(emails)
