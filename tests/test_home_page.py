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


def _cards(html: str) -> list[str]:
    """Return the keys of the task cards on the start page, in order."""
    import re

    return re.findall(r'id="start-task-([a-z]+)"', html)


def _main(html: str) -> str:
    return html.split("<main", 1)[-1].split("</main>", 1)[0]


def _tribe(db_session, tribe_id: str, name: str, admin: str, inbox: int = 0) -> None:
    """Create a shared Tribe administered by *admin* with *inbox* documents waiting for assignment."""
    from app.models import Tenant, Tribe, TribeMembership

    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add(Tribe(id=tribe_id, tenant_id="default", name=name))
    db_session.flush()
    db_session.add(TribeMembership(tenant_id="default", tribe_id=tribe_id, user_id=admin, role="admin"))
    for i in range(inbox):
        db_session.add(
            FileRecord(
                filehash=f"inbox-{tribe_id}-{i}",
                original_filename="scan.pdf",
                local_filename="scan.pdf",
                file_size=1,
                owner_id=admin,
                tenant_id="default",
                tribe_id=tribe_id,
                tribe_intake=True,
                assignment_pending=True,
                is_private=True,
            )
        )
    db_session.commit()


@pytest.mark.integration
def test_fresh_account_sees_greeting_and_task_cards(client, db_session):
    html = _home(client, {**ALICE, "name": "Alice Example"})

    assert "Hello Alice, what do you want to do today?" in html
    # Nothing waits, no Tribe, no admin: only the cards that are always useful plus setup.
    cards = _cards(html)
    assert cards[:2] == ["scan", "upload"]
    assert "setup" in cards
    assert "review" not in cards and "tribe" not in cards and "admin" not in cards
    assert 'href="/account/separator-sheets"' in html
    assert 'href="/setup/scanner"' in html
    # The setup card leads to the first open step.
    assert "Next step: Connect a source" in html


@pytest.mark.integration
def test_greeting_without_a_usable_name(client, db_session):
    html = _home(client, {"preferred_username": "alice@example.com", "is_admin": False})
    assert "What do you want to do today?" in html
    assert "alice@example.com, what" not in html


@pytest.mark.integration
def test_start_page_has_no_widgets_only_actions(client, db_session):
    """Numbers, recent documents and the plan block are gone; every card is a link or a form."""
    _add_file(db_session, "alice", "Alice invoice")
    html = _main(_home(client, ALICE, stripe_key="sk_test_placeholder"))

    for gone in ('id="start-recent"', 'id="start-plan"', 'id="start-instance"', "Your numbers", "Alice invoice"):
        assert gone not in html
    import re

    for card in re.findall(r'<(article|form) id="start-task-[a-z]+"(.*?)</\1>', html, re.S):
        assert "<a href=" in card[1] or 'role="search"' in card[1]


@pytest.mark.integration
def test_review_card_only_when_something_waits(client, db_session):
    archive = _add_destination(db_session, "alice", "Family archive")
    _add_file(
        db_session,
        "alice",
        "Alice invoice",
        {"send_to_all_destinations": "success", f"upload_to_user_integration_{archive.id}": "success"},
    )
    assert "review" not in _cards(_home(client, ALICE))

    _add_file(db_session, "alice", "Alice broken scan", {"extract_text": "failure"})
    _add_destination(db_session, "bob", "Bob secret vault", paused_reason="auth")
    _add_file(db_session, "bob", "Bob broken scan", {"extract_text": "failure"})
    _add_file(db_session, "bob", "Bob second failure", {"extract_text": "failure"})
    # The counts are cached for 30 seconds (Redis in CI); a new failure arrives without an invalidation.
    from app.utils.start_page import invalidate_attention_counts

    with _signed_in(ALICE):  # the cache key includes the multi-user switch
        invalidate_attention_counts("alice")

    html = _home(client, ALICE)
    assert "review" in _cards(html)
    card = html.split('id="start-task-review"', 1)[1].split("</article>", 1)[0]
    # Alice has one failed document; Bob's failures and paused destination are not hers.
    assert 'href="/attention/failed"' in card
    assert ">1<" in card.replace(" ", "").replace("\n", "")
    assert "Bob" not in html


@pytest.mark.integration
def test_review_card_leads_to_the_longest_list(client, db_session):
    failed = _add_file(db_session, "alice", "Broken", {"extract_text": "failure"})
    for i in range(2):
        record = _add_file(db_session, "alice", f"Unsure {i}")
        db_session.add(DocumentReviewItem(file_id=record.id, reason="low", status="pending"))
    db_session.commit()
    assert failed.id
    card = _home(client, ALICE).split('id="start-task-review"', 1)[1].split("</article>", 1)[0]
    assert 'href="/attention/review"' in card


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
    assert attention["paused_count"] == 1
    assert attention["total"] == 4
    assert data["checklist"]["steps"][-1]["href"] == f"/files/{mine.id + 1}"


