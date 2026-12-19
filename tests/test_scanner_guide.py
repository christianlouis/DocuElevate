"""Scanner setup guide: page, live arrival check and translations."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, UserImapAccount
from app.utils.scanner_guide import MAX_ARRIVALS, VENDORS, WAYS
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
