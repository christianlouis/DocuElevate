"""The "what is coming up" list (#1524): scoping, groups, tile count, cache invalidation and the pages."""

import datetime as dt
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentFact, FileRecord
from app.utils.tribe_scope import ensure_document_scope
from app.utils.upcoming import group_for, upcoming_count, upcoming_list

TODAY = dt.date(2026, 12, 19)
_TRANSLATIONS = Path(__file__).resolve().parent.parent / "frontend" / "translations"


def _file(db: Session, owner: str = "alice", private: bool = False) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=f"h-{owner}-{db.query(FileRecord).count()}",
        original_filename="a.pdf",
        local_filename="a.pdf",
        document_title="Letter",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        ai_metadata=json.dumps({"correspondent": "Stadtwerke"}),
    )
    if private:
        record.is_private = True
    db.add(record)
    db.commit()
    return record


def _fact(
    db: Session, record: FileRecord, due: dt.date | None, status: str = "open", label: str = "Pay"
) -> DocumentFact:
    fact = DocumentFact(
        file_id=record.id,
        owner_id=record.owner_id,
        kind="deadline",
        due_date=due,
        label=label,
        status=status,
        source="ai",
    )
    db.add(fact)
    db.commit()
    return fact


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    monkeypatch.setattr("app.utils.start_page.cache_get", lambda key: None)
    monkeypatch.setattr("app.utils.start_page.cache_set", lambda *args, **kwargs: None)
    monkeypatch.setattr("app.utils.upcoming.cache_get", lambda key: None)
    monkeypatch.setattr("app.utils.upcoming.cache_set", lambda *args, **kwargs: None)


def test_groups() -> None:
    assert group_for(None, TODAY) == "undated"
    assert group_for(TODAY - dt.timedelta(days=1), TODAY) == "overdue"
    assert group_for(TODAY, TODAY) == "this_week"
    assert group_for(TODAY + dt.timedelta(days=7), TODAY) == "this_week"
    assert group_for(dt.date(2026, 12, 30), TODAY) == "this_month"
    assert group_for(dt.date(2027, 1, 5), TODAY) == "later"


@pytest.mark.usefixtures("signed_in")
def test_list_is_sorted_grouped_and_scoped(client: TestClient, db_session: Session) -> None:
    mine = _file(db_session)
    other = _file(db_session, owner="bob")
    _fact(db_session, mine, dt.date(2027, 3, 1), label="later")
    _fact(db_session, mine, None, label="undated")
    _fact(db_session, mine, dt.date(2020, 1, 1), label="overdue")
    _fact(db_session, mine, dt.date(2027, 3, 5), status="done", label="finished")
    _fact(db_session, other, dt.date(2027, 3, 1), label="bobs")
    body = client.get("/api/facts").json()
    assert [item["label"] for item in body["items"]] == ["overdue", "later", "undated"]
    assert [group["key"] for group in body["groups"]] == ["overdue", "later", "undated"]
    assert body["items"][0]["document"] == {"id": mine.id, "title": "Letter", "correspondent": "Stadtwerke"}
    done = client.get("/api/facts", params={"status": "done"}).json()
    assert [item["label"] for item in done["items"]] == ["finished"]
    assert client.get("/api/facts", params={"status": "nope"}).status_code == 422


@pytest.mark.usefixtures("signed_in")
def test_until_keeps_overdue_and_drops_undated(client: TestClient, db_session: Session) -> None:
    record = _file(db_session)
    _fact(db_session, record, dt.date(2020, 1, 1), label="overdue")
    _fact(db_session, record, dt.date(2027, 6, 1), label="far")
    _fact(db_session, record, None, label="undated")
    body = client.get("/api/facts", params={"until": "2027-01-01"}).json()
    assert [item["label"] for item in body["items"]] == ["overdue"]


@pytest.mark.usefixtures("signed_in")
def test_paging(client: TestClient, db_session: Session) -> None:
    record = _file(db_session)
    for day in range(1, 6):
        _fact(db_session, record, dt.date(2027, 1, day), label=f"f{day}")
    page = client.get("/api/facts", params={"limit": 2, "offset": 2}).json()
    assert page["total"] == 5
    assert [item["label"] for item in page["items"]] == ["f3", "f4"]


@pytest.mark.usefixtures("signed_in")
def test_private_documents_of_other_members_stay_hidden(client: TestClient, db_session: Session) -> None:
    secret = _file(db_session, owner="bob", private=True)
    _fact(db_session, secret, dt.date(2027, 1, 1), label="secret")
    assert client.get("/api/facts").json()["total"] == 0


@pytest.mark.usefixtures("signed_in")
def test_tile_count_equals_the_list_for_the_same_window(client: TestClient, db_session: Session) -> None:
    from starlette.requests import Request

    record = _file(db_session)
    _fact(db_session, record, TODAY - dt.timedelta(days=3))
    _fact(db_session, record, TODAY + dt.timedelta(days=14))
    _fact(db_session, record, TODAY + dt.timedelta(days=15))
    _fact(db_session, record, None)
    _fact(db_session, record, TODAY, status="done")
    request = Request({"type": "http", "headers": [], "session": {}})
    count = upcoming_count(db_session, request, "alice", today=TODAY)
    listed = upcoming_list(db_session, request, "alice", until=TODAY + dt.timedelta(days=14), today=TODAY)
    assert count == listed["total"] == 2


@pytest.mark.usefixtures("signed_in")
def test_a_fact_change_invalidates_the_tile_count(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str | None] = []
    monkeypatch.setattr("app.api.facts.invalidate_upcoming_counts", seen.append)
    record = _file(db_session)
    fact = _fact(db_session, record, TODAY)
    client.patch(f"/api/facts/{fact.id}", json={"status": "done"})
    assert "alice" in seen


@pytest.mark.usefixtures("signed_in")
def test_editing_marks_the_fact_as_the_users_own(client: TestClient, db_session: Session) -> None:
    record = _file(db_session)
    fact = _fact(db_session, record, TODAY)
    out = client.patch(f"/api/facts/{fact.id}", json={"due_date": "2027-02-02"}).json()
    assert out["source"] == "user"


@pytest.mark.usefixtures("signed_in")
def test_pages_render(client: TestClient, db_session: Session) -> None:
    page = client.get("/upcoming")
    assert page.status_code == 200
    assert "upcomingPage(" in page.text
    record = _file(db_session)
    summary = client.get(f"/files/{record.id}")
    assert summary.status_code == 200
    assert "documentFacts(" in summary.text


@pytest.mark.usefixtures("signed_in")
def test_start_page_tile_shows_only_with_something_due(client: TestClient, db_session: Session) -> None:
    assert 'href="/upcoming"' not in client.get("/").text
    record = _file(db_session)
    _fact(db_session, record, dt.date.today())
    assert 'href="/upcoming"' in client.get("/").text


def test_translations_have_the_same_keys() -> None:
    def keys(lang: str) -> set[str]:
        data = json.loads((_TRANSLATIONS / f"{lang}.json").read_text(encoding="utf-8"))
        return {key for key in data if key.startswith("upcoming.") or key.startswith("index.upcoming")}

    assert keys("en") and keys("en") == keys("de")
