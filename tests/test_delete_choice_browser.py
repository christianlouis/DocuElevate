"""Every place that deletes a document asks: everywhere, or only in DocuElevate? In a real browser."""

from contextlib import ExitStack
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import FileProcessingStep, FileRecord, TrashedCopy, UserIntegration
from app.utils.trash import with_trashed
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


@pytest.fixture
def letters(client, db_session, monkeypatch):
    """Two letters of Anna; the first one lies in her Dropbox and went out by mail."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    for name in ("multi_user_enabled", "auth_enabled", "allow_file_delete"):
        monkeypatch.setattr(settings, name, True)
    monkeypatch.setattr("app.utils.meilisearch_client.delete_document", lambda file_id: True)
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")
    ids = [make_letter(db_session, "anna", title, "sonntag") for title in ("Power bill", "School")]
    for kind, name in (("DROPBOX", "My <b>Dropbox</b>"), ("EMAIL", "My mail")):
        place = UserIntegration(owner_id="anna", direction="DESTINATION", integration_type=kind, name=name, config="{}")
        db_session.add(place)
        db_session.flush()
        step = f"upload_to_user_integration_{place.id}"
        db_session.add(FileProcessingStep(file_id=ids[0], step_name=step, status="success"))
    db_session.commit()
    with patch("app.tasks.trashed_copies.settle_trashed_copies.apply_async"):
        yield ids


@pytest.fixture
def visit(client, browser, letters):
    """Open a page as Anna."""
    with ExitStack() as stack:

        def go(path, interface="classic", **options):
            stack.enter_context(signed_in(client, "anna", interface=interface))
            address = stack.enter_context(live_app(client))
            context = browser.new_context(**options)
            stack.callback(context.close)
            page = context.new_page()
            page.problems = []
            page.on("pageerror", lambda error: page.problems.append(str(error)))
            page.goto(address + path)
            return page

        yield go


def _state(db, file_id: int) -> tuple[bool, int]:
    db.expire_all()
    record = with_trashed(db.query(FileRecord)).filter(FileRecord.id == file_id).one()
    return record.deleted_at is not None, db.query(TrashedCopy).filter_by(file_id=file_id).count()


def _choose(page, name: str, path: str) -> None:
    with page.expect_response(lambda response: path in response.url) as answer:
        page.locator("#delete-dialog").get_by_role("button", name=name).click()
    assert answer.value.ok


@pytest.mark.parametrize(("name", "copies"), [("Delete everywhere", 1), ("Delete only in DocuElevate", 0)])
def test_one_document_in_the_list(visit, letters, db_session, name, copies):
    page = visit("/files")
    page.wait_for_load_state("networkidle")  # the list shares the database connection of the test
    page.evaluate(f"void showDeleteModal({letters[0]})")
    dialog = page.locator("#delete-dialog")
    dialog.get_by_role("button", name="Delete everywhere").wait_for()
    text = dialog.inner_text()
    assert "Delete this document?" in text and "In DocuElevate and in My <b>Dropbox</b>." in text
    assert "DocuElevate cannot delete copies in My mail, they stay there." in text
    assert not dialog.get_by_role("button", name="Delete", exact=True).is_visible()
    page.keyboard.press("Escape")
    assert _state(db_session, letters[0]) == (False, 0)
    page.evaluate(f"void showDeleteModal({letters[0]})")
    _choose(page, name, "?copies=")
    page.locator("#trash-undo-button").wait_for()
    assert _state(db_session, letters[0]) == (True, copies) and page.problems == []


def test_asking_again_right_after_closing(visit, letters):
    page = visit("/files")
    page.evaluate(
        """async id => {
            void showDeleteModal(id);
            document.getElementById('delete-dialog').close();
            void showDeleteModal(id);  // the close event of the first question is still to come
            await new Promise(resolve => setTimeout(resolve, 200));
        }""",
        letters[0],
    )
    page.locator("#delete-dialog").get_by_role("button", name="Delete everywhere").wait_for(timeout=5000)


def test_without_copies_there_is_one_button(visit, letters, db_session):
    page = visit("/files")
    page.evaluate(f"void showDeleteModal({letters[1]})")
    dialog = page.locator("#delete-dialog")
    dialog.get_by_role("button", name="Delete", exact=True).wait_for()
    assert not dialog.get_by_role("button", name="Delete everywhere").is_visible()
    dialog.get_by_role("button", name="Cancel").click()
    assert not dialog.is_visible() and _state(db_session, letters[1]) == (False, 0)
    page.route("**/api/files/copies", lambda route: route.abort())
    page.evaluate(f"void showDeleteModal({letters[0]})")
    page.get_by_text("could not check whether there are copies").wait_for()
    _choose(page, "Delete", "?copies=false")
    assert _state(db_session, letters[0]) == (True, 0)


def test_several_documents_in_the_list(visit, letters, db_session):
    page = visit("/files")
    page.evaluate("ids => { window.getSelectedFileIds = () => ids; bulkDelete(); }", letters)
    page.get_by_role("heading", name="Delete 2 documents?").wait_for()
    _choose(page, "Delete everywhere", "bulk-delete?copies=true")
    page.locator("#trash-undo-button").wait_for()
    assert [_state(db_session, one) for one in letters] == [(True, 1), (True, 0)] and page.problems == []


def test_search_results(visit, letters, db_session):
    page = visit("/search")
    page.evaluate("ids => { window.requireBulkSelection = () => ids; bulkDeleteSearchResults(); }", letters)
    _choose(page, "Delete everywhere", "bulk-delete?copies=true")
    assert [_state(db_session, one)[0] for one in letters] == [True, True]


@pytest.mark.parametrize("size", [(1280, 800), (390, 800)])
def test_the_page_of_a_letter(visit, letters, db_session, size):
    page = visit(f"/files/{letters[0]}", "next", viewport={"width": size[0], "height": size[1]})
    remove = page.locator("[data-remove]")
    remove.click()
    page.locator("#delete-dialog").get_by_role("button", name="Delete everywhere").click()
    page.get_by_text("its copies are deleted too").wait_for()
    assert _state(db_session, letters[0]) == (False, 0)
    page.locator("#notice button").click()
    page.get_by_text("Taken back").wait_for()
    remove.click()
    page.locator("#delete-dialog").get_by_role("button", name="Delete everywhere").click()
    page.get_by_text("its copies are deleted too").wait_for()
    page.locator("#letter-back").click()  # leaving is an answer to "do you want to take it back?"
    page.wait_for_url("**/files")
    assert _state(db_session, letters[0]) == (True, 1) and page.problems == []


@pytest.mark.security
def test_only_the_owner_can_delete_on_the_page_of_a_letter(client, letters):
    with signed_in(client, "anna"):
        assert "data-remove" in client.get(f"/files/{letters[0]}").text
    with signed_in(client, "ben"):
        assert "data-remove" not in client.get(f"/files/{letters[0]}").text


def test_the_trash_says_what_happened_to_the_copies(visit, letters, db_session, client):
    with signed_in(client, "anna"):
        client.delete(f"/api/files/{letters[0]}?copies=true")
    row = db_session.query(TrashedCopy).one()
    page = visit("/trash")
    page.get_by_text("My <b>Dropbox</b>: the copy is being deleted").wait_for()
    assert page.get_by_role("button", name="Delete now").is_disabled()
    row.state = "failed"
    db_session.commit()
    page.reload()
    page.get_by_text("the copy could not be deleted").wait_for()
    page.get_by_role("button", name="Delete in My <b>Dropbox</b> too").click()
    page.get_by_text("The copies are being deleted. That can take a moment.").wait_for()
    row.state, row.reason = "kept", "changed"
    db_session.commit()
    page.reload()
    page.get_by_text("the copy stays, because the file there was changed").wait_for()
    page.get_by_role("button", name="Restore").click()
    page.get_by_text("Deleted copies are being put back.").wait_for()
    assert page.problems == []
