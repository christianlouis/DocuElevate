"""Classic pages in the frame of the new interface (#1858): who gets it, the ways back, and how it fits."""

import re
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import TribeMembership
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in

FRAME = 'data-theme="next"'
CLASSIC_MENU = 'id="mobileMenu"'
PAGES = (
    "/account/profile",
    "/account/privacy",
    "/account/notifications",
    "/account/places",
    "/account/accuracy",
    "/account/devices",
    "/account/api-tokens",
    "/setup/overview",
    "/integrations",
    "/contracts",
    "/help",
    "/notifications",
    "/trash",
    "/files?status=done",
)
"""Pages whose content stays as it is, or that have no new version yet."""

pytestmark = pytest.mark.integration


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _page(client, path: str, **options) -> str:
    with signed_in(client, "anna", name="Anna", is_admin=True, **options):
        answer = client.get(path)
    assert answer.status_code == 200
    return answer.text


@pytest.mark.parametrize("path", PAGES)
def test_frame_and_every_way_back(client, tribe, path):
    framed = _page(client, path)
    assert FRAME in framed
    assert 'id="header"' in framed
    assert CLASSIC_MENU not in framed
    for html in (
        _page(client, path + ("&" if "?" in path else "?") + "ui=classic"),
        _page(client, path, interface="classic"),
    ):
        assert FRAME not in html
        assert "/static/next/" not in html
        assert CLASSIC_MENU in html


@pytest.mark.parametrize("path", ["/admin", "/admin/users", "/pipelines", "/setup?step=1", "/database-wizard"])
def test_pages_of_the_operator_are_in_the_new_frame(client, tribe, path):
    html = _page(client, path)
    assert FRAME in html
    assert CLASSIC_MENU not in html


def test_settings_of_the_operator_are_not_the_ones_of_the_account(client, tribe):
    """A new page with the name of a classic one replaces it, so the name must not be in use for something else."""
    html = _page(client, "/admin/settings")
    assert FRAME in html
    assert 'href="/admin/settings/' in html
    assert not Path("frontend/templates/next/settings.html").exists()


def test_page_behind_a_sign_in_code_is_not_loaded_twice():
    """The code in the address works once, so the watchdog must not open the page again as a classic one."""
    for name in ("google_drive_callback", "storage_sign_in", "storage_sign_in_failed"):
        source = Path(f"frontend/templates/{name}.html").read_text(encoding="utf-8")
        assert "{% set opens_once = true %}" in source, name
        assert "classic_frame" not in source, name


@pytest.mark.parametrize("path", ["/", "/cookies", "/about", "/help", "/license", "/pricing"])
def test_visitors_get_the_new_frame_as_far_as_it_is_the_default(client, tribe, monkeypatch, path):
    client.cookies.clear()
    assert CLASSIC_MENU in client.get(path).text
    monkeypatch.setattr(settings, "ui_interface_mode", "default_new")
    html = client.get(path).text
    assert 'id="header"' in html
    assert CLASSIC_MENU not in html
    assert 'href="/login"' in html
    assert 'id="foot"' in html
    assert "data-language" in html
    assert 'data-open="account"' not in html
    assert CLASSIC_MENU in client.get(f"{path}?ui=classic").text


def test_visitor_changes_the_language(client, tribe, browser, monkeypatch):
    monkeypatch.setattr(settings, "ui_interface_mode", "default_new")
    client.cookies.clear()
    with live_app(client) as address:
        page = browser.new_context(locale="en-US").new_page()
        page.goto(f"{address}/pricing")
        assert page.locator("main h1").inner_text() == "What it costs"
        with page.expect_navigation():
            page.locator("[data-language]").select_option("de")
        assert page.locator("main h1").inner_text() == "Was es kostet"


def test_prices_come_from_the_plans(client, tribe):
    html = _page(client, "/pricing")
    assert "/static/next/prices.css" in html
    assert re.search(r"<strong>2[.,]99", html)
    assert 'href="/account/plan"' in html


def test_settings_page_leads_back_instead_of_listing_all_others(client, tribe):
    html = _page(client, "/account/profile")
    assert 'class="back" href="/account"' in html
    assert "accountSidebarNav" not in html
    assert "Precision" not in html
    classic = _page(client, "/account/profile?ui=classic")
    assert "accountSidebarNav" in classic
    assert "Precision" in classic


def test_a_broken_frame_leaves_the_plain_classic_page(client, tribe):
    with (
        patch("app.views.main_nav.NEXT_NAV", None),
        patch("app.views.base.count_fallback") as count,
    ):
        html = _page(client, "/help")
    assert FRAME not in html
    assert CLASSIC_MENU in html
    count.assert_called_once_with("render", "help.html")


def test_own_colour_in_the_header(client, db_session, tribe):
    db_session.query(TribeMembership).filter_by(user_id="anna").update({"color": "rose"})
    db_session.commit()

    class Keep:
        def __enter__(self):
            return db_session

        def __exit__(self, *_):
            return False

    with patch("app.views.base.SessionLocal", Keep):
        assert re.search(r'class="avatar" data-color="rose"', _page(client, "/help"))
    with patch("app.views.base._own_color", return_value=None):
        assert re.search(r'class="avatar" aria-hidden', _page(client, "/help"))


@pytest.mark.parametrize("name", ["frame.js", "frame.css"])
def test_frame_that_does_not_arrive_opens_the_classic_page(client, tribe, browser, name):
    with signed_in(client, "anna", name="Anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.route(f"**/static/next/{name}*", lambda route: route.abort())
        page.goto(f"{address}/files?status=done")
        page.wait_for_url("**/files?status=done&ui=classic")
        assert page.locator("#mobileMenu").count() == 1
        assert page.locator("#header").count() == 0


@pytest.mark.parametrize("width", [360, 390, 768, 1280])
def test_fits_and_has_large_targets(client, tribe, browser, width):
    small = """() => [...document.querySelectorAll(
        '#header a, #header button, main button, main select, main nav a, main input:not([type=checkbox], [type=radio])'
    )].filter(e => {
        const box = e.getBoundingClientRect();
        return e.checkVisibility() && box.width > 1 && !e.matches('[role=switch]')
            && (box.height < 44 || box.width < 44);
    }).map(e => e.outerHTML.slice(0, 90))"""
    problems: list[str] = []
    # Signed in for the whole visit: a slow request of the page before must not find nobody signed in, because its
    # answer would end the session of the next page.
    with signed_in(client, "anna", name="Anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": width, "height": 800}).new_page()
        page.on("pageerror", lambda error: problems.append(f"{page.url}: {error}"))
        for path in PAGES:
            page.goto(address + path, wait_until="load")
            assert page.evaluate("document.documentElement.scrollWidth") <= width, path
            assert page.evaluate(small) == [], path
            if path == "/help":
                page.get_by_role("button", name="Account menu for Anna").click()
                assert page.get_by_role("dialog", name="Anna").get_by_role("link", name="Settings").is_visible()
            page.goto("about:blank")
    assert problems == []


def test_classic_styles_only_reach_framed_pages():
    css = Path("frontend/static/next/classic.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    rules = [rule.strip() for rule in re.findall(r"([^{}]+)\{", css)]
    assert rules
    assert not [rule for rule in rules if not rule.startswith(('html[data-theme="next"]', "@media"))]
