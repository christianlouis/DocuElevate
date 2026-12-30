"""The question after connecting a storage, in a real browser against the real API."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.api.integrations import _get_owner_id
from app.main import app
from app.models import FileRecord, StorageCopy, UserIntegration
from app.utils.tribe_scope import ensure_document_scope
from tests.browser import launch_browser
from tests.live_app import live_app


@pytest.fixture
def page(client, db_session, monkeypatch):
    for name in ("app.views.integrations.get_current_owner_id", "app.utils.user_scope.get_current_owner_id"):
        monkeypatch.setattr(name, lambda request: "anna")
    app.dependency_overrides[_get_owner_id] = lambda: "anna"
    tenant, tribe = ensure_document_scope(db_session, "anna")
    for number in range(3):
        db_session.add(
            FileRecord(
                filehash=f"h{number}",
                local_filename=f"/gone/{number}.pdf",
                processed_file_path=f"/gone/{number}.pdf",
                file_size=600_000_000,
                owner_id="anna",
                tenant_id=tenant,
                tribe_id=tribe,
                created_at=datetime.now(timezone.utc) - timedelta(days=9),
            )
        )
    storage = UserIntegration(
        owner_id="anna",
        direction="DESTINATION",
        integration_type="DROPBOX",
        name="<b>Annas Box</b>",
        config=json.dumps({"folder": "/Post"}),
        credentials="x",
        is_active=True,
    )
    db_session.add(storage)
    db_session.flush()
    db_session.add(StorageCopy(owner_id="anna", integration_id=storage.id, state="offered"))
    db_session.commit()
    with launch_browser() as browser, live_app(client) as address:
        tab = browser.new_page(locale="de-DE", base_url=address)
        yield tab
        tab.close()
    app.dependency_overrides.pop(_get_owner_id, None)


@pytest.mark.integration
def test_ask_start_pause_and_end(page, db_session):
    page.goto("/integrations")
    card = page.locator("#storage-copies [data-integration]")
    card.wait_for()
    assert "„<b>Annas Box</b>“" in card.locator("h2").inner_text()  # shown as text
    assert "Eigene Dokumente: 3 (etwa 1,8 GB)" in card.inner_text()
    assert card.locator("input[type=checkbox]").count() == 0  # Anna is in no shared Tribe
    card.get_by_role("button", name="Ja, kopieren").click()
    card.get_by_role("button", name="Anhalten").click()
    card.get_by_role("button", name="Beenden").wait_for()
    assert "Kopiert: 0 von 3" in card.inner_text()
    card.get_by_role("button", name="Beenden").click()
    page.locator("#storage-copies").wait_for(state="hidden")

    page.get_by_role("button", name="Weitere Aktionen").first.click()
    page.locator("button:visible", has_text="Vorhandene Dokumente hierher kopieren").click()
    card.get_by_role("button", name="Nein, nur neue Dokumente").click()
    page.locator("#storage-copies").wait_for(state="hidden")
    db_session.expire_all()
    assert db_session.query(StorageCopy).one().state == "closed"


@pytest.mark.integration
def test_places_page_asks_too(page):
    page.goto("/account/places")
    page.locator("#storage-copies").get_by_role("button", name="Ja, kopieren").wait_for()
