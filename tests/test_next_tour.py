"""The short tour of the new interface for people who were invited into a Tribe."""

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import settings
from app.main import app
from app.models import UserProfile
from app.utils.tour import is_waiting, mark_seen
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in

GERMAN = json.loads(Path("frontend/translations/de.json").read_text(encoding="utf-8"))
STEPS = ["post", "find", "add", "tribe", "account"]
ADMIN, GUEST, OTHER = "anna", "mia", "ben"


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


@pytest.fixture(autouse=True)
def tribe(db_session):
    make_tribe(db_session, "krakau", {ADMIN: "Anna", GUEST: "Mia", OTHER: "Ben"}, admin=ADMIN)
    make_letter(db_session, GUEST, "Rechnung")
    with (
        patch.object(settings, "ui_interface_mode", "optional"),
        patch.object(settings, "multi_user_enabled", True),
        patch.object(settings, "auth_enabled", True),
        # Built anew with sign-in on, and put back so that later tests do not inherit the CSRF check.
        patch.object(app, "middleware_stack", None),
        patch("app.utils.tour.SessionLocal", lambda: _Same(db_session)),
    ):
        yield


class _Same:
    """The session of the test in place of a new one."""

    def __init__(self, db) -> None:
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, *_exc) -> None:
        return None


def _page(client, user: str, path: str = "/", **session) -> str:
    with signed_in(client, user, language="de", tour_done=False, **session):
        answer = client.get(path)
    assert answer.status_code == 200
    return answer.text


def _opens(html: str) -> bool:
    assert 'id="tour"' in html
    return " data-start>" in html


@pytest.mark.integration
def test_opens_for_invited_people_until_they_closed_it(client, db_session):
    assert _opens(_page(client, GUEST))
    assert _opens(_page(client, GUEST, "/files"))
    assert not _opens(_page(client, ADMIN))
    with signed_in(client, GUEST):
        proof = re.search(r'name="csrf-token" content="([^"]*)"', client.get("/").text).group(1)
        answer = client.post("/api/onboarding/tour", headers={"X-CSRF-Token": proof})
        assert answer.json() == {"success": True}
    assert not _opens(_page(client, GUEST))
    assert _opens(_page(client, GUEST, "/?tour=1"))
    assert _opens(_page(client, OTHER)), "only the person who closed it"


@pytest.mark.integration
def test_everybody_can_open_it_from_the_account_menu(client):
    html = _page(client, ADMIN)
    assert 'href="/?tour=1"' in html
    assert _opens(_page(client, ADMIN, "/?tour=1"))


@pytest.mark.integration
def test_other_pages_have_no_tour(client):
    assert 'id="tour"' not in _page(client, GUEST, "/upload")


@pytest.mark.unit
def test_keeps_the_rest_of_the_first_setup(db_session):
    profile = db_session.query(UserProfile).filter_by(user_id=GUEST).one()
    profile.onboarding_journey_state = '{"skipped":["ai"]}'
    mark_seen(profile)
    assert json.loads(profile.onboarding_journey_state) == {"skipped": ["ai"], "tour_seen": True}
    assert not is_waiting(db_session, GUEST)
    profile.onboarding_journey_state = "broken"
    assert is_waiting(db_session, GUEST)
    assert not is_waiting(db_session, None)


@pytest.mark.integration
def test_an_error_leaves_the_page_without_the_tour(client):
    with patch("app.utils.tour.is_waiting", side_effect=RuntimeError):
        assert not _opens(_page(client, GUEST))


@pytest.mark.integration
@pytest.mark.parametrize(("width", "height"), [(1280, 800), (900, 700), (390, 844), (320, 568)])
def test_every_step_points_at_the_header_and_fits(client, browser, width, height):
    sent: list[str] = []

    def answer(route) -> bool:
        if "/api/onboarding/tour" not in route.request.url:
            return False
        sent.append(route.request.method)
        route.fulfill(json={"success": True})
        return True

    page = open_page(
        browser, _page(client, GUEST, "/?tour=1"), answer, "/?tour=1", viewport={"width": width, "height": height}
    )
    dialog = page.get_by_role("dialog", name=GERMAN["tour.post_title"])
    dialog.wait_for()
    for number, step in enumerate(STEPS, 1):
        assert page.locator("#tour-title").text_content() == GERMAN[f"tour.{step}_title"]
        assert page.locator(".tourcount").text_content() == f"{number} von 5"
        assert page.evaluate("document.activeElement.id") == "tour-title"
        spot, card = page.locator(".tourspot").bounding_box(), page.locator(".tourcard").bounding_box()
        aim = page.locator(f'#header [data-tour="{step}"]').locator("visible=true").bounding_box()
        assert spot["x"] <= aim["x"] and spot["x"] + spot["width"] >= aim["x"] + aim["width"]
        assert card["x"] >= 0 and card["x"] + card["width"] <= width
        assert card["y"] >= 0 and card["y"] + card["height"] <= height
        assert card["y"] >= aim["y"] + aim["height"] or card["y"] + card["height"] <= aim["y"], "covers its target"
        assert page.get_by_role("link", name=GERMAN["tour.connect"]).is_visible() == (step == "account")
        if number < len(STEPS):
            page.get_by_role("button", name=GERMAN["tour.next"], exact=True).click()
    with page.expect_response("**/api/onboarding/tour"):
        page.get_by_role("button", name=GERMAN["tour.done"], exact=True).click()
    assert not page.locator("#tour").is_visible()
    page.wait_for_function("!location.search")
    assert sent == ["POST"]
    assert page.problems == []


@pytest.mark.integration
def test_goes_back_and_ends_with_escape(client, browser):
    page = open_page(browser, _page(client, GUEST))
    page.get_by_role("button", name=GERMAN["tour.next"], exact=True).click()
    page.get_by_role("button", name=GERMAN["tour.back"], exact=True).click()
    assert page.locator("#tour-title").text_content() == GERMAN["tour.post_title"]
    with page.expect_request("**/api/onboarding/tour"):
        page.keyboard.press("Escape")
    assert not page.locator("#tour").is_visible()
