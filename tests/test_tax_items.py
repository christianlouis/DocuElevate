"""Tax relevance (#1529): validation, storage rules, API scoping and scoring."""

import datetime as dt
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentRecipient, FileRecord, TaxItem
from app.tasks.extract_metadata_with_gpt import _store_tax
from app.utils.extraction_evaluation import score_tax
from app.utils.tax_categories import certain_category, normalize_category
from app.utils.tax_items import parse_tax, replace_ai_items
from app.utils.tribe_scope import ensure_document_scope

TODAY = dt.date(2026, 12, 19)


def _file(db: Session, owner: str = "alice", private: bool = False) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=f"h-{owner}-{db.query(FileRecord).count()}",
        original_filename="a.pdf",
        local_filename="a.pdf",
        document_title="Spende",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
    )
    if private:
        record.is_private = True
    db.add(record)
    db.commit()
    return record


def _raw(**over):
    return {"relevant": True, "year": 2026, "category": "donations", "amount_cents": 12000, **over}


def test_parse_accepts_a_good_answer_and_maps_aliases() -> None:
    assert parse_tax(_raw(), today=TODAY)["category"] == "donations"
    assert parse_tax(_raw(category="craftsman"), today=TODAY)["category"] == "household_services"
    assert normalize_category("Nope") is None


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "yes",
        {"relevant": False},
        _raw(relevant="true"),
        _raw(year=2027),  # in the future
        _raw(year=1800),
        _raw(year="abc"),
        _raw(year=None),
        _raw(category="holiday"),
    ],
)
def test_parse_drops_doubtful_answers(raw) -> None:
    assert parse_tax(raw, today=TODAY) is None


def test_parse_ignores_newsletters_and_bad_amounts() -> None:
    assert parse_tax(_raw(), {"kommunikationsart": "Newsletter"}, TODAY) is None
    assert parse_tax(_raw(amount_cents=-5), today=TODAY)["amount_cents"] is None


def test_parse_purpose_and_statements() -> None:
    assert parse_tax(_raw(category="travel", purpose="business"), today=TODAY)["purpose"] == "business"
    assert parse_tax(_raw(purpose="rental"), today=TODAY)["purpose"] is None  # only the person knows the property
    statement = {"kommunikationsart": "Kontoauszug"}
    assert parse_tax(_raw(category="business_expense"), statement, TODAY) is None
    assert parse_tax(_raw(category="capital_income"), statement, TODAY) is not None


def test_certain_documents_are_confirmed_and_others_only_suggested(db_session: Session) -> None:
    record = _file(db_session)
    replace_ai_items(db_session, record, parse_tax(_raw(), today=TODAY), {"document_type": "Invoice"})
    assert db_session.query(TaxItem).one().status == "suggested"
    replace_ai_items(db_session, record, parse_tax(_raw(), today=TODAY), {"document_type": "Spendenbescheinigung"})
    item = db_session.query(TaxItem).one()
    assert item.status == "confirmed" and item.person_owner_id == "alice"
    assert certain_category("x", "Lohnsteuerbescheinigung 2025") == "wage_statement"


def test_user_changes_survive_reprocessing(db_session: Session) -> None:
    record = _file(db_session)
    replace_ai_items(db_session, record, parse_tax(_raw(), today=TODAY))
    item = db_session.query(TaxItem).one()
    item.status, item.source = "rejected", "user"
    db_session.commit()
    assert replace_ai_items(db_session, record, parse_tax(_raw(), today=TODAY)) == 0
    assert db_session.query(TaxItem).one().status == "rejected"
    # A different category is a new suggestion; the old open suggestion is replaced, not duplicated.
    replace_ai_items(db_session, record, parse_tax(_raw(category="health"), today=TODAY))
    replace_ai_items(db_session, record, parse_tax(_raw(category="rental"), today=TODAY))
    assert sorted(i.category for i in db_session.query(TaxItem)) == ["donations", "rental"]
    replace_ai_items(db_session, record, None)  # no longer relevant: stale suggestion goes, user rows stay
    assert [i.category for i in db_session.query(TaxItem)] == ["donations"]


