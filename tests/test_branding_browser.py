"""The form for the own look in a real browser against the real API (#1442)."""

import pytest

from app.models import Branding
from tests.browser import launch_browser
from tests.live_app import live_app


@pytest.mark.integration
def test_light_colour_is_explained_and_the_suggestion_saved(client, db_session):
    with live_app(client) as address, launch_browser() as browser:
        page = browser.new_context(locale="en-US").new_page()
        page.set_default_timeout(20000)
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(address + "/admin/branding")

        page.get_by_label("Name of the application").fill("Acme Archive")
        page.locator("#brand-accent").fill("#5eead4")
        page.get_by_text("This colour is too light").locator("visible=true").first.wait_for()
        page.get_by_role("button", name="the nearest readable colour").click()
        page.get_by_role("button", name="the nearest readable colour").wait_for(state="hidden")
        chosen = page.locator("#brand-accent").input_value()
        shown = page.locator("[data-brand-preview=light]").evaluate(
            "box => getComputedStyle(box).getPropertyValue('--color-blue-600').trim()"
        )
        with page.expect_navigation():
            page.get_by_role("button", name="Save", exact=True).click()
        page.locator("html[data-brand]").wait_for()

        used = page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--color-blue-600').trim()")
        assert used == shown, "the preview shows what is saved"
        assert page.locator("header, nav").get_by_text("Acme Archive").count() > 0
    assert not problems
    db_session.expire_all()
    assert db_session.get(Branding, "instance").accent == chosen
