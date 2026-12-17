"""Task extraction pipeline: override rule, noise gate, CTA validation, unread state, auto-completion."""

from datetime import date, datetime, timedelta, timezone

from app.api.deps import get_ai_orchestrator
from app.main import app
from app.models.email import Email
from app.models.enums import EmailCategory, EmailSource, PriorityLevel, TaskStatus
from app.models.task import Task
from app.services.ai.orchestrator import AIOrchestrator
from app.services.ai.schemas import AIActionItem, AIClassificationResult, TaskKind
from app.services.classification_ai import analyze_email

APPLY_URL = "https://boards.example.com/acme/apply/123"
JOB_BODY = f"Your application for Senior Product Designer is incomplete. Resume it here: {APPLY_URL}"


def _item(title="Finish incomplete job application", url=APPLY_URL, kind=TaskKind.APPLICATION):
    return AIActionItem(
        title=title,
        kind=kind,
        source_entity="Greenhouse / Acme Corp",
        due_date=None,
        priority=PriorityLevel.HIGH,
        evidence="Your application is incomplete.",
        cta_label="Resume Application" if url else None,
        cta_url=url,
    )


def _result(items=(), category=EmailCategory.REQUIRES_ACTION, risk="none"):
    return AIClassificationResult(
        category=category,
        priority=PriorityLevel.HIGH,
        category_confidence=0.9,
        priority_confidence=0.8,
        explanation="test",
        security_risk=risk,
        security_reasons=[],
        security_warning="",
        summary="",
        action_items=list(items),
    )


class _Provider:
    def __init__(self, result):
        self.result = result

    def classify_email(self, *, sender, subject, body_text, received_at=None):
        return self.result


def _orch(result):
    return AIOrchestrator(primary=_Provider(result), primary_name="anthropic", primary_model="m")


def _email(db, user, *, sender, subject, body, hours_ago=2):
    email = Email(
        user_id=user.id,
        sender=sender,
        recipient=user.email,
        subject=subject,
        body_text=body,
        received_at=datetime.now(timezone.utc) - timedelta(hours=hours_ago),
        is_read=False,
        source=EmailSource.SAMPLE,
    )
    db.add(email)
    db.commit()
    db.refresh(email)
    return email


def _tasks(db, email):
    return db.query(Task).filter(Task.source_email_id == email.id).all()


def test_application_reminder_becomes_an_unread_task_with_a_verified_cta(db_session, demo_user):
    email = _email(db_session, demo_user, sender="jobs@acme-careers.com", subject="Finish your application", body=JOB_BODY)
    analyze_email(db_session, email, _orch(_result([_item()])))
    (task,) = _tasks(db_session, email)
    assert task.is_unread is True and task.state == "pending"
    assert task.source_entity == "Greenhouse / Acme Corp"
    assert task.cta_url == APPLY_URL and task.cta_label == "Resume Application"


def test_invented_cta_link_is_dropped_but_task_kept(db_session, demo_user):
    email = _email(db_session, demo_user, sender="jobs@acme-careers.com", subject="Finish your application", body=JOB_BODY)
    analyze_email(db_session, email, _orch(_result([_item(url="https://evil.example.com/steal")])))
    (task,) = _tasks(db_session, email)
    assert task.cta_url is None and task.cta_label is None


def test_promotional_mail_never_creates_tasks_even_if_the_model_proposes_one(db_session, demo_user):
    email = _email(
        db_session,
        demo_user,
        sender="deals@shop.example.com",
        subject="You left something in your cart",
        body="Forgot something? Use code SAVE20 for 20% off. https://shop.example.com/cart Unsubscribe anytime.",
    )
    analyze_email(db_session, email, _orch(_result([_item("Complete your purchase", kind=TaskKind.REQUEST)])))
    assert _tasks(db_session, email) == []


def test_bulk_sender_gets_no_fallback_task(db_session, demo_user):
    email = _email(db_session, demo_user, sender="noreply@vendor.example.com", subject="Action needed", body="Please act.")
    analyze_email(db_session, email, _orch(_result()))
    assert _tasks(db_session, email) == []


def test_confirmation_email_completes_the_matching_pending_task(db_session, demo_user):
    reminder = _email(
        db_session, demo_user, sender="jobs@acme-careers.com", subject="Finish your application", body=JOB_BODY, hours_ago=5
    )
    analyze_email(db_session, reminder, _orch(_result([_item()])))
    confirmation = _email(
        db_session,
        demo_user,
        sender="no-reply@acme-careers.com",
        subject="Thank you for submitting your application",
        body="We have received your application for Senior Product Designer.",
        hours_ago=1,
    )

    analyze_email(db_session, confirmation, _orch(_result(category=EmailCategory.UPDATES)))

    db_session.refresh(_tasks(db_session, reminder)[0])
    (task,) = _tasks(db_session, reminder)
    assert task.status is TaskStatus.COMPLETED and task.completed_at is not None and task.is_unread is False


