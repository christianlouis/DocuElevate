"""The start page shows a signed-in user what to do next, from their own data only (#1410)."""

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.config import settings
from app.models import (
    DocumentReviewItem,
    FileProcessingStep,
    FileRecord,
    UserIntegration,
    UserProfile,
)
from app.utils.tribe_scope import ensure_document_scope

ALICE = {"preferred_username": "alice", "is_admin": False}
BOB = {"preferred_username": "bob", "is_admin": False}


@pytest.fixture(autouse=True)
def _isolate_home_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test has its own database, even when CI shares a single Redis instance."""
    monkeypatch.setattr("app.utils.cache._KEY_PREFIX", f"test:home:{uuid4()}:")


def _add_file(db_session, owner: str, title: str, steps: dict[str, str] | None = None) -> FileRecord:
    """Create a document for *owner* with the given ``step_name -> status`` records."""
    tenant_id, tribe_id = ensure_document_scope(db_session, owner)
    record = FileRecord(
        filehash=f"{owner}-{title}",
        original_filename=f"{title}.pdf",
        document_title=title,
        local_filename=f"/tmp/{owner}-{title}.pdf",
        file_size=1,
        owner_id=owner,
        tenant_id=tenant_id,
        tribe_id=tribe_id,
        is_private=False,
    )
    db_session.add(record)
    db_session.flush()
    for step_name, status in (steps or {}).items():
        db_session.add(FileProcessingStep(file_id=record.id, step_name=step_name, status=status))
    db_session.commit()
    return record


def _add_destination(db_session, owner: str, name: str, paused_reason: str | None = None) -> UserIntegration:
    integration = UserIntegration(
        owner_id=owner,
        direction="DESTINATION",
        integration_type="DROPBOX",
        name=name,
        paused_at=datetime.now(timezone.utc) if paused_reason else None,
        paused_reason=paused_reason,
    )
    db_session.add(integration)
    db_session.commit()
    return integration


@contextmanager
def _signed_in(user: dict, stripe_key: str | None = None):
    """Make *user* the signed-in account of a multi-user instance."""
    owner = user["preferred_username"]
    with (
        patch.object(settings, "multi_user_enabled", True),
        patch.object(settings, "stripe_secret_key", stripe_key),
        patch("app.views.general.get_provider_status", return_value={}),
        patch("app.views.general.validate_storage_configs", return_value={}),
        patch("app.utils.settings_service.get_setting_from_db", return_value="1"),
        patch("app.auth.get_current_user", return_value=user),
        patch("app.utils.user_scope.get_current_owner_id", return_value=owner),
        patch("app.views.general.get_current_owner_id", return_value=owner),
    ):
        yield


def _home(client, user: dict, stripe_key: str | None = None) -> str:
    with _signed_in(user, stripe_key):
        response = client.get("/", follow_redirects=False)
    assert response.status_code == 200
    return response.text


@pytest.mark.integration
def test_fresh_account_sees_the_checklist(client, db_session):
    html = _home(client, ALICE)

    assert 'id="start-checklist"' in html
    assert "Connect a source" in html
    assert "Connect a destination" in html
    assert "Upload your first document" in html
    assert "Look at the result" in html
    assert "0 of 4 steps done" in html
    assert "No documents yet" in html
    assert "Nothing is waiting for you." in html
    assert 'id="start-recent"' not in html


@pytest.mark.integration
def test_account_with_documents_sees_only_its_own(client, db_session):
    archive = _add_destination(db_session, "alice", "Family archive")
    _add_file(
        db_session,
        "alice",
        "Alice invoice",
        {"send_to_all_destinations": "success", f"upload_to_user_integration_{archive.id}": "success"},
    )
    _add_file(db_session, "alice", "Alice broken scan", {"extract_text": "failure"})
    bob_archive = _add_destination(db_session, "bob", "Bob secret vault", paused_reason="auth")
    _add_file(
        db_session,
        "bob",
        "Bob payslip",
        {"send_to_all_destinations": "success", f"upload_to_user_integration_{bob_archive.id}": "success"},
    )
    _add_file(db_session, "bob", "Bob broken scan", {"extract_text": "failure"})
    _add_file(db_session, "bob", "Bob second failure", {"extract_text": "failure"})

    html = _home(client, ALICE)

    assert 'id="start-recent"' in html
    assert "Alice invoice" in html
    assert "Alice broken scan" in html
    assert "Filed in: Family archive" in html
    assert "Bob payslip" not in html
    assert "Bob broken scan" not in html
    assert "Bob secret vault" not in html
    # Alice has one failed document, Bob's two failures and his paused destination are not hers.
    assert "Documents that failed" in html
    assert "Destinations to reconnect" not in html
    assert "Nothing is waiting for you." not in html


@pytest.mark.unit
def test_attention_counts_are_owner_scoped(db_session):
    from unittest.mock import MagicMock

    from app.utils.start_page import build_start_page

    mine = _add_file(db_session, "alice", "Mine", {"extract_text": "failure"})
    _add_file(db_session, "alice", "Undelivered", {"send_to_all_destinations": "success", "upload_to_s3": "failure"})
    theirs = _add_file(db_session, "bob", "Theirs", {"extract_text": "failure"})
    _add_destination(db_session, "alice", "My Dropbox", paused_reason="auth")
    _add_destination(db_session, "bob", "His Dropbox", paused_reason="quota")
    db_session.add(DocumentReviewItem(file_id=mine.id, reason="low", confidence_score=40, status="pending"))
    db_session.add(DocumentReviewItem(file_id=theirs.id, reason="low", confidence_score=30, status="pending"))
    db_session.commit()

    with _signed_in(ALICE):
        data = build_start_page(db_session, MagicMock(), "alice", None, document_count=2)

    attention = data["attention"]
    assert attention["failed"] == 1
    assert attention["delivery_incomplete"] == 1
    assert attention["review_count"] == 1
    assert [item["name"] for item in attention["review_items"]] == ["Mine"]
    assert [dest["name"] for dest in attention["paused_destinations"]] == ["My Dropbox"]
    assert attention["paused_destinations"][0]["reason"] == "auth"
    assert attention["total"] == 4
    assert {doc["name"] for doc in data["recent"]} == {"Mine", "Undelivered"}
    statuses = {doc["name"]: doc["status"] for doc in data["recent"]}
    assert statuses == {"Mine": "failed", "Undelivered": "delivery_incomplete"}


@pytest.mark.integration
def test_non_admin_sees_no_instance_wide_number(client, db_session):
    _add_file(db_session, "alice", "Alice invoice")
    for i in range(7):
        _add_file(db_session, "bob", f"Bob document {i}")

    html = _home(client, ALICE)

    assert 'id="start-instance"' not in html
    assert "Whole instance" not in html
    assert "/admin" not in html.split("<main", 1)[-1].split("</main>", 1)[0]


@pytest.mark.integration
def test_admin_gets_one_line_that_leads_to_the_admin_overview(client, db_session):
    _add_file(db_session, "alice", "Alice invoice")
    _add_file(db_session, "bob", "Bob payslip")

    html = _home(client, {"preferred_username": "alice", "is_admin": True})

    assert 'id="start-instance"' in html
    assert "Whole instance: 2 documents, 2 accounts." in html
    assert "Bob payslip" not in html


@pytest.mark.integration
def test_upgrade_hint_only_when_billing_is_configured(client, db_session):
    _add_file(db_session, "alice", "Alice invoice")

    without_billing = _home(client, ALICE)
    assert 'id="start-plan"' not in without_billing
    assert 'id="start-upgrade"' not in without_billing
    assert "/pricing" not in without_billing.split("<main", 1)[-1].split("</main>", 1)[0]

    with_billing = _home(client, ALICE, stripe_key="sk_test_placeholder")
    assert 'id="start-plan"' in with_billing
    assert 'id="start-upgrade"' in with_billing


@pytest.mark.integration
def test_checklist_disappears_when_dismissed_or_complete(client, db_session):
    with _signed_in(ALICE):
        response = client.post("/api/onboarding/start-checklist", json={"action": "dismiss"})
    assert response.status_code == 200
    assert response.json()["dismissed"] is True
    profile = db_session.query(UserProfile).filter(UserProfile.user_id == "alice").one()
    assert json.loads(profile.onboarding_journey_state)["start_checklist"]["dismissed"] is True
    assert 'id="start-checklist"' not in _home(client, ALICE)

    # Bob did every step: the checklist is gone without dismissing it.
    db_session.add(UserIntegration(owner_id="bob", direction="SOURCE", integration_type="IMAP", name="Mail"))
    _add_destination(db_session, "bob", "Archive")
    _add_file(db_session, "bob", "Bob payslip")
    assert "3 of 4 steps done" in _home(client, BOB)
    with _signed_in(BOB):
        assert client.post("/api/onboarding/start-checklist", json={"action": "result_viewed"}).status_code == 200
    assert 'id="start-checklist"' not in _home(client, BOB)


@pytest.mark.integration
def test_checklist_state_rejects_unknown_actions(client, db_session):
    with _signed_in(ALICE):
        response = client.post("/api/onboarding/start-checklist", json={"action": "reset"})
    assert response.status_code == 422


@pytest.mark.integration
def test_load_error_is_not_shown_as_nothing_waiting(client, db_session):
    """A failed read must show an error with a retry link, not success and zero counts."""
    with patch("app.utils.start_page.build_start_page", side_effect=RuntimeError("db down")):
        html = _home(client, ALICE)

    assert "We could not load your tasks." in html
    assert "Try again" in html
    assert "Nothing is waiting for you." not in html
    assert "No documents yet" not in html
    assert "Recent documents could not be loaded." in html
    assert "–" in html
