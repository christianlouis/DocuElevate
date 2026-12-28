"""A document that is not worth keeping goes to the trash right from its question."""

from datetime import datetime

import pytest

from app.config import settings
from app.models import FileProcessingStep, FileRecord, FileShare, UserIntegration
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
    with page.expect_response(f"**/api/files/{file_id}"):
        page.clock.run_for(15000)
    page.get_by_text("It is in the trash now.").wait_for()
    assert _deleted_at(db_session, file_id) is not None


def test_the_card_says_which_copies_stay(client, db_session):
    item = _review(db_session)
    assert "stay there" not in _open(client) and "for 30 days" in _open(client)
    for name, status in (("My Notion", "success"), ("Broken place", "failure")):
        place = UserIntegration(
            owner_id="anna", direction="DESTINATION", integration_type="NOTION", name=name, config="{}"
        )
        db_session.add(place)
        db_session.flush()
        step = f"upload_to_user_integration_{place.id}"
        db_session.add(FileProcessingStep(file_id=item.file_id, step_name=step, status=status))
    db_session.commit()
    assert "Copies that already lie in My Notion stay there." in _open(client)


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
