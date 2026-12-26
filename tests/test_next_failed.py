"""Letters that could not be read or filed, in the new interface (#1862)."""

import json
import re
from pathlib import Path

import pytest

from app.config import settings
from app.models import FileProcessingStep, FileRecord, PdfPassword, UserIntegration
from app.utils.attention import DELIVERY_CAUSES, FAILURE_CAUSES
from app.views.next_failed import FILE_ACTIONS, READ_ACTIONS, SHOWN_AT_ONCE
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

ENGLISH = json.loads(Path("frontend/translations/en.json").read_text(encoding="utf-8"))
PATHS = ("/attention/failed", "/attention/delivery")
ERRORS = {
    "password": "This PDF is password-protected.",
    "damaged": "invalid_pdf_stream",
    "wrong_type": "zip_payload",
    "too_complex": "pdf_parser_limit",
    "missing_file": "No such file",
    "other": "Something odd at 0x7f",
}

pytestmark = pytest.mark.integration


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "allow_file_delete", True)
    monkeypatch.setattr("app.utils.start_page.cache_get", lambda key: None)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _unread(db, title: str, cause: str = "other", owner: str = "anna", **fields) -> int:
    letter = make_letter(db, owner, title, "sonntag" if owner != "zoe" else "other", **fields)
    db.add(FileProcessingStep(file_id=letter, step_name="check_text", status="failure", error_message=ERRORS[cause]))
    db.commit()
    return letter


def _storage(db, name: str = "Annas Dropbox") -> str:
    row = UserIntegration(
        owner_id="anna", name=name, direction="DESTINATION", integration_type="DROPBOX", is_active=True
    )
    db.add(row)
    db.commit()
    return f"upload_to_user_integration_{row.id}"


def _unfiled(db, title: str, step: str, error: str = "Connection refused", owner: str = "anna") -> int:
    letter = make_letter(db, owner, title, "sonntag")
    db.add(FileProcessingStep(file_id=letter, step_name=step, status="failure", error_message=error))
    db.commit()
    return letter


def _open(client, path: str = PATHS[0], user: str = "anna", **options) -> str:
    with signed_in(client, user, **options):
        answer = client.get(path)
    assert answer.status_code == 200
    return " ".join(answer.text.split())


def _state(db, letter: int, step: str) -> str:
    db.expire_all()
    return db.query(FileProcessingStep).filter_by(file_id=letter, step_name=step).one().status


def test_every_reason_has_a_sentence_and_an_action():
    assert set(READ_ACTIONS) == set(FAILURE_CAUSES)
    assert set(FILE_ACTIONS) == set(DELIVERY_CAUSES)
    reasons = {f"read_{one}" for one in READ_ACTIONS} | {f"file_{one}" for one in FILE_ACTIONS} | {"file_gone"}
    for reason in reasons:
        assert ENGLISH[f"next.failed.{reason}"] and ENGLISH[f"next.failed.{reason}_text"]
    for action in {*READ_ACTIONS.values(), *FILE_ACTIONS.values(), "open"}:
        assert ENGLISH[f"next.failed.act_{action}"]


@pytest.mark.parametrize("path", PATHS)
def test_one_list_for_both_addresses(client, db_session, tribe, path):
    for cause in ERRORS:
        _unread(db_session, f"Letter {cause}", cause)
    place = _storage(db_session)
    _unfiled(db_session, "Not filed", place)
    _unfiled(db_session, "Locked out", place, "401 Unauthorized")
    _unfiled(db_session, "Huge", place, "file exceeds the limit")
    _unfiled(db_session, "Nowhere", "upload_to_user_integration_999", "secret name of somebody")
    html = _open(client, path)
    for text in (
        "Needs a password",
        "The file is broken",
        "Not a real PDF",
        "Too complicated to read",
        "The file is gone",
        "Reading stopped",
        "Annas Dropbox did not answer",
        "Annas Dropbox does not let DocuElevate in",
        "Too big for Annas Dropbox",
        "The storage does not exist any more",
    ):
        assert text in html, text
    assert html.count("data-letter=") == 10
    assert 'data-leave-all="skip"' not in html  # every group here has one letter
    # The raw messages stay on the classic page.
    assert "0x7f" not in html and "Connection refused" not in html and "secret name" not in html


def test_a_storage_that_is_not_used_any_more_offers_one_answer_for_all(client, db_session, tribe, monkeypatch):
    for name in ("First", "Second"):
        _unfiled(db_session, name, "upload_to_nextcloud", "503")
    assert "Try all 2" in _open(client)
    monkeypatch.setattr("app.config.settings.strict_user_destination_routing", True)
    html = _open(client)
    assert "The storage does not exist any more" in html
    assert "Leave all 2 as they are" in html and 'data-do="file"' not in html and "data-all=" not in html


