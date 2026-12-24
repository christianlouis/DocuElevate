"""The services on the Integrations page: the list, the search and the short set-up form."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.api.integrations import _get_owner_id
from app.config import settings
from app.main import app
from app.models import IntegrationDirection, IntegrationType, UserIntegration
from app.views.integration_catalog import CATALOG, GROUPS, catalog_for_page
from tests.browser import launch_browser
from tests.live_app import live_app

_ROOT = Path(__file__).resolve().parents[1]
#: Types without an entry, because no form can set them up.
_NOT_OFFERED = {IntegrationType.RCLONE, IntegrationType.SHAREPOINT, IntegrationType.ICLOUD}


@pytest.mark.unit
def test_every_type_with_a_form_is_offered_once_per_key():
    assert {entry.integration_type for entry in CATALOG} == IntegrationType.ALL - _NOT_OFFERED
    assert len({entry.key for entry in CATALOG}) == len(CATALOG)
    assert {entry.group for entry in CATALOG} == set(GROUPS)
    sources = {entry.integration_type for entry in CATALOG if entry.direction == IntegrationDirection.SOURCE}
    assert sources == {IntegrationType.IMAP, IntegrationType.WATCH_FOLDER, IntegrationType.WEBHOOK}


@pytest.mark.unit
@pytest.mark.parametrize("locale", ["en", "de"])
def test_every_service_has_its_texts(locale, monkeypatch):
    for name, value in (("vector_index_enabled", True), ("box_client_id", "app"), ("box_client_secret", "secret")):
        monkeypatch.setattr(settings, name, value)
    texts = json.loads((_ROOT / f"frontend/translations/{locale}.json").read_text(encoding="utf-8"))
    services = catalog_for_page(texts.__getitem__)
    assert len(services) == len(CATALOG)
    for service in services:
        assert service["label"] and service["text"] and service["need"]
    assert all(texts[f"integration_catalog.group_{group}"] for group in GROUPS)


@pytest.mark.unit
def test_services_that_need_the_operator_are_offered_once_set_up(monkeypatch):
    def keys() -> set[str]:
        return {service["key"] for service in catalog_for_page(str)}

    monkeypatch.setattr(settings, "vector_index_enabled", False)
    monkeypatch.setattr(settings, "box_client_id", None)
    assert not {"vector_database", "box"} & keys()
    monkeypatch.setattr(settings, "vector_index_enabled", True)
    monkeypatch.setattr(settings, "box_client_id", "app")
    monkeypatch.setattr(settings, "box_client_secret", "secret")
    assert {"vector_database", "box"} <= keys()


@pytest.mark.unit
def test_search_and_names_in_javascript():
    if not (node := shutil.which("node")):
        pytest.skip("Node.js is not installed")
    script = _ROOT / "frontend/static/js/integration-catalog.test.js"
    command = [node, "--test", str(script)]
    done = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)  # noqa: S603
    assert done.returncode == 0, done.stdout


@pytest.fixture
def open_page(client, db_session, monkeypatch) -> Iterator:
    """Return a function that opens the page as Anna, who may have *limit* destinations."""
    monkeypatch.setattr("app.views.integrations.get_current_owner_id", lambda request: "anna")
    app.dependency_overrides[_get_owner_id] = lambda: "anna"
    problems: list[str] = []
    with launch_browser() as browser, live_app(client) as address:
        tab = browser.new_page(viewport={"width": 1200, "height": 900}, locale="de-DE")
        tab.set_default_timeout(10_000)
        tab.on("pageerror", lambda error: problems.append(str(error)))

        def visit(path: str = "/integrations", limit: int | None = None):
            for module in ("app.api.integrations", "app.views.integrations"):
                monkeypatch.setattr(f"{module}.has_unlimited_destinations", lambda *args, **kwargs: limit is None)
            monkeypatch.setattr("app.views.integrations._get_max_destinations", lambda tier: limit)
            tab.goto(address + path)
            if tab.locator("#cookieNoticeAccept").is_visible():
                tab.locator("#cookieNoticeAccept").click()
            tab.wait_for_selector("#catalog li")
            return tab

        yield visit
    app.dependency_overrides.pop(_get_owner_id, None)
    assert problems == []


def _connect(db_session, kind: str, name: str, config: dict, direction: str = IntegrationDirection.DESTINATION) -> None:
    row = UserIntegration(owner_id="anna", direction=direction, integration_type=kind, name=name)
    row.config = json.dumps(config)
    row.is_active = True
    db_session.add(row)
    db_session.commit()


def _shot(page, name: str) -> None:
    """Save a picture when somebody wants to look at the page."""
    if folder := os.environ.get("SCREENSHOT_DIR"):
        page.screenshot(path=f"{folder}/{name}.png", full_page=name.startswith("page"))


@pytest.mark.integration
@pytest.mark.usefixtures("public_hosts")
def test_find_a_service_and_set_it_up_a_second_time(open_page, db_session, monkeypatch):
    _connect(db_session, IntegrationType.WEBDAV, "WebDAV", {"url": "https://cloud.example.com/dav/k3y", "folder": "/A"})
    page = open_page()
    page.get_by_text("cloud.example.com · /A").wait_for()
    assert "k3y" not in page.inner_text("main")
    _shot(page, "page-desktop")

    page.fill("#catalog-search", "nas synology")
    assert page.locator("#catalog li h3").all_inner_texts() == ["WebDAV", "SFTP"]
    page.select_option("#catalog-group", "cloud")
    page.get_by_text("Kein Dienst passt dazu.").wait_for()
    page.select_option("#catalog-group", "")
    page.get_by_role("button", name="WebDAV einrichten", exact=True).click()

    dialog = page.get_by_role("dialog", name="Dienst einrichten")
    assert dialog.locator("#intg-name").input_value() == "WebDAV 2"
    assert dialog.locator("#service-need").inner_text().startswith("Du brauchst die Serveradresse")
    # What a first set-up does not need is folded away, but still sent.
    assert dialog.locator("#document-rule-mode").is_hidden()
    page.wait_for_timeout(300)  # the form fades in
    _shot(page, "form-desktop")
    dialog.locator("#webdav-url").fill("https://nas.example.com/dav")
    dialog.locator("#webdav-user").fill("anna")
    dialog.locator("#webdav-pass").fill("geheim")
    with page.expect_response("**/api/integrations/") as saved:
        dialog.get_by_role("button", name="Speichern").click()
    assert saved.value.status == 201
    db_session.expire_all()
    row = db_session.query(UserIntegration).filter_by(name="WebDAV 2").one()
    config = json.loads(row.config)
    assert (config["url"], config["agent_sidecar"], row.is_active) == ("https://nas.example.com/dav", True, True)


@pytest.mark.integration
def test_settings_that_are_in_use_are_not_hidden(open_page, db_session):
    _connect(db_session, IntegrationType.S3, "Archiv", {"bucket": "b", "max_protection_level": "C"})
    page = open_page()
    page.get_by_role("button", name="Bearbeiten Archiv").click()
    page.locator("#document-rule-level").wait_for(state="visible")
    assert page.input_value("#document-rule-level") == "C"


@pytest.mark.integration
def test_a_full_plan_still_allows_sources(open_page, db_session):
    _connect(db_session, IntegrationType.S3, "Archiv", {"bucket": "b"})
    page = open_page(limit=1)
    page.get_by_text("1 von 1 Zielen belegt.").wait_for()
    assert page.get_by_role("button", name="Dropbox einrichten").count() == 0
    page.get_by_role("button", name="Überwachter Ordner einrichten").wait_for()


@pytest.mark.integration
def test_links_from_other_pages_lead_to_the_services(open_page):
    page = open_page("/integrations?onboarding=destination")
    page.locator("#catalog li h3", has_text="Postfach (IMAP)").wait_for(state="hidden")
    assert page.locator("#catalog li h3").first.inner_text() == "Dropbox"
    page = open_page("/integrations?onboarding=source&type=WATCH_FOLDER")
    page.wait_for_function("document.querySelector('#wf-path')?.value === '/scans'")


@pytest.mark.integration
def test_it_fits_on_a_phone(open_page, db_session):
    _connect(
        db_session, IntegrationType.WEBDAV, "Mein Server im Keller mit einem langen Namen", {"url": "https://a.de"}
    )
    page = open_page()
    page.set_viewport_size({"width": 360, "height": 800})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_role("button", name="Weitere Aktionen für Mein Server").click()
    page.get_by_role("button", name="Löschen Mein Server").wait_for()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    _shot(page, "page-phone")