def test_confirmation_from_an_unrelated_sender_does_not_complete_the_task(db_session, demo_user):
    reminder = _email(
        db_session, demo_user, sender="jobs@acme-careers.com", subject="Finish your application", body=JOB_BODY, hours_ago=5
    )
    analyze_email(db_session, reminder, _orch(_result([_item()])))
    other = _email(
        db_session,
        demo_user,
        sender="hr@unrelated-firm.example.org",
        subject="Thank you for submitting your application",
        body="We have received your application.",
        hours_ago=1,
    )
    analyze_email(db_session, other, _orch(_result(category=EmailCategory.UPDATES)))
    (task,) = _tasks(db_session, reminder)
    assert task.status is TaskStatus.SUGGESTED


def test_reanalysis_keeps_an_opened_task_seen(db_session, demo_user):
    email = _email(db_session, demo_user, sender="jobs@acme-careers.com", subject="Finish your application", body=JOB_BODY)
    analyze_email(db_session, email, _orch(_result([_item()])))
    (task,) = _tasks(db_session, email)
    task.is_unread = False
    db_session.commit()

    analyze_email(db_session, email, _orch(_result([_item()])))

    (again,) = _tasks(db_session, email)
    assert again.is_unread is False


def test_task_summary_counts_and_mark_seen(client, db_session, demo_user):
    email = _email(db_session, demo_user, sender="jobs@acme-careers.com", subject="Finish your application", body=JOB_BODY)
    analyze_email(db_session, email, _orch(_result([_item()])))

    assert client.get("/api/tasks/summary").json() == {"unread": 1, "pending": 1}
    task_id = client.get("/api/tasks").json()[0]["id"]

    seen = client.patch(f"/api/tasks/{task_id}", json={"is_unread": False}).json()
    assert seen["is_unread"] is False and seen["state"] == "pending"
    assert client.get("/api/tasks/summary").json() == {"unread": 0, "pending": 1}

    done = client.patch(f"/api/tasks/{task_id}", json={"status": "completed"}).json()
    assert done["state"] == "completed"
    assert client.get("/api/tasks/summary").json() == {"unread": 0, "pending": 0}
    assert client.patch(f"/api/tasks/{task_id}", json={}).status_code == 422


def test_quarantined_email_reports_quarantine_blocks_links_and_has_warning(client, db_session, demo_user):
    email = _email(
        db_session,
        demo_user,
        sender="it-helpdesk-alert@secure-mail-verify.com",
        subject="URGENT: Your mailbox storage is full — verify now",
        body="Your mailbox will be suspended within 24 hours. Enter your current password to verify your identity: "
        "http://mail-verify.secure-check.top/login",
    )
    app.dependency_overrides[get_ai_orchestrator] = lambda: _orch(_result([_item()], risk="none"))
    try:
        analysis = client.post(f"/api/emails/{email.id}/analyze").json()["analysis"]
    finally:
        app.dependency_overrides.pop(get_ai_orchestrator, None)

    assert analysis["category"] == "security_quarantine"
    assert analysis["is_suspicious"] is True and analysis["block_links"] is True
    assert analysis["security_risk"] == "high" and "AI" not in analysis["security_warning"]
    assert _tasks(db_session, email) == []

    # "Looks safe" restores the workflow category underneath.
    cleared = client.patch(f"/api/emails/{email.id}/security", json={"cleared": True}).json()["analysis"]
    assert cleared["category"] == "requires_action" and cleared["block_links"] is False


def test_security_quarantine_cannot_be_chosen_by_hand(client, db_session, demo_user):
    email = _email(db_session, demo_user, sender="a@b.com", subject="x", body="y")
    response = client.patch(f"/api/emails/{email.id}/analysis", json={"category": "security_quarantine"})
    assert response.status_code == 400