def test_recipients_get_their_own_item(db_session: Session) -> None:
    record = _file(db_session)
    for user in ("julia", "emma"):
        db_session.add(DocumentRecipient(file_id=record.id, user_id=user, tribe_id=record.tribe_id, reason="qr"))
    db_session.commit()
    replace_ai_items(db_session, record, parse_tax(_raw(), today=TODAY))
    assert sorted(i.person_owner_id for i in db_session.query(TaxItem)) == ["emma", "julia"]


def test_store_tax_is_quiet_without_output(db_session: Session) -> None:
    record = _file(db_session)
    _store_tax(record.id, {}, None)
    _store_tax(None, {}, _raw())
    assert db_session.query(TaxItem).count() == 0


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})


def test_api_manual_marking_works_without_ai(client: TestClient, db_session: Session, signed_in) -> None:
    record = _file(db_session)
    created = client.post(f"/api/files/{record.id}/tax-items", json={"category": "health", "tax_year": 2026})
    assert created.status_code == 201 and created.json()["status"] == "confirmed"
    assert client.post(f"/api/files/{record.id}/tax-items", json={"category": "x"}).status_code == 422
    body = client.get(f"/api/files/{record.id}/tax-items").json()
    assert len(body["items"]) == 1 and "health" in body["categories"]
    item_id = created.json()["id"]
    patched = client.patch(f"/api/tax-items/{item_id}", json={"category": "donations"})
    assert patched.json()["category"] == "donations" and patched.json()["source"] == "user"
    assert client.patch(f"/api/tax-items/{item_id}", json={"status": "bad"}).status_code == 422
    assert client.get("/api/tax-items", params={"year": 2026}).json()["total"] == 1
    assert client.delete(f"/api/tax-items/{item_id}").status_code == 204
    assert client.get("/api/tax-items").json()["total"] == 0


def test_other_members_cannot_see_or_change_my_items(client: TestClient, db_session: Session, signed_in) -> None:
    mine = _file(db_session, "bob", private=True)
    db_session.add(TaxItem(file_id=mine.id, owner_id="bob", tax_year=2026, category="health", status="confirmed"))
    db_session.commit()
    item_id = db_session.query(TaxItem).one().id
    assert client.get(f"/api/files/{mine.id}/tax-items").status_code == 404
    assert client.patch(f"/api/tax-items/{item_id}", json={"status": "rejected"}).status_code == 404
    assert client.delete(f"/api/tax-items/{item_id}").status_code == 404
    assert client.get("/api/tax-items").json()["total"] == 0


def test_scoring_reports_precision_and_recall_per_category() -> None:
    def case(gold, actual):
        return {"expected": {"tax": gold}, "actual": {"tax": actual}}

    report = score_tax(
        [
            case({"relevant": True, "year": 2026, "category": "donations"}, _raw()),
            case({"relevant": True, "year": 2026, "category": "health"}, _raw(category="donations")),
            case({"relevant": False}, _raw(category="rental")),
            case({"relevant": False}, {"relevant": False}),
        ]
    )
    assert report["per_category"]["donations"]["tp"] == 1 and report["per_category"]["donations"]["fp"] == 1
    assert report["per_category"]["health"]["fn"] == 1
    assert report["per_category"]["rental"]["fp"] == 1
    assert score_tax([{"expected": {}, "actual": {}}]) is None


def test_gold_cases_cover_every_category_and_negatives() -> None:
    path = Path(__file__).resolve().parent.parent / "app" / "evaluation" / "extraction_cases.json"
    gold = [
        c["expected"]["tax"] for c in json.loads(path.read_text(encoding="utf-8"))["cases"] if "tax" in c["expected"]
    ]
    relevant = [g for g in gold if g["relevant"]]
    assert len(relevant) >= 12 and len(gold) - len(relevant) >= 4
    from app.utils.tax_categories import categories

    assert {g["category"] for g in relevant} == set(categories()) - {"other"}


def test_translations_match() -> None:
    base = Path(__file__).resolve().parent.parent / "frontend" / "translations"

    def keys(lang: str) -> set[str]:
        data = json.loads((base / f"{lang}.json").read_text(encoding="utf-8"))
        return {k for k in data if k.startswith("tax.")}

    assert len(keys("en")) >= 20 and keys("en") == keys("de")
