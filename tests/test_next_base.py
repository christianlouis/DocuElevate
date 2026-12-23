"""Layout, components and colours of the new interface (#1750)."""

import re
from pathlib import Path

import pytest

from app.config import settings
from app.models import TribeMembership
from app.utils.tribe_colors import TRIBE_COLORS
from app.utils.tribe_people import readable_name, tribe_people
from tests.browser import launch_browser
from tests.next_pages import make_tribe, open_page, signed_in

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "frontend" / "static" / "next" / "frame.css").read_text(encoding="utf-8")


def _tokens(selector: str) -> dict[str, str]:
    block = re.search(rf"^{re.escape(selector)} \{{(.*?)\}}", CSS, re.DOTALL | re.MULTILINE)
    assert block, selector
    return dict(re.findall(r"--([a-z-]+): (#[0-9a-f]{6});", block.group(1)))


def _luminance(color: str) -> float:
    parts = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    red, green, blue = (p / 12.92 if p <= 0.03928 else ((p + 0.055) / 1.055) ** 2.4 for p in parts)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(one: str, two: str) -> float:
    light, dark = sorted((_luminance(one), _luminance(two)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


@pytest.mark.unit
class TestColours:
    @pytest.mark.parametrize("name", TRIBE_COLORS)
    def test_person_colours_match_the_stored_ones_and_are_readable(self, name):
        tokens = _tokens(f'[data-color="{name}"]')
        assert (tokens["c"], tokens["k"]) == TRIBE_COLORS[name]
        assert _contrast(tokens["c"], tokens["k"]) >= 4.5
        # The dark scheme has no person colours of its own, so this holds there as well.
        assert ".dark [data-color" not in CSS

    @pytest.mark.parametrize("scheme", ["light", "dark"])
    def test_text_is_readable(self, scheme):
        tokens = _tokens(":root") | (_tokens(":root.dark") if scheme == "dark" else {})
        pairs = [(text, back) for text in ("ink", "muted", "link") for back in ("bg", "surface", "pale", "sky")]
        pairs += [("sky-text", "sky"), ("danger", "surface"), ("on-yellow", "yellow")]
        pairs += [("on-blue", "blue"), ("on-blue", "blue-dark"), ("on-strip", "strip"), ("strip-link", "strip")]
        low = {pair: round(_contrast(*(tokens[name] for name in pair)), 2) for pair in pairs}
        assert not {pair: value for pair, value in low.items() if value < 4.5}


@pytest.mark.integration
class TestPeople:
    def test_everyone_of_my_tribes_once_and_nobody_else(self, db_session):
        make_tribe(db_session, "sonntag", {"anna": "Anna", "ben@example.org": ""}, admin="anna")
        make_tribe(db_session, "verein", {"carl": "Carl", "ben@example.org": "", "anna": "Anna"})
        make_tribe(db_session, "fremd", {"dora": "Dora"})
        people = tribe_people(db_session, "anna")
        assert [person.name for person in people] == ["Anna", "ben", "Carl"]
        assert [person.is_self for person in people] == [True, False, False]
        assert people[0].administers == {"sonntag"}
        assert people[2].tribe_ids == {"verein"}

    def test_the_shared_tribe_decides_the_colour(self, db_session):
        make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"})
        db_session.query(TribeMembership).filter_by(tribe_id="sonntag", user_id="anna").update({"color": "rose"})
        db_session.commit()
        assert tribe_people(db_session, "anna")[0].color == "rose"

    def test_without_accounts_there_is_one_person(self, db_session):
        assert [(p.user_id, p.is_self) for p in tribe_people(db_session, None)] == [(None, True)]

    @pytest.mark.parametrize(
        ("name", "user_id", "expected"),
        [(" Mia ", "x", "Mia"), (None, "ben@example.org", "ben"), ("", "sub-1", "sub-1"), (None, None, "?")],
    )
    def test_readable_name(self, name, user_id, expected):
        assert readable_name(name, user_id) == expected


@pytest.fixture
def components(client, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "auth_enabled", True)

    def get(scheme: str = "light", is_admin: bool = True):
        with signed_in(client, "anna", name="Anna", is_admin=is_admin, scheme=scheme):
            return client.get("/interface/components")

    return get


@pytest.mark.integration
class TestComponentsPage:
    def test_only_for_administrators_and_not_while_off(self, components, monkeypatch):
        assert components().status_code == 200
        assert components(is_admin=False).status_code == 403
        monkeypatch.setattr(settings, "ui_interface_mode", "off")
        assert components().status_code == 404

    @pytest.fixture(scope="class")
    def browser(self):
        with launch_browser() as instance:
            yield instance

    @pytest.mark.parametrize("width", [360, 390, 900, 1280])
    def test_fits_and_has_large_targets(self, browser, components, width):
        page = open_page(browser, components().text, viewport={"width": width, "height": 800})
        assert not page.problems
        assert not page.locator("#ui-rescue").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        page.get_by_role("button", name="Account menu for Anna").click()
        small = page.evaluate(
            """() => [...document.querySelectorAll('a, button, input')].filter(e => {
                const box = e.getBoundingClientRect();
                return e.checkVisibility() && !e.closest('#ui-rescue, .skip') && (box.width < 44 || box.height < 44);
            }).map(e => e.outerHTML.slice(0, 80))"""
        )
        assert not small

    def test_dialog_undo_and_scheme(self, browser, components):
        sent = []

        def answer(route):
            if route.request.url.endswith("/api/profile"):
                sent.append((route.request.post_data_json, route.request.headers.get("x-csrf-token") is not None))
                route.fulfill(json={})
                return True
            return False

        page = open_page(browser, components().text, answer)
        page.locator("#sample-notice").click()
        page.get_by_role("status").get_by_role("button", name="Undo").click()
        assert page.get_by_text("Taken back").is_visible()
        page.get_by_role("button", name="Account menu for Anna").click()
        dialog = page.get_by_role("dialog", name="Anna")
        dialog.get_by_role("button", name="Switch to dark mode").click()
        assert "dark" in page.evaluate("document.documentElement.className")
        assert dialog.get_by_role("button", name="Switch to light mode").is_visible()
        page.keyboard.press("Escape")
        assert not dialog.is_visible()
        assert sent == [({"preferred_theme": "dark"}, True)]

    def test_plan_notice_and_the_tribe_to_work_in(self, browser, components, monkeypatch):
        tribes = [{"tribe_id": "a", "name": "Sonntag", "active": True}, {"tribe_id": "b", "name": "Club", "active": 0}]
        monkeypatch.setattr("app.views.base._working_tribes", lambda *_: tribes)
        monkeypatch.setattr(
            "app.views.base._package_notice", lambda *_: {"kind": "trial", "days": 1, "can_manage": True}
        )
        sent = []

        def answer(route):
            if route.request.url.endswith("/api/tribes/active"):
                sent.append((route.request.method, route.request.post_data_json))
                route.fulfill(status=500, json={})
                return True
            return False

        page = open_page(browser, components().text, answer)
        banner = page.locator("[data-package-notice=trial]")
        assert "ends tomorrow" in banner.inner_text()
        assert banner.get_by_role("link").get_attribute("href") == "/account/plan"
        page.get_by_role("button", name="Account menu for Anna").click()
        choice = page.get_by_role("dialog", name="Anna").get_by_role("combobox")
        choice.select_option("b")
        page.wait_for_function("document.querySelector('[data-working-tribe]').value === 'a'")
        assert sent == [("PUT", {"tribe_id": "b"})]

    def test_back_to_classic_works_without_the_api(self, browser, components):
        page = open_page(browser, components().text)
        page.get_by_role("button", name="Account menu for Anna").click()
        page.get_by_role("button", name="Back to the classic interface").click()
        page.wait_for_url("**/classic")

    def test_reduced_motion_is_respected(self, browser, components):
        page = open_page(browser, components().text, reduced_motion="reduce")
        page.locator('[data-open="sample"]').click()
        moving = "[...document.querySelectorAll('*')].filter(e => getComputedStyle(e).animationName !== 'none').length"
        assert page.evaluate(moving) == 0

    def test_dark_scheme_of_the_account_applies(self, browser, components):
        page = open_page(browser, components("dark").text)
        assert page.evaluate("getComputedStyle(document.documentElement).backgroundColor") == "rgb(14, 26, 43)"

    def test_a_broken_page_script_keeps_the_way_back(self, browser, components):
        html = components().text.replace("</body>", '<script src="/static/next/none.js" defer></script></body>')
        page = browser.new_context().new_page()
        page.route("**/*", lambda route: route.abort())
        page.route("https://app.test/", lambda route: route.fulfill(body=html, content_type="text/html"))
        for name in ("frame.js", "app.js"):
            source = (ROOT / "frontend/static/next" / name).read_text(encoding="utf-8")
            page.route(
                f"**/{name}*", lambda route, _, body=source: route.fulfill(body=body, content_type="text/javascript")
            )
        page.goto("https://app.test/")
        assert page.locator("#ui-rescue").is_visible()