@pytest.mark.parametrize("path", PATHS)
def test_ways_back(client, db_session, tribe, path):
    _unread(db_session, "Letter")
    assert "next/failed.js" in _open(client, path)
    assert "next/failed.js" not in _open(client, path + "?ui=classic")
    assert "next/failed.js" not in _open(client, path, interface="classic")


def test_only_your_own_letters(client, db_session, tribe):
    _unread(db_session, "Letter of Ben", owner="ben", is_private=True)
    _unread(db_session, "Letter of Zoe", owner="zoe")
    html = _open(client)
    assert "Letter of" not in html
    assert "Everything worked" in html


def test_reached_from_the_start_page(client, db_session, tribe):
    _unread(db_session, "Letter")
    assert 'href="/attention/failed"' in _open(client, "/")


def test_without_ai_the_letter_is_the_way_on(client, db_session, tribe):
    letter = _unread(db_session, "Quiet letter")
    db_session.query(FileRecord).filter_by(id=letter).update({"ai_source_locked": True})
    db_session.commit()
    html = _open(client)
    assert 'data-do="read"' not in html
    assert f'class="outline" href="/files/{letter}"' in html


def test_no_trash_when_deleting_is_off(client, db_session, tribe, monkeypatch):
    monkeypatch.setattr(settings, "allow_file_delete", False)
    _unread(db_session, "Letter")
    assert 'data-leave="trash"' not in _open(client)


def test_long_groups_start_short(client, db_session, tribe):
    for number in range(SHOWN_AT_ONCE + 2):
        _unread(db_session, f"Letter {number}")
    html = _open(client)
    assert html.count("data-later hidden") == 2
    assert f"Show all {SHOWN_AT_ONCE + 2}" in html


def test_trying_again_and_leaving_in_the_browser(client, db_session, tribe, browser, monkeypatch):
    started = []
    monkeypatch.setattr(
        "app.api.files._queue_upload_retry",
        lambda record, destination, *args, **kwargs: (
            started.append(record.id) or {"task_id": "t", "file_id": record.id, "subtask_name": destination}
        ),
    )
    place = _storage(db_session)
    first, second, third = (_unfiled(db_session, name, place) for name in ("Alpha", "Beta", "Gamma"))
    broken = _unread(db_session, "Broken", "damaged")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(address + PATHS[0])
        line = page.locator("[data-letter]")

        page.get_by_role("button", name="Try again: Alpha").click()
        page.get_by_text("Alpha is on its way.").wait_for()
        assert started == [first]
        assert not line.filter(has_text="Alpha").is_visible()

        # Leaving a letter can be taken back, and nothing was sent until then.
        page.get_by_role("button", name="Do not file Beta there").click()
        assert not line.filter(has_text="Beta").is_visible()
        page.get_by_role("button", name="Undo").click()
        assert line.filter(has_text="Beta").is_visible()
        assert _state(db_session, second, place) == "failure"

        page.get_by_role("button", name="Do not file Beta there").click()
        page.get_by_role("button", name="Do not file Gamma there").click()
        page.get_by_role("button", name="Move Broken to the trash").click()
        assert page.get_by_text("Everything worked").is_visible()
        page.locator("header a[href='/']").first.click()
        page.wait_for_url(address + "/")
        page.wait_for_load_state("networkidle")
    # Only now: the page after this one still loads, and its requests use the same database session as this test.
    with signed_in(client, "anna"):
        assert {_state(db_session, one, place) for one in (second, third)} == {"skipped"}
        # The trash keeps the letter, so this is not the end either.
        assert "Broken" in client.get("/api/trash").text
        assert broken


def test_all_again_says_what_did_not_start(client, db_session, tribe, browser, monkeypatch):
    first, second = _unread(db_session, "Alpha"), _unread(db_session, "Beta")
    sent = []
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.route(
            "**/api/files/bulk-reprocess",
            lambda route: (
                sent.append(route.request.post_data_json),
                route.fulfill(json={"processed_files": [{"file_id": first}]}),
            ),
        )
        page.goto(address + PATHS[0])
        page.get_by_role("button", name="Try all 2 again").click()
        page.get_by_text("1 could not be started.").wait_for()
        assert sent == [{"file_ids": [second, first], "step_up": False}]
        assert page.locator("[data-letter]:visible").count() == 1


