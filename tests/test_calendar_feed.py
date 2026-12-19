"""Calendar subscription (#1526): feed content, secret handling, scoping, rate limit and log masking."""

import datetime as dt
import json
import logging
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import CalendarFeedToken, DocumentFact, FileRecord
from app.utils import calendar_feed as cf
from app.utils.log_masking import MaskFeedTokenFilter, mask_feed_path
from app.utils.tribe_scope import ensure_document_scope
from app.views import calendar_feed as feed_view

NOW = dt.datetime(2026, 12, 19, 10, 0, tzinfo=dt.timezone.utc)


def _file(db: Session, owner: str = "alice") -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=f"h-{owner}-{db.query(FileRecord).count()}",
        original_filename="secret-name.pdf",
        local_filename="secret-name.pdf",
        document_title="Letter",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        ai_metadata=json.dumps({"correspondent": "Stadtwerke, Berlin"}),
    )
    db.add(record)
    db.commit()
    return record


def _fact(db: Session, record: FileRecord, label: str = "Pay bill", status: str = "open", due=dt.date(2027, 1, 5)):
    fact = DocumentFact(
        file_id=record.id,
        owner_id=record.owner_id,
        kind="payment",
        due_date=due,
        label=label,
        amount_cents=12345,
        currency="EUR",
        iban="enc-iban",
        evidence="SECRET EVIDENCE TEXT",
        status=status,
        source="ai",
    )
    db.add(fact)
    db.commit()
    return fact


@pytest.fixture(autouse=True)
def _multi_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    feed_view._hits.clear()


def test_feed_is_valid_and_contains_only_safe_fields(db_session: Session) -> None:
    fact = _fact(db_session, _file(db_session))
    ics = cf.build_ics(db_session, "alice", "https://de.example", NOW)
    assert ics.startswith("BEGIN:VCALENDAR\r\n") and ics.endswith("END:VCALENDAR\r\n")
    unfolded = ics.replace("\r\n ", "")
    assert f"UID:fact-{fact.id}@docuelevate" in unfolded
    assert "DTSTART;VALUE=DATE:20270105" in unfolded
    assert "DTEND;VALUE=DATE:20270106" in unfolded
    assert "SUMMARY:Pay bill: 123.45 EUR" in unfolded
    assert "Stadtwerke\\, Berlin" in unfolded
    assert "https://de.example/files/" in unfolded
    for private in ("enc-iban", "SECRET EVIDENCE", "secret-name", "Letter"):
        assert private not in ics
    for line in ics.split("\r\n"):
        assert len(line.encode("utf-8")) <= 75


def test_done_and_undated_facts_and_other_owners_are_left_out(db_session: Session) -> None:
    mine = _file(db_session)
    _fact(db_session, mine, "Open")
    _fact(db_session, mine, "Done", status="done")
    _fact(db_session, mine, "Undated", due=None)
    _fact(db_session, _file(db_session, "bob"), "Bobs")
    ics = cf.build_ics(db_session, "alice", "https://x", NOW)
    assert "Open" in ics
    assert not any(word in ics for word in ("Done", "Undated", "Bobs"))


def test_escape_and_fold() -> None:
    assert cf.escape_text("a,b;c\\d\ne") == "a\\,b\\;c\\\\d\\ne"
    folded = cf.fold_line("X:" + "ä" * 100)
    parts = folded.split("\r\n")
    assert all(len(p.encode("utf-8")) <= 75 for p in parts)
    assert "".join(p if i == 0 else p[1:] for i, p in enumerate(parts)) == "X:" + "ä" * 100


def test_token_is_stored_hashed_and_renewal_invalidates_the_old_one(db_session: Session) -> None:
    first = cf.issue_token(db_session, "alice")
    row = db_session.query(CalendarFeedToken).one()
    assert row.token_hash == cf.hash_token(first) and first not in row.token_hash
    assert cf.owner_for_token(db_session, first) == "alice"
    second = cf.issue_token(db_session, "alice")
    assert db_session.query(CalendarFeedToken).count() == 1
    assert cf.owner_for_token(db_session, first) is None
    assert cf.owner_for_token(db_session, second) == "alice"
    assert cf.revoke_token(db_session, "alice") is True
    assert cf.owner_for_token(db_session, second) is None
    assert cf.feed_enabled(db_session, "alice") is False


def test_public_endpoint(client: TestClient, db_session: Session) -> None:
    _fact(db_session, _file(db_session))
    token = cf.issue_token(db_session, "alice")
    response = client.get(f"/calendar/{token}.ics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/calendar")
    assert "BEGIN:VEVENT" in response.text
    assert "no-store" in response.headers["cache-control"]
    wrong = client.get("/calendar/not-a-real-token.ics")
    assert wrong.status_code == 404 and wrong.content == b""
    cf.issue_token(db_session, "alice")
    assert client.get(f"/calendar/{token}.ics").status_code == 404


def test_endpoint_is_rate_limited(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feed_view, "RATE_LIMIT", 3)
    codes = [client.get("/calendar/nope.ics").status_code for _ in range(5)]
    assert codes == [404, 404, 404, 429, 429]


def test_management_api(client: TestClient, monkeypatch: pytest.MonkeyPatch, db_session: Session) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    assert client.get("/api/calendar-feed").json() == {"enabled": False}
    created = client.post("/api/calendar-feed").json()
    assert created["enabled"] is True and created["url"].endswith(".ics")
    assert client.get("/api/calendar-feed").json() == {"enabled": True}  # the URL is not shown again
    token = re.search(r"/calendar/(.+)\.ics", created["url"]).group(1)
    assert cf.owner_for_token(db_session, token) == "alice"
    assert client.delete("/api/calendar-feed").json() == {"enabled": False}
    assert cf.owner_for_token(db_session, token) is None


def test_account_page_and_nav(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    assert client.get("/account/calendar").status_code == 200
    from app.views.account_nav import ACCOUNT_AREA_NAV

    assert any(item.path == "/account/calendar" for group in ACCOUNT_AREA_NAV for item in group.items)


def test_token_is_masked_in_logs() -> None:
    assert mask_feed_path("GET /calendar/abc-DEF_123.ics?x=1") == "GET /calendar/[REDACTED].ics?x=1"
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4", "GET", "/calendar/sekret.ics", "1.1", 200), None,
    )  # fmt: skip
    MaskFeedTokenFilter().filter(record)
    assert "sekret" not in record.getMessage()


def test_audit_middleware_masks_the_path() -> None:
    from app.middleware.audit_log import AuditLogMiddleware

    class _Url:
        path = "/calendar/sekret.ics"
        query = ""

    class _Req:
        url = _Url()

    assert "sekret" not in AuditLogMiddleware._build_path_with_masked_query(object.__new__(AuditLogMiddleware), _Req())


def test_translations_match() -> None:
    from pathlib import Path

    base = Path(__file__).resolve().parent.parent / "frontend" / "translations"

    def keys(lang: str) -> set[str]:
        data = json.loads((base / f"{lang}.json").read_text(encoding="utf-8"))
        return {k for k in data if k.startswith("calendar_feed.") or k == "account.nav.calendar"}

    assert keys("en") and keys("en") == keys("de")
