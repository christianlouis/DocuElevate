"""Add a password on the account page and try it on the locked PDFs in a real browser."""

import os
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from app.config import settings
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import signed_in
from tests.test_pdf_passwords import vault  # noqa: F401
from tests.test_pdf_unlock import SECRET, _record

pytestmark = pytest.mark.integration
APP_SECRET = settings.session_secret


@pytest.mark.parametrize("interface", ["classic", "next"])
def test_a_new_password_is_tried_on_all_locked_pdfs(client, db_session, monkeypatch, interface) -> None:
    names = ["Kontoauszug Januar.pdf", "Kontoauszug Februar.pdf", "Police.pdf"]
    for index, name in enumerate(names):
        record = _record(db_session, f"{index}.pdf", password=SECRET if index < 2 else "different")
        record.original_filename = name
    db_session.commit()
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "auth_enabled", True)
    # The app reads sessions with the key it started with, not with the one of the vault fixture.
    monkeypatch.setattr(settings, "session_secret", APP_SECRET)
    folder = os.environ.get("TEST_SCREENSHOTS")
    problems: list[str] = []
    with (
        patch("app.tasks.process_document.process_document.apply_async", return_value=Mock(id="task")) as queued,
        signed_in(client, "alice", language="de", name="Alice", interface=interface),
        live_app(client) as address,
        launch_browser() as browser,
    ):
        page = browser.new_page(
            base_url=address, locale="de-DE", device_scale_factor=2, viewport={"width": 1280, "height": 1100}
        )
        page.set_default_timeout(15_000)
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.route(lambda url: not url.startswith(address), lambda route: route.abort())
        page.goto("/account/pdf-passwords")
        assert page.locator("#accountSidebarNav").count() == (interface != "next")
        assert ('data-theme="next"' in page.content()) is (interface == "next")
        card = page.locator("#locked")
        retry = card.get_by_role("button", name="Gespeicherte Passwörter erneut versuchen (3)")
        retry.wait_for()
        assert retry.is_disabled()
        page.get_by_label("Wofür ist es?").fill("Bank")
        page.get_by_label("PDF-Passwort", exact=True).fill(SECRET)
        page.get_by_role("button", name="Speichern", exact=True).click()
        retry.click()
        card.get_by_text("2 entsperrt. Bei 1 passte kein gespeichertes Passwort. 0 nicht geprüft.").wait_for()
        assert card.get_by_text("Entsperrt. Die Verarbeitung wurde gestartet.").count() == 2
        card.get_by_role("button", name="Gespeicherte Passwörter erneut versuchen (1)").wait_for()
        if folder:
            page.screenshot(path=Path(folder) / f"locked-{interface}.png", full_page=True)
            page.set_viewport_size({"width": 390, "height": 844})
            page.screenshot(path=Path(folder) / f"locked-{interface}-phone.png", full_page=True)
        page.reload()
        card.get_by_text("Police.pdf").wait_for()
        assert card.locator("li").count() == 1
    assert queued.call_count == 2
    assert problems == []