def test_quarantine_filter_and_spam_hide_and_counts(client, db_session, demo_user):
    phish = _email(
        db_session,
        demo_user,
        sender="it-helpdesk-alert@secure-mail-verify.com",
        subject="URGENT verify now",
        body="Account will be suspended within 24 hours. Enter your password: http://x.secure-check.top/a",
    )
    ok = _email(db_session, demo_user, sender="maria@northfield.example.com", subject="Feedback", body="Please send feedback.")
    app.dependency_overrides[get_ai_orchestrator] = lambda: _orch(_result())
    try:
        client.post(f"/api/emails/{phish.id}/analyze")
        client.post(f"/api/emails/{ok.id}/analyze")
    finally:
        app.dependency_overrides.pop(get_ai_orchestrator, None)

    quarantined = client.get("/api/emails?category=security_quarantine").json()
    assert [e["id"] for e in quarantined] == [str(phish.id)]
    assert client.get("/api/emails/counts").json() == {"unread": 2, "quarantined": 1}

    client.patch(f"/api/emails/{phish.id}/spam", json={"spam": True})
    assert all(e["id"] != str(phish.id) for e in client.get("/api/emails").json())
    assert client.get("/api/emails/counts").json() == {"unread": 1, "quarantined": 0}
    client.patch(f"/api/emails/{phish.id}/spam", json={"spam": False})
    assert any(e["id"] == str(phish.id) for e in client.get("/api/emails").json())


def test_task_from_spam_email_is_excluded_from_list_and_summary(client, db_session, demo_user):
    email = _email(db_session, demo_user, sender="jobs@acme-careers.com", subject="Finish your application", body=JOB_BODY)
    analyze_email(db_session, email, _orch(_result([_item()])))

    before = client.get("/api/tasks").json()
    assert any(t["source_email_id"] == str(email.id) for t in before)
    assert client.get("/api/tasks/summary").json() == {"unread": 1, "pending": 1}

    client.patch(f"/api/emails/{email.id}/spam", json={"spam": True})

    after = client.get("/api/tasks").json()
    assert all(t["source_email_id"] != str(email.id) for t in after)
    assert client.get("/api/tasks/summary").json() == {"unread": 0, "pending": 0}

    # Unspam restores it -- the exclusion tracks the live flag, not a one-way removal.
    client.patch(f"/api/emails/{email.id}/spam", json={"spam": False})
    restored = client.get("/api/tasks").json()
    assert any(t["source_email_id"] == str(email.id) for t in restored)
    assert client.get("/api/tasks/summary").json() == {"unread": 1, "pending": 1}


def test_marking_source_email_spam_does_not_modify_the_task_record(db_session, demo_user):
    email = _email(db_session, demo_user, sender="jobs@acme-careers.com", subject="Finish your application", body=JOB_BODY)
    analyze_email(db_session, email, _orch(_result([_item()])))
    (task,) = _tasks(db_session, email)
    status_before, confirmed_before, unread_before = task.status, task.is_user_confirmed, task.is_unread

    email.is_spam = True
    db_session.commit()

    db_session.refresh(task)
    assert task.status == status_before
    assert task.is_user_confirmed == confirmed_before
    assert task.is_unread == unread_before


def test_dismissed_and_spam_filters_combine_in_task_list(client, db_session, demo_user):
    kept = _email(db_session, demo_user, sender="jobs@acme-careers.com", subject="Finish your application", body=JOB_BODY)
    spammed = _email(
        db_session, demo_user, sender="jobs@other-careers.com", subject="Finish your other application", body=JOB_BODY
    )
    analyze_email(db_session, kept, _orch(_result([_item()])))
    analyze_email(db_session, spammed, _orch(_result([_item()])))
    (kept_task,) = _tasks(db_session, kept)
    client.patch(f"/api/tasks/{kept_task.id}", json={"status": "dismissed"})
    client.patch(f"/api/emails/{spammed.id}/spam", json={"spam": True})

    visible = client.get("/api/tasks").json()
    assert all(t["source_email_id"] not in (str(kept.id), str(spammed.id)) for t in visible)

    with_dismissed = client.get("/api/tasks?include_dismissed=true").json()
    assert any(t["source_email_id"] == str(kept.id) for t in with_dismissed)
    assert all(t["source_email_id"] != str(spammed.id) for t in with_dismissed)


def test_unanalyzed_phishing_is_quarantined_immediately_without_a_model_call(client, db_session, demo_user):
    phish = _email(
        db_session,
        demo_user,
        sender="it-helpdesk-alert@secure-mail-verify.com",
        subject="URGENT verify now",
        body="Account will be suspended within 24 hours. Enter your password: http://x.secure-check.top/a",
    )
    listed = {e["id"]: e for e in client.get("/api/emails").json()}
    assert listed[str(phish.id)]["category"] == "security_quarantine"
    assert listed[str(phish.id)]["has_analysis"] is False

    detail = client.get(f"/api/emails/{phish.id}").json()
    assert detail["security"]["is_suspicious"] is True and detail["security"]["block_links"] is True
    assert detail["security"]["risk_level"] == "high"
    assert "AI" not in detail["security"]["warning_message"]
