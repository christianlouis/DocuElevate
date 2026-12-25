"""How often the AI was right on a person's own documents (#1932)."""

from __future__ import annotations

import datetime as dt
import importlib
import json
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    DocumentFact,
    DocumentReviewItem,
    FileProcessingStep,
    FileRecord,
    MetadataCorrection,
    TribeMembership,
)
from app.utils import metadata_learning, trash
from app.utils.correction_statistics import correction_statistics, untouched_percent

pytestmark = pytest.mark.integration

AI = {
    "title": "Rechnung",
    "absender": "Stadtwerke",
    "tags": ["Strom"],
    "filename": "2026-11-03_Rechnung",
    "monetary_amounts": ["84,20 EUR"],
}
TODAY = dt.date(2026, 12, 25)


@pytest.fixture(autouse=True)
def tribe(db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Alice and Bob share a Tribe, learning is off."""
    monkeypatch.setattr(settings, "metadata_learn_from_corrections", False)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "vector_index_enabled", False)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    for user in ("alice", "bob"):
        db_session.add(TribeMembership(tenant_id="t", tribe_id="family", user_id=user))
    db_session.commit()


def _as(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})


def _doc(db: Session, owner: str = "alice", *, arrived: str = "2026-12-10", read: bool = True, **metadata) -> int:
    record = FileRecord(
        owner_id=owner,
        tenant_id="t",
        tribe_id="family",
        filehash=f"h{db.query(FileRecord).count()}",
        file_size=1,
        local_filename="x.pdf",
        original_filename="x.pdf",
        ai_metadata=json.dumps({**AI, **metadata}),
        created_at=dt.datetime.fromisoformat(arrived).replace(tzinfo=dt.timezone.utc),
    )
    db.add(record)
    db.flush()
    if read:
        db.add(FileProcessingStep(file_id=record.id, step_name="extract_metadata_with_gpt", status="success"))
    db.commit()
    return int(record.id)


def _change(client: TestClient, file_id: int, **values) -> None:
    assert client.patch(f"/api/files/{file_id}/metadata", json=values).status_code == 200


def _stats(db: Session) -> dict:
    return correction_statistics(db, SimpleNamespace(), today=TODAY)


def _stored(db: Session) -> list[tuple[str, str, str]]:
    return [(c.field, c.ai_value, c.user_value) for c in db.query(MetadataCorrection).order_by(MetadataCorrection.id)]


def test_counts_per_month_and_field(client: TestClient, db_session: Session, monkeypatch):
    _as(monkeypatch, "alice")
    december = [_doc(db_session) for _ in range(3)]
    november = _doc(db_session, arrived="2026-11-30")
    _doc(db_session, read=False)  # imported with its data, the AI never read it
    _doc(db_session, arrived="2025-12-31")  # older than the twelve months shown
    _change(client, december[0], title="Strom", absender="SWM")
    _change(client, december[0], title="Strom 2026")  # the same field again
    _change(client, november, title="Gas")
    stats = _stats(db_session)
    assert (stats["read"], stats["corrected"], stats["untouched_percent"]) == (4, 2, 50)
    assert [(m["year"], m["month"], m["read"], m["corrected"]) for m in stats["months"]] == [
        (2026, 12, 3, 1),
        (2026, 11, 1, 1),
    ]
    assert stats["fields"] == [{"field": "title", "documents": 2}, {"field": "absender", "documents": 1}]


def test_share_is_never_rounded_up_to_everything():
    assert untouched_percent(1000, 1) == 99
    assert untouched_percent(1000, 0) == 100
    assert untouched_percent(0, 0) is None


def test_date_and_amount_are_compared_with_what_the_ai_read(client: TestClient, db_session: Session, monkeypatch):
    _as(monkeypatch, "alice")
    file_id = _doc(db_session)
    _change(client, file_id, date="2026-11-04", betrag="90")
    assert _stored(db_session) == [("date", "2026-11-03", "2026-11-04"), ("betrag", "84.20 EUR", "90.00 EUR")]
    _change(client, file_id, date="2026-11-03", betrag="")
    assert _stored(db_session) == []


def test_amount_of_the_only_payment_is_what_the_ai_read(client: TestClient, db_session: Session, monkeypatch):
    _as(monkeypatch, "alice")
    file_id = _doc(db_session, monetary_amounts=[])
    db_session.add(
        DocumentFact(
            file_id=file_id,
            owner_id="alice",
            kind="payment_due",
            due_date=dt.date(2026, 12, 31),
            amount_cents=8420,
            currency="EUR",
            status="open",
            source="ai",
            label="Payment",
        )
    )
    db_session.commit()
    _change(client, file_id, betrag="90")
    assert _stored(db_session) == [("betrag", "84.20 EUR", "90.00 EUR")]


def test_taking_a_correction_back_removes_it_from_the_count(client: TestClient, db_session: Session, monkeypatch):
    _as(monkeypatch, "alice")
    file_id = _doc(db_session)
    _change(client, file_id, title="Falsch")
    assert _stats(db_session)["corrected"] == 1
    _change(client, file_id, title="Rechnung")
    assert _stats(db_session)["corrected"] == 0


def test_a_second_user_sees_only_own_figures(client: TestClient, db_session: Session, monkeypatch):
    mine, theirs = _doc(db_session), _doc(db_session, "bob")
    _as(monkeypatch, "alice")
    _change(client, mine, title="Strom")
    assert (_stats(db_session)["read"], _stats(db_session)["corrected"]) == (1, 1)
    _as(monkeypatch, "bob")
    stats = _stats(db_session)
    assert (stats["read"], stats["corrected"], stats["fields"]) == (1, 0, [])
    _change(client, theirs, absender="SWM")
    assert _stats(db_session)["fields"] == [{"field": "absender", "documents": 1}]
    _as(monkeypatch, "stranger")
    assert _stats(db_session)["read"] == 0


def test_the_review_page_records_corrections_too(client: TestClient, db_session: Session, monkeypatch):
    _as(monkeypatch, "alice")
    item = DocumentReviewItem(file_id=_doc(db_session), reason="low", confidence_score=20, status="pending")
    db_session.add(item)
    db_session.commit()
    answer = client.post(f"/api/review-queue/{item.id}/resolve", json={"metadata": {"title": "Strom"}})
    assert answer.status_code == 200
    assert _stored(db_session) == [("title", "Rechnung", "Strom")]


def test_tagging_many_documents_is_sorting_and_not_a_correction(client: TestClient, db_session: Session, monkeypatch):
    _as(monkeypatch, "alice")
    file_id = _doc(db_session)
    answer = client.post("/api/files/bulk-tag", json={"file_ids": [file_id], "tags": ["2026"], "mode": "add"})
    assert answer.status_code == 200
    assert _stored(db_session) == []


def test_deleting_a_document_removes_its_corrections(client: TestClient, db_session: Session, monkeypatch):
    monkeypatch.setattr("app.utils.meilisearch_client.delete_document", lambda file_id: True)
    _as(monkeypatch, "alice")
    gone, kept = _doc(db_session), _doc(db_session)
    _change(client, gone, title="A")
    _change(client, kept, title="B")
    record = db_session.get(FileRecord, gone)
    trash.move_to_trash(db_session, [record], "alice")
    assert (_stats(db_session)["read"], _stats(db_session)["corrected"]) == (1, 1)  # the trash does not count
    trash.delete_permanently(db_session, [record])
    assert [c.file_id for c in db_session.query(MetadataCorrection)] == [kept]


def test_amounts_and_earlier_corrections_are_no_examples(db_session: Session, monkeypatch):
    monkeypatch.setattr(settings, "metadata_learn_from_corrections", True)
    common = {"owner_id": "alice", "correspondent": "Stadtwerke", "correspondent_key": "stadtwerke"}
    db_session.add(MetadataCorrection(field="betrag", ai_value="1.00 EUR", user_value="2.00 EUR", **common))
    db_session.add(MetadataCorrection(field="title", ai_value=None, user_value=None, **common))
    db_session.commit()
    assert metadata_learning.examples_for(db_session, "alice", "Stadtwerke") == []


@pytest.mark.parametrize(
    ("language", "nothing", "share", "field"),
    [
        ("en", "there is no hit rate", "corrected nothing on 50 %", "Sender"),
        ("de", "noch keine Trefferquote", "Bei 50 % deiner Dokumente", "Absender"),
    ],
)
def test_page_says_what_the_figure_means(
    client: TestClient, db_session: Session, monkeypatch, language, nothing, share, field
):
    _as(monkeypatch, "alice")
    today = dt.date.today().isoformat()
    file_id = _doc(db_session, arrived=today)
    _doc(db_session, arrived=today)
    headers = {"Accept-Language": language}
    page = client.get("/account/accuracy", headers=headers)
    assert page.status_code == 200
    assert nothing in page.text
    assert "100 %" not in page.text
    _change(client, file_id, absender="SWM")
    text = client.get("/account/accuracy", headers=headers).text
    assert share in text
    assert field in text


def test_migration_counts_earlier_corrections_and_can_be_undone(db_session: Session):
    migration = importlib.import_module("migrations.versions.176_earlier_corrections")
    edited = {"edited_fields": ["title", "absender", "invented"], "edited_at": "2026-12-01T10:00:00+00:00"}
    file_id = _doc(db_session, **edited)
    _doc(db_session, edited_fields="broken")
    db_session.add(MetadataCorrection(owner_id="alice", file_id=file_id, field="title", ai_value="", user_value="X"))
    db_session.commit()
    connection = db_session.connection()
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        rows = connection.execute(
            sa.select(MetadataCorrection.field, MetadataCorrection.owner_id, MetadataCorrection.ai_value).order_by(
                MetadataCorrection.field
            )
        ).all()
        assert [tuple(row) for row in rows] == [("absender", "alice", None), ("title", "alice", "")]
        migration.downgrade()
    assert _stored(db_session) == [("title", "", "X")]