@pytest.mark.integration
def test_tribe_card_for_tribe_admins_with_inbox_count(client, db_session):
    _tribe(db_session, "fam", "Familie Krakau", admin="alice", inbox=3)
    _tribe(db_session, "theirs", "Bobs Tribe", admin="bob", inbox=5)

    html = _home(client, ALICE)
    assert "tribe" in _cards(html)
    card = html.split('id="start-task-tribe"', 1)[1].split("</article>", 1)[0]
    assert "Manage Tribe" in card
    assert "Familie Krakau" in card
    assert "3 documents wait for an assignment" in card
    assert 'href="/tribe/fam/inbox"' in card
    assert "Bobs Tribe" not in html

    # Carol is a member of the Tribe, not an admin: no card for her.
    from app.models import TribeMembership

    db_session.add(TribeMembership(tenant_id="default", tribe_id="fam", user_id="carol", role="member"))
    db_session.commit()
    assert "tribe" not in _cards(_home(client, {"preferred_username": "carol", "is_admin": False}))


@pytest.mark.integration
def test_tribe_card_without_inbox_and_with_several_tribes(client, db_session):
    _tribe(db_session, "fam", "Familie Krakau", admin="alice")
    card = _home(client, ALICE).split('id="start-task-tribe"', 1)[1].split("</article>", 1)[0]
    assert 'href="/tribe/fam"' in card
    assert "wait for an assignment" not in card

    _tribe(db_session, "club", "Verein", admin="alice", inbox=1)
    card = _home(client, ALICE).split('id="start-task-tribe"', 1)[1].split("</article>", 1)[0]
    assert 'href="/tribe"' in card


@pytest.mark.integration
def test_admin_card_only_for_admins(client, db_session):
    assert "admin" not in _cards(_home(client, ALICE))
    assert "/admin" not in _main(_home(client, ALICE))
    html = _home(client, {"preferred_username": "alice", "is_admin": True})
    assert _cards(html)[-1] == "admin"
    assert 'href="/admin"' in html


@pytest.mark.integration
@pytest.mark.parametrize("enabled", [True, False])
def test_find_card_with_and_without_the_search_index(client, db_session, enabled):
    """Without the index ``/search`` forwards to the documents list, which searches the database."""
    with patch.object(settings, "enable_search", enabled):
        html = _home(client, ALICE)
        assert "find" in _cards(html)
        assert 'action="/search"' in html and 'name="q"' in html
        if not enabled:
            with _signed_in(ALICE):
                response = client.get("/search?q=strom", follow_redirects=False)
            assert response.headers["location"] == "/files?search=strom"


@pytest.mark.integration
def test_tribe_page_links_to_separator_sheets(client, db_session):
    _tribe(db_session, "fam", "Familie Krakau", admin="alice")
    with _signed_in(ALICE), patch("app.views.tribe_manage.get_current_owner_id", return_value="alice"):
        response = client.get("/tribe/fam")
    assert response.status_code == 200
    assert 'id="tribe-print-sheets"' in response.text
    assert 'href="/account/separator-sheets"' in response.text


@pytest.mark.integration
def test_checklist_disappears_when_dismissed_or_complete(client, db_session):
    with _signed_in(ALICE):
        response = client.post("/api/onboarding/start-checklist", json={"action": "dismiss"})
    assert response.status_code == 200
    assert response.json()["dismissed"] is True
    profile = db_session.query(UserProfile).filter(UserProfile.user_id == "alice").one()
    assert json.loads(profile.onboarding_journey_state)["start_checklist"]["dismissed"] is True
    assert "setup" not in _cards(_home(client, ALICE))

    # Bob did every step: the card is gone without dismissing it.
    db_session.add(UserIntegration(owner_id="bob", direction="SOURCE", integration_type="IMAP", name="Mail"))
    _add_destination(db_session, "bob", "Archive")
    _add_file(db_session, "bob", "Bob payslip")
    html = _home(client, BOB)
    assert "Next step: Look at the result" in html
    assert "resultOpened()" in html
    with _signed_in(BOB):
        assert client.post("/api/onboarding/start-checklist", json={"action": "result_viewed"}).status_code == 200
    assert "setup" not in _cards(_home(client, BOB))


@pytest.mark.integration
def test_checklist_state_rejects_unknown_actions(client, db_session):
    with _signed_in(ALICE):
        response = client.post("/api/onboarding/start-checklist", json={"action": "reset"})
    assert response.status_code == 422


@pytest.mark.integration
def test_load_error_is_shown_above_the_cards(client, db_session):
    """A failed read shows an error with a retry link; the cards that need no data stay."""
    with patch("app.utils.start_page.build_start_page", side_effect=RuntimeError("db down")):
        html = _home(client, ALICE)

    assert "We could not load your tasks." in html
    assert "Try again" in html
    assert {"scan", "upload"} <= set(_cards(html))
    assert "review" not in _cards(html)
