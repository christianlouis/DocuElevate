"""The rescue page of the new interface in a real browser (#1749)."""

import pytest
from starlette.requests import Request

from app.views import base
from tests.browser import launch_browser

PAGE = (
    '<!doctype html><html lang="en"><head><title>t</title>{% include "next/_rescue.html" %}</head>'
    '<body>{% include "next/_rescue_panel.html" %}<main><button>Letter</button></main>'
)
READY = "<script>window.uiReady()</script>"


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _open(browser, body: str, scripts: dict[str, str | None] | None = None, reports: list | None = None, **options):
    """Open a page of the new interface; a script given as ``None`` is blocked. *reports* collects what it sends."""
    request = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": [], "session": {}})
    html = base.templates.env.from_string(PAGE + body).render(request=request)
    page = browser.new_context(**options).new_page()
    if options.get("java_script_enabled", True):
        page.clock.install()

    def serve(route):
        path = route.request.url.split("app.test", 1)[-1]
        if path == "/":
            route.fulfill(body=html, content_type="text/html")
        elif path == "/interface/rescued":
            if reports is not None:
                reports.append((route.request.method, route.request.post_data))
            route.fulfill(status=204)
        elif (scripts or {}).get(path) is not None:
            route.fulfill(body=scripts[path], content_type="text/javascript")
        else:
            route.abort()

    page.route("**/*", serve)
    page.goto("https://app.test/")
    return page


@pytest.mark.integration
class TestRescuePage:
    @pytest.mark.parametrize(
        "scripts",
        [{"/static/js/next/app.js": None}, {"/static/js/next/app.js": "throw new Error('broken')"}],
        ids=["blocked", "throws"],
    )
    def test_failing_own_script_shows_it_at_once(self, browser, scripts):
        page = _open(browser, '<script src="/static/js/next/app.js"></script>', scripts)
        panel = page.locator("#ui-rescue")
        assert panel.is_visible()
        assert panel.locator("a").first.get_attribute("href") == "/classic"
        assert page.evaluate("document.activeElement.getAttribute('href')") == "/classic"
        assert page.evaluate("document.querySelector('main').inert") is True
        page.keyboard.press("Tab")
        assert page.evaluate("document.activeElement.textContent") == "Try again"

    def test_silence_shows_it_after_eight_seconds_and_a_late_start_hides_it(self, browser):
        reports: list = []
        page = _open(browser, "", reports=reports)
        page.clock.run_for(7900)
        assert not page.locator("#ui-rescue").is_visible()
        assert reports == []
        with page.expect_response("**/interface/rescued"):
            page.clock.run_for(200)
        assert page.locator("#ui-rescue").is_visible()
        assert reports == [("POST", None)]  # counted once, with nothing about the visitor
        page.evaluate("window.uiReady()")
        assert not page.locator("#ui-rescue").is_visible()
        assert page.evaluate("document.querySelector('main').inert") is False

    def test_started_page_never_shows_it(self, browser):
        page = _open(browser, READY)
        page.clock.run_for(20000)
        page.evaluate("setTimeout(() => { throw new Error('later') }, 0)")
        page.clock.run_for(10)
        assert not page.locator("#ui-rescue").is_visible()

    def test_blocked_foreign_script_does_not_count(self, browser):
        page = _open(browser, f'<script src="https://cdn.example/x.js"></script>{READY}')
        assert not page.locator("#ui-rescue").is_visible()

    def test_without_javascript_the_way_back_is_there(self, browser):
        page = _open(browser, READY, java_script_enabled=False)
        assert page.get_by_role("link", name="Open the classic interface").is_visible()

    @pytest.mark.parametrize("width", [360, 390, 1280])
    def test_fits_the_screen(self, browser, width):
        page = _open(
            browser,
            '<script src="/static/js/next/app.js"></script>',
            viewport={"width": width, "height": 600},
        )
        assert page.locator("#ui-rescue").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        for link in page.locator("#ui-rescue a").all():
            box = link.bounding_box()
            assert box["height"] >= 44
            assert box["x"] >= 0
            assert box["x"] + box["width"] <= width
