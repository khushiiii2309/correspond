import uuid

from app.models.email import Email
from app.models.email_analysis import EmailAnalysis
from app.models.enums import EmailCategory, PriorityLevel


def _first_email_id(client):
    """An ordinary email id: not the newest, which can legitimately be one of
    the demo's deliberately-flagged phishing/injection samples -- pick by the
    stable, already-reported security_risk field instead of list position."""
    client.post("/api/emails/demo/seed")
    emails = client.get("/api/emails").json()
    return next(e["id"] for e in emails if e["security_risk"] == "none")


def test_set_category_creates_analysis_row(client):
    email_id = _first_email_id(client)

    response = client.patch(f"/api/emails/{email_id}/analysis", json={"category": "primary"})
    assert response.status_code == 200

    detail = response.json()
    assert detail["analysis"]["category"] == "primary"
    assert detail["analysis"]["category_overridden"] is True
    assert detail["analysis"]["ai_category"] is None
    assert detail["analysis"]["priority_overridden"] is False


def test_set_priority_only_does_not_touch_category(client):
    email_id = _first_email_id(client)

    client.patch(f"/api/emails/{email_id}/analysis", json={"category": "requires_action"})
    response = client.patch(f"/api/emails/{email_id}/analysis", json={"priority": "high"})

    detail = response.json()
    assert detail["analysis"]["category"] == "requires_action"
    assert detail["analysis"]["priority"] == "high"
    assert detail["analysis"]["priority_overridden"] is True


def test_user_override_takes_precedence_over_ai_suggestion(client, db_session):
    email_id = _first_email_id(client)

    # _first_email_id already did a GET, which gives every email a baseline
    # security row (see ensure_baseline_security) -- update it in place, the
    # same way analyze_email would, rather than inserting a second row.
    analysis = db_session.query(EmailAnalysis).filter(EmailAnalysis.email_id == uuid.UUID(email_id)).one()
    analysis.ai_category = EmailCategory.REVIEW_LATER
    analysis.ai_priority = PriorityLevel.LOW
    analysis.summary = "AI generated summary"
    db_session.commit()

    detail = client.get(f"/api/emails/{email_id}").json()
    assert detail["analysis"]["category"] == "review_later"
    assert detail["analysis"]["category_overridden"] is False

    response = client.patch(f"/api/emails/{email_id}/analysis", json={"category": "primary"})
    updated = response.json()
    assert updated["analysis"]["category"] == "primary"
    assert updated["analysis"]["ai_category"] == "review_later"
    assert updated["analysis"]["category_overridden"] is True
    # Priority was never overridden, so the AI suggestion still applies.
    assert updated["analysis"]["priority"] == "low"
    assert updated["analysis"]["priority_overridden"] is False


def test_visible_analysis_exposes_ai_priority_without_ai_category(client, db_session):
    """ai_priority alone (no ai_category yet, no user override) is still
    real AI content, not a bare security-baseline placeholder -- it must not
    be hidden by Email.visible_analysis, and the API must still show it."""
    email_id = _first_email_id(client)

    # _first_email_id already did a GET, which gives every email a baseline
    # security row (see ensure_baseline_security) -- its security fields are
    # already populated (none/no flags, since this is a non-flagged email);
    # update it in place with just an AI priority, the way a provider
    # response that only resolved priority so far would.
    analysis = db_session.query(EmailAnalysis).filter(EmailAnalysis.email_id == uuid.UUID(email_id)).one()
    analysis.ai_priority = PriorityLevel.HIGH
    db_session.commit()
    db_session.refresh(analysis)

    email = db_session.query(Email).filter(Email.id == uuid.UUID(email_id)).one()
    assert email.visible_analysis is analysis

    detail = client.get(f"/api/emails/{email_id}").json()
    assert detail["analysis"] is not None
    assert detail["analysis"]["ai_priority"] == "high"
    assert detail["analysis"]["ai_category"] is None
    assert detail["analysis"]["priority"] == "high"


def test_list_endpoint_reports_has_analysis_for_ai_priority_without_category(client, db_session):
    """_to_list_item must use the same "is there a visible analysis" rule as
    Email.visible_analysis, not just "is ai_category set" -- otherwise a
    record with only ai_priority populated would report has_analysis=False
    in the list even though the detail endpoint shows it."""
    email_id = _first_email_id(client)

    analysis = db_session.query(EmailAnalysis).filter(EmailAnalysis.email_id == uuid.UUID(email_id)).one()
    analysis.ai_priority = PriorityLevel.HIGH
    db_session.commit()

    item = next(e for e in client.get("/api/emails").json() if e["id"] == email_id)
    assert item["has_analysis"] is True
    assert item["category"] is None
    assert item["priority"] == "high"


def test_update_classification_requires_at_least_one_field(client):
    email_id = _first_email_id(client)
    response = client.patch(f"/api/emails/{email_id}/analysis", json={})
    assert response.status_code == 400


def test_update_classification_not_found(client):
    response = client.patch(f"/api/emails/{uuid.uuid4()}/analysis", json={"category": "primary"})
    assert response.status_code == 404


def test_category_filter_reflects_user_override(client):
    target_id = _first_email_id(client)
    client.patch(f"/api/emails/{target_id}/analysis", json={"category": "review_later"})

    results = client.get("/api/emails?category=review_later").json()
    assert any(item["id"] == target_id for item in results)
    assert all(item["category"] == "review_later" for item in results)


def test_priority_filter_reflects_user_override(client):
    email_id = _first_email_id(client)
    client.patch(f"/api/emails/{email_id}/analysis", json={"priority": "high"})

    results = client.get("/api/emails?priority=high").json()
    assert any(item["id"] == email_id for item in results)
