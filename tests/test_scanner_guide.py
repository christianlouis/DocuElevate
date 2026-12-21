"""Scanner setup guide: page, live arrival check and translations."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, UserImapAccount
from app.utils.scanner_guide import MAX_ARRIVALS, RECOMMENDATION_ROUTES, VENDORS, WAYS, load_recommendations
from app.utils.tribe_scope import ensure_document_scope
from app.views.main_nav import SETUP_NAV

_TRANSLATIONS = Path(__file__).resolve().parent.parent / "frontend" / "translations"


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make Alice the authenticated user of a multi-user installation."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    monkeypatch.setattr("app.utils.start_page.cache_get", lambda key: None)
    monkeypatch.setattr("app.utils.start_page.cache_set", lambda *args, **kwargs: None)


def _file(db: Session, name: str, owner: str = "alice", created: datetime | None = None, **extra) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=name,
        original_filename=name,
        local_filename="x.pdf",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=10,
        **extra,
    )
    if created is not None:
        record.created_at = created
    db.add(record)
    db.commit()
    return record


def _since(delta: timedelta) -> str:
    return (datetime.now(timezone.utc) - delta).isoformat().replace("+00:00", "Z")


def test_setup_nav_lists_the_scanner_guide() -> None:
    hrefs = [item.path for group in SETUP_NAV for item in group.items]
    assert "/setup/scanner" in hrefs


def test_guide_data_covers_the_documented_vendors() -> None:
    keys = {vendor.key for vendor in VENDORS}
    assert {"hp", "brother", "epson", "canon", "scansnap", "other"} <= keys
    assert len(WAYS) >= 2


@pytest.mark.usefixtures("signed_in")
def test_page_shows_the_owner_mailbox_and_the_configured_size_limit(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_upload_size", 25 * 1024 * 1024)
    db_session.add(
        UserImapAccount(
            owner_id="alice", name="Scanner", host="imap.example.org", username="scan@example.org", password="x"
        )
    )
    db_session.add(
        UserImapAccount(
            owner_id="bob", name="Other", host="imap.example.org", username="bob-secret@example.org", password="x"
        )
    )
    db_session.commit()
    response = client.get("/setup/scanner")
    assert response.status_code == 200
    assert "scan@example.org" in response.text
    assert "bob-secret@example.org" not in response.text
    assert "25" in response.text


@pytest.mark.usefixtures("signed_in")
def test_arrivals_only_return_own_documents_since_the_start(client: TestClient, db_session: Session) -> None:
    _file(db_session, "mine.pdf")
    _file(db_session, "bobs.pdf", owner="bob")
    _file(db_session, "old.pdf", created=datetime.now(timezone.utc) - timedelta(hours=2))
    body = client.get("/api/scanner-guide/arrivals", params={"since": _since(timedelta(minutes=5))}).json()
    names = [item["filename"] for item in body["items"]]
    assert names == ["mine.pdf"]
    assert body["arrived"] is True


@pytest.mark.usefixtures("signed_in")
def test_arrivals_empty_and_capped(client: TestClient, db_session: Session) -> None:
    empty = client.get("/api/scanner-guide/arrivals", params={"since": _since(timedelta(minutes=5))}).json()
    assert empty == {"arrived": False, "items": []}
    for index in range(MAX_ARRIVALS + 3):
        _file(db_session, f"scan-{index}.pdf")
    body = client.get("/api/scanner-guide/arrivals", params={"since": _since(timedelta(minutes=5))}).json()
    assert len(body["items"]) == MAX_ARRIVALS


def test_german_and_english_have_the_same_guide_keys() -> None:
    def keys(lang: str) -> set[str]:
        data = json.loads((_TRANSLATIONS / f"{lang}.json").read_text(encoding="utf-8"))
        return {key for key in data if key.startswith("scanner_guide.")}

    assert keys("en") and keys("en") == keys("de")


# Partner, affiliate and tracking parameters that must never appear in a recommendation link.
_PARTNER_PARAMETERS = {
    "tag",
    "ref",
    "aff",
    "affid",
    "affiliate",
    "partner",
    "partnerid",
    "campaign",
    "camp",
    "clickref",
}


def test_recommendations_come_from_the_data_file_with_three_models() -> None:
    data = load_recommendations()
    assert len(data.models) == 3
    assert {model.route for model in data.models} <= set(RECOMMENDATION_ROUTES)
    assert len(data.as_of) == 7 and data.as_of[4] == "-"
    for model in data.models:
        assert model.sheets > 0 and model.pages_per_minute > 0 and model.price_from_eur > 0
        if model.route == "cloud":
            assert model.cloud_services


def test_recommendation_links_carry_no_partner_parameter() -> None:
    for model in load_recommendations().models:
        url = urlsplit(model.price_url)
        assert url.scheme == "https"
        keys = {key.lower() for key in parse_qs(url.query)}
        assert keys <= {"fs"}, f"{model.name}: unexpected query parameters {keys}"
        assert not keys & _PARTNER_PARAMETERS
        assert not any(key.startswith("utm_") for key in keys)
        assert not url.fragment


def test_unknown_route_in_the_data_file_is_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "scanners.json"
    bad.write_text(
        json.dumps(
            {
                "as_of": "2026-12",
                "price_source": "x",
                "models": [
                    {
                        "key": "k",
                        "name": "N",
                        "pages_per_minute": 1,
                        "sheets": 1,
                        "price_from_eur": 1,
                        "route": "fax",
                        "price_url": "https://example.org/",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_recommendations(bad)


@pytest.mark.usefixtures("signed_in")
@pytest.mark.parametrize(
    ("lang", "title", "as_of"),
    [
        ("en", "No scanner yet?", "Prices as of 2026-12"),
        ("de", "Noch kein Scanner?", "Preise Stand 2026-12"),
    ],
)
def test_scanner_block_renders_in_english_and_german(client: TestClient, lang: str, title: str, as_of: str) -> None:
    client.cookies.set("docuelevate_lang", lang)
    response = client.get("/setup/scanner")
    client.cookies.clear()
    assert response.status_code == 200
    assert title in response.text
    assert as_of in response.text
    for model in load_recommendations().models:
        assert model.name in response.text
        assert model.price_url.replace("&", "&amp;") in response.text or model.price_url in response.text
    assert response.text.count('data-testid="scanner-recommendation"') == 3


@pytest.mark.usefixtures("signed_in")
def test_every_external_link_on_the_guide_is_free_of_partner_parameters(client: TestClient) -> None:
    html = client.get("/setup/scanner").text
    for href in re.findall(r'href="(https?://[^"]+)"', html):
        keys = {key.lower() for key in parse_qs(urlsplit(href.replace("&amp;", "&")).query)}
        assert not keys & _PARTNER_PARAMETERS, href
        assert not any(key.startswith("utm_") for key in keys), href