def test_leaving_a_whole_group_in_the_browser(client, db_session, tribe, browser):
    """One tap leaves all letters of the group; it can be taken back until the page is left."""
    place = "upload_to_user_integration_999"
    letters = [_unfiled(db_session, name, place) for name in ("Alpha", "Beta", "Gamma")]
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(address + PATHS[1])
        page.get_by_role("button", name="Leave all 3 as they are").click()
        page.get_by_text("3 stay in DocuElevate only.").wait_for()
        assert page.get_by_text("Everything worked").is_visible()
        page.get_by_role("button", name="Undo").click()
        assert page.locator("[data-letter]:visible").count() == 3
        assert {_state(db_session, one, place) for one in letters} == {"failure"}
        page.get_by_role("button", name="Leave all 3 as they are").click()
        page.locator("header a[href='/']").first.click()
        page.wait_for_url(address + "/")
        page.wait_for_load_state("networkidle")
    assert {_state(db_session, one, place) for one in letters} == {"skipped"}


def test_password_for_several(client, db_session, tribe, browser):
    first, second = _unread(db_session, "Alpha", "password"), _unread(db_session, "Beta", "password")
    db_session.add(PdfPassword(owner_id="anna", label="Bank", password_encrypted="enc:x"))
    db_session.commit()
    sent = []

    def answer(route):
        body = route.request.post_data_json
        sent.append(body)
        right = body.get("password") == "right"
        ids = body["file_ids"]
        route.fulfill(json={"unlocked": ids if right else [], "wrong_password": [] if right else ids, "errors": []})

    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.route("**/api/files/unlock-batch", answer)
        page.goto(address + PATHS[0])
        page.get_by_role("button", name="Enter password: Alpha").click()
        page.get_by_role("button", name="Try my saved passwords").click()
        page.get_by_text("None of your saved passwords works.").wait_for()
        page.locator('[name="password"]').fill("wrong")
        page.get_by_role("button", name="Unlock").click()
        page.get_by_text("This password is incorrect.").wait_for()
        assert page.locator('[name="password"]').input_value() == ""
        page.get_by_text("Also try it on the others (1)").click()
        page.locator('[name="password"]').fill("right")
        page.get_by_role("button", name="Unlock").click()
        page.get_by_text("Everything worked").wait_for()
    assert sent == [
        {"try_saved": True, "file_ids": [first]},
        {"password": "wrong", "file_ids": [first]},
        {"password": "right", "file_ids": [first, second]},
    ]


def test_other_ways_for_a_letter_that_is_too_big(client, db_session, tribe, browser):
    place = _storage(db_session)
    letter = _unfiled(db_session, "Huge", place, "file exceeds the limit")
    sent = []
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.route("**/delivery-options?*", lambda route: route.fulfill(json={"modes": ["shrink", "link"]}))
        page.route(
            f"**/api/files/{letter}/redeliver",
            lambda route: (sent.append(route.request.post_data_json), route.fulfill(json={"task_id": "t"})),
        )
        page.goto(address + PATHS[1])
        page.get_by_role("button", name="Send it differently: Huge").click()
        page.get_by_role("button", name="Only a link to it").wait_for()
        assert not page.get_by_role("button", name="In several parts").is_visible()
        page.get_by_role("button", name="As a smaller copy").click()
        page.get_by_text("Huge is on its way.").wait_for()
    assert sent == [{"destination": place, "mode": "shrink"}]


@pytest.mark.parametrize("width", [360, 390, 768, 1280])
def test_fits_and_can_be_hit(client, db_session, tribe, browser, width):
    long = "Donaudampfschifffahrtsgesellschaftskapitänsrente of the year and a half"
    place = _storage(db_session, "Donaudampfschifffahrtsgesellschaftsspeicher")
    for cause in ERRORS:
        _unread(db_session, f"{long} {cause}", cause)
    for number, error in enumerate(("401", "timeout", "exceeds", "odd")):
        _unfiled(db_session, f"{long} {number}", place, error)
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": width, "height": 800}).new_page()
        page.goto(address + PATHS[0])
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        small = page.locator("main a, main button").evaluate_all(
            """all => all.filter((one) => one.offsetParent).map((one) => [one.outerHTML.slice(0, 90),
                one.getBoundingClientRect()]).filter(([, box]) => box.height < 43.5 || box.width < 43.5)
                .map(([html]) => html)"""
        )
        assert small == []


def test_titles_are_text(client, db_session, tribe):
    _unread(db_session, "<img src=x onerror=alert(1)>")
    assert not re.search(r"<img src=x", _open(client))
