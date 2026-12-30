"""Consent, preview and undo in a real browser against the real API (#1146)."""

import json
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import FileRecord, RecipientProfile, TribeSettings, UserIntegration
from tests.browser import launch_browser
from tests.test_tribe_routing import LETTER, TRIBE, _destination, _file, act_as, tribe  # noqa: F401 - fixtures

HOST = "https://app.test"


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


@pytest.fixture
def open_page(browser, client: TestClient):
    """Open a page whose requests are answered by the application itself."""
    contexts = []

    def serve(route):
        request = route.request
        parts = urlsplit(request.url)
        if f"{parts.scheme}://{parts.netloc}" != HOST:
            route.abort()
            return
        headers = {k: v for k, v in request.headers.items() if k in ("content-type", "x-csrf-token", "accept")}
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        answer = client.request(request.method, path, content=request.post_data_buffer, headers=headers)
        route.fulfill(
            status=answer.status_code,
            body=answer.content,
            headers={"content-type": answer.headers.get("content-type", "text/plain")},
        )

    def open_(path: str):
        context = browser.new_context(service_workers="block")
        contexts.append(context)
        page = context.new_page()
        page.on("dialog", lambda dialog: dialog.accept())
        page.route("**/*", serve)
        page.goto(HOST + path)
        return page

    yield open_
    for context in contexts:
        context.close()


@pytest.mark.integration
def test_try_save_and_undo(open_page, tribe: Session, act_as):  # noqa: F811
    act_as("paula")
    letter = _file(tribe, ocr_text=LETTER.format(name="Frau Julia Krakau"))
    page = open_page(f"/tribe/{TRIBE}/carveout")
    page.locator("input[x-model='draft.label']").fill("Julia")
    page.locator("select[x-model='draft.user_id'] option[value='julia']").wait_for(state="attached")
    page.locator("select[x-model='draft.user_id']").select_option("julia")
    page.locator("textarea").first.fill("Julia Krakau")
    page.locator("button", has_text="Try it first").click()
    preview = page.locator("text=1 of 1 waiting documents would be recognised differently")
    preview.wait_for()
    assert tribe.query(RecipientProfile).count() == 0
    page.locator("button[type=submit]", has_text="Save").click()
    page.locator("li p", has_text="Julia Krakau").wait_for()
    assert page.locator("text=Deliver copies").count() == 0  # the carve-out belongs to the admins

    page = open_page(f"/tribe/{TRIBE}/history")
    page.locator("button", has_text="Undo").click()
    page.locator("text=The change was undone.").wait_for()
    tribe.expire_all()
    assert tribe.query(RecipientProfile).count() == 0
    assert tribe.get(FileRecord, letter.id).owner_id == "christian"


@pytest.mark.integration
def test_member_takes_the_consent_back(open_page, client, tribe: Session, act_as, monkeypatch):  # noqa: F811
    from app.api.integrations import _get_owner_id
    from app.main import app

    act_as("julia")
    destination = _destination(tribe, tribe_deliveries=True)
    app.dependency_overrides[_get_owner_id] = lambda: "julia"
    try:
        page = open_page("/integrations")
        page.evaluate("document.querySelectorAll('[x-data]').length")
        page.locator("button[title*='Edit'], button:has-text('Edit')").first.click()
        box = page.locator("#tribe-deliveries")
        box.wait_for()
        assert box.is_checked()
        box.uncheck()
        with page.expect_response(lambda r: r.request.method == "PUT") as saved:
            page.locator("form button[type=submit]:visible").last.click()
        assert saved.value.status == 200
    finally:
        app.dependency_overrides.pop(_get_owner_id, None)
    tribe.expire_all()
    assert json.loads(tribe.get(UserIntegration, destination.id).config)["tribe_deliveries"] is False


@pytest.mark.integration
def test_admin_stops_copies_for_the_owner(open_page, tribe: Session, act_as):  # noqa: F811
    act_as("christian")
    page = open_page(f"/tribe/{TRIBE}")
    box = page.locator("#file-owner-copies")
    page.locator("#members li").first.wait_for()
    assert box.is_checked()  # on unless the Tribe decides otherwise
    box.uncheck()
    with page.expect_response(lambda r: r.request.method == "PUT") as saved:
        page.locator("#delivery button[type=submit]").click()
    assert saved.value.json()["file_owner_copies"] is False
    tribe.expire_all()
    assert tribe.get(TribeSettings, TRIBE).file_owner_copies is False
    page = open_page(f"/tribe/{TRIBE}")
    page.wait_for_function("document.querySelector('#file-owner-copies').checked === false")
