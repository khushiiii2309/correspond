"""Action-item extraction: persistence, re-analysis rules, task decisions."""

from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from app.models.email import Email
from app.models.enums import EmailCategory, EmailSource, PriorityLevel, TaskStatus
from app.models.task import Task
from app.services.ai.orchestrator import AIOrchestrator
from app.services.ai.schemas import AIActionItem, AIClassificationResult, TaskKind
from app.services.classification_ai import analyze_email


def _item(title: str, due: date | None = None, priority=PriorityLevel.MEDIUM) -> AIActionItem:
    return AIActionItem(
        title=title,
        kind=TaskKind.REQUEST,
        source_entity="Daniel Brooks",
        due_date=due,
        priority=priority,
        evidence="From the email body.",
        cta_label=None,
        cta_url=None,
    )


def _result(
    *items: AIActionItem, summary: str = "Budget request.", category=EmailCategory.REQUIRES_ACTION
) -> AIClassificationResult:
    return AIClassificationResult(
        category=category,
        priority=PriorityLevel.HIGH,
        category_confidence=0.9,
        priority_confidence=0.8,
        explanation="Asks for a deliverable.",
        summary=summary,
        security_risk="none",
        security_reasons=[],
        security_warning="",
        action_items=list(items),
    )


class _Provider:
    def __init__(self, result):
        self.result = result
        self.received_at_seen = None

    def classify_email(self, *, sender, subject, body_text, received_at=None):
        self.received_at_seen = received_at
        return self.result


def _orchestrator(provider) -> AIOrchestrator:
    return AIOrchestrator(primary=provider, primary_name="anthropic", primary_model="claude-haiku-5-5")


@pytest.fixture
def email(db_session, demo_user) -> Email:
    email = Email(
        user_id=demo_user.id,
        sender="boss@corp.example",
        recipient=demo_user.email,
        subject="Q3 budget",
        body_text="Please share the revised budget by Friday and confirm Finance should be included.",
        received_at=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        is_read=False,
        source=EmailSource.SAMPLE,
    )
    db_session.add(email)
    db_session.commit()
    return email


def _tasks(db_session, email):
    return db_session.query(Task).filter(Task.source_email_id == email.id).order_by(Task.title).all()


def test_schema_rejects_more_than_five_action_items():
    with pytest.raises(ValidationError):
        _result(*[_item(f"task {i}") for i in range(6)])


def test_schema_allows_empty_summary_for_short_emails():
    assert _result(summary="").summary == ""


def test_schema_rejects_overlong_summary():
    with pytest.raises(ValidationError):
        _result(summary="x" * 601)


def test_analysis_saves_summary_and_creates_suggested_tasks(db_session, email):
    provider = _Provider(_result(_item("Share revised budget", date(2026, 12, 4), PriorityLevel.HIGH), _item("Confirm Finance")))

    analysis, _ = analyze_email(db_session, email, _orchestrator(provider))

    assert analysis.summary == "Budget request."
    assert len(analysis.action_items) == 2
    tasks = _tasks(db_session, email)
    assert [t.title for t in tasks] == ["Confirm Finance", "Share revised budget"]
    share = tasks[1]
    assert share.due_date == date(2026, 12, 4)
    assert share.priority is PriorityLevel.HIGH
    assert share.status is TaskStatus.SUGGESTED
    assert share.is_user_confirmed is False
    assert share.source_email_id == email.id


def test_received_at_is_passed_to_the_provider_for_date_resolution(db_session, email):
    provider = _Provider(_result())
    analyze_email(db_session, email, _orchestrator(provider))
    assert provider.received_at_seen == email.received_at


def test_reanalysis_replaces_untouched_suggestions_without_duplicates(db_session, email):
    analyze_email(db_session, email, _orchestrator(_Provider(_result(_item("Share revised budget")))))
    analyze_email(db_session, email, _orchestrator(_Provider(_result(_item("Share revised budget"), _item("Book review")))))

    assert [t.title for t in _tasks(db_session, email)] == ["Book review", "Share revised budget"]


def test_reanalysis_never_touches_tasks_the_user_acted_on(db_session, email):
    analyze_email(db_session, email, _orchestrator(_Provider(_result(_item("Share revised budget")))))
    task = _tasks(db_session, email)[0]
    task.status = TaskStatus.APPROVED
    task.is_user_confirmed = True
    task.title = "Share revised budget"
    db_session.commit()

    analyze_email(db_session, email, _orchestrator(_Provider(_result(_item("share  revised BUDGET")))))

    tasks = _tasks(db_session, email)
    assert len(tasks) == 1
    assert tasks[0].id == task.id
    assert tasks[0].status is TaskStatus.APPROVED


def test_dismissed_task_stays_dismissed_after_reanalysis(db_session, email):
    analyze_email(db_session, email, _orchestrator(_Provider(_result(_item("Confirm Finance")))))
    task = _tasks(db_session, email)[0]
    task.status = TaskStatus.DISMISSED
    db_session.commit()

    analyze_email(db_session, email, _orchestrator(_Provider(_result(_item("Confirm Finance")))))

    tasks = _tasks(db_session, email)
    assert len(tasks) == 1
    assert tasks[0].status is TaskStatus.DISMISSED


def test_email_with_no_requests_yields_no_tasks(db_session, email):
    analyze_email(db_session, email, _orchestrator(_Provider(_result(category=EmailCategory.UPDATES))))
    assert _tasks(db_session, email) == []


def test_detail_endpoint_shows_tasks_but_hides_dismissed(client, db_session, email):
    from app.api.deps import get_ai_orchestrator
    from app.main import app

    orchestrator = _orchestrator(_Provider(_result(_item("Keep me"), _item("Drop me"))))
    app.dependency_overrides[get_ai_orchestrator] = lambda: orchestrator
    try:
        response = client.post(f"/api/emails/{email.id}/analyze")
    finally:
        app.dependency_overrides.pop(get_ai_orchestrator, None)
    assert response.status_code == 200
    by_title = {t["title"]: t for t in response.json()["tasks"]}
    assert set(by_title) == {"Keep me", "Drop me"}

    patch = client.patch(f"/api/tasks/{by_title['Drop me']['id']}", json={"status": "dismissed"})
    assert patch.status_code == 200

    detail = client.get(f"/api/emails/{email.id}").json()
    assert [t["title"] for t in detail["tasks"]] == ["Keep me"]


def test_approving_a_task_marks_it_user_confirmed(client, db_session, email):
    analyze_email(db_session, email, _orchestrator(_Provider(_result(_item("Share revised budget")))))
    task = _tasks(db_session, email)[0]

    response = client.patch(f"/api/tasks/{task.id}", json={"status": "approved"})

    assert response.status_code == 200
    assert response.json()["status"] == "approved"
    assert response.json()["is_user_confirmed"] is True


def test_patching_unknown_task_returns_404(client):
    response = client.patch("/api/tasks/00000000-0000-0000-0000-000000000000", json={"status": "approved"})
    assert response.status_code == 404
