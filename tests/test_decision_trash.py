"""A document that is not worth keeping goes to the trash right from its question."""

from datetime import datetime
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import FileProcessingStep, FileRecord, FileShare, TrashedCopy, UserIntegration
from app.utils.trash import with_trashed
from tests.test_decision_cards import _open, _review, browser, visit  # noqa: F401 - browser and visit are fixtures
from tests.test_decision_yardstick import _delivery, _due, _scan, accounts  # noqa: F401 - accounts is a fixture


def _deleted_at(db, file_id: int) -> datetime | None:
    db.expire_all()
    return with_trashed(db.query(FileRecord)).filter(FileRecord.id == file_id).one().deleted_at


def test_the_document_goes_to_the_trash_when_nobody_takes_it_back(visit, db_session):  # noqa: F811
    file_id = _review(db_session, "Test PDF").file_id
    page = visit()
    button = page.get_by_role("button", name="Delete document")
    button.click()
    assert page.locator(".decision-choice").inner_text() == "Your choice: Delete document"
    page.locator(".decision [data-undo]").click()
    page.clock.run_for(15000)
    assert button.is_visible() and _deleted_at(db_session, file_id) is None
    button.click()
    page.mouse.move(0, 0)
    with page.expect_response(f"**/api/files/{file_id}?*"):
        page.clock.run_for(15000)
    page.get_by_text("It is in the trash now.").wait_for()
    assert _deleted_at(db_session, file_id) is not None


def _filed(db, file_id: int, name: str, kind: str = "NOTION", status: str = "success", owner: str = "anna") -> None:
    place = UserIntegration(owner_id=owner, direction="DESTINATION", integration_type=kind, name=name, config="{}")
    db.add(place)
    db.flush()
    step = f"upload_to_user_integration_{place.id}"
    db.add(FileProcessingStep(file_id=file_id, step_name=step, status=status))
    db.commit()


def test_the_card_says_what_happens_to_the_copies(client, db_session):
    item = _review(db_session)
    html = _open(client)
    assert "Delete document" in html and "Delete everywhere" not in html and "for 30 days" in html
    _filed(db_session, item.file_id, "Broken place", status="failure")
    _filed(db_session, item.file_id, "My mail", kind="EMAIL")
    html = _open(client)
    assert "Delete everywhere" not in html and "Broken place" not in html
    assert "DocuElevate cannot delete copies in My mail, they stay there." in html
    _filed(db_session, item.file_id, "My Notion")
    html = _open(client)
    assert "Delete document" not in html
    assert "In DocuElevate and in My Notion." in html and "Copies in My Notion stay there." in html
    _filed(db_session, item.file_id, "Notion of Ben", owner="ben")
    html = _open(client)
    assert "Other people keep the copies they received." in html and "Notion of Ben" not in html


@pytest.mark.parametrize(
    ("button", "said", "rows"),
    [
        ("Delete everywhere", "and the copies in My Notion are being deleted", 1),
        ("Delete only in DocuElevate", "It is in the trash now.", 0),
    ],
)
def test_the_choice_on_the_card_is_carried_out(visit, db_session, button, said, rows):  # noqa: F811
    file_id = _review(db_session, "Test PDF").file_id
    _filed(db_session, file_id, "My Notion")
    page = visit()
    with patch("app.tasks.trashed_copies.settle_trashed_copies.apply_async") as queued:
        page.get_by_role("button", name=button).click()
        page.mouse.move(0, 0)
        with page.expect_response(f"**/api/files/{file_id}?*"):
            page.clock.run_for(15000)
        page.get_by_text(said).wait_for()
    assert _deleted_at(db_session, file_id) is not None
    assert db_session.query(TrashedCopy).count() == rows == queued.call_count


@pytest.mark.parametrize(
    "make",
    [_review, _due, lambda db: _delivery(db, "Timed out"), lambda db: _scan(db, {"start_page": 0, "end_page": 1})],
)
def test_every_question_about_one_document_offers_it(client, db_session, make):
    make(db_session)
    assert "Delete document" in _open(client)


@pytest.mark.security
def test_only_who_may_delete_it_is_offered_to(client, db_session, monkeypatch):
    item = _review(db_session)
    record = db_session.get(FileRecord, item.file_id)
    record.legal_hold = True
    db_session.commit()
    assert "Delete document" not in _open(client)
    record.legal_hold = False
    db_session.commit()
    monkeypatch.setattr(settings, "allow_file_delete", False)
    assert "Delete document" not in _open(client)
    monkeypatch.setattr(settings, "allow_file_delete", True)
    assert "Delete document" in _open(client)
    record.owner_id = "ben"
    db_session.add(FileShare(file_id=record.id, owner_id="ben", shared_with_user_id="anna", role="editor"))
    db_session.commit()
    html = _open(client)
    assert "data-item=" in html and "Delete document" not in html


def test_many_storages_are_named_once(client, db_session):
    item = _review(db_session)
    names = [f"Archive {number}" for number in range(1, 5)]
    for name in names:
        _filed(db_session, item.file_id, name)
    html = _open(client)
    assert "at all 4 storage locations." in html and "copies at the 4 storage locations stay there." in html
    # Once in the text; the message after the choice is in the button itself.
    assert html.count(f"Storage locations: {', '.join(names)}.") == 1
