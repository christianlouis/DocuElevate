"""Invoices a person wrote are income, not costs. Invented names and numbers only."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import tax_items as tax_api
from app.config import settings
from app.models import DocumentFact, FileRecord, RecipientProfile, TaxItem, Tribe, UserProfile
from app.tasks import extract_metadata_with_gpt as extract
from app.utils.own_invoices import correct_suggestions, is_bill_of_others, is_person, wrote_invoice
from app.utils.tax_items import replace_ai_items
from app.utils.tax_learning import look_again
from app.utils.tribe_scope import ensure_document_scope

ME = "Tine Muster-Beispiel"
OWN = {
    "kommunikationsart": "Rechnung",
    "document_type": "Rechnung",
    "absender": "Tine Beispiel",
    "correspondent": "Tine Beispiel",
    "empfaenger": "Gasthaus Krone GmbH",
    "title": "Rechnung für einen Quizabend",
}
BOUGHT = {**OWN, "absender": "Bürobedarf GmbH", "correspondent": "Bürobedarf", "empfaenger": "Tine Beispiel"}
COST = {"tax_year": 2026, "category": "business_expense", "purpose": "business", "amount_cents": 7501,
        "confidence": 80, "note": None}  # fmt: skip


def _doc(db: Session, metadata: dict, owner: str = "tine", number: int = 1) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(filehash=f"{owner}{number}", original_filename="a.pdf", local_filename="a", file_size=1,
                        owner_id=owner, tenant_id=tenant, tribe_id=tribe, ai_metadata=json.dumps(metadata))  # fmt: skip
    db.add(record)
    db.commit()
    return record


def _item(db: Session, record: FileRecord, **fields) -> TaxItem:
    values = {"category": "business_expense", "purpose": "business", "status": "suggested", "source": "ai", **fields}
    item = TaxItem(file_id=record.id, owner_id=record.owner_id, person_owner_id=record.owner_id, tax_year=2026,
                   share_percent=100, **values)  # fmt: skip
    db.add(item)
    db.commit()
    return item


@pytest.fixture
def tine(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    db_session.add(UserProfile(user_id="tine", display_name=ME))
    db_session.commit()
    return db_session


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Tine Muster-Beispiel", True),
        ("Tine Beispiel", True),
        ("Beispiel, Tine", True),
        ("Quizabende TINE MUSTER", True),
        ("Dr. Tine Muster", True),
        ("Jan Muster-Beispiel", False),  # somebody else in the household
        ("Tine Schmidt", False),
        ("Beispiel GmbH", False),
        ("Unknown", False),
        (None, False),
    ],
)
def test_names(text, expected) -> None:
    assert is_person(text, [ME]) is expected
    assert is_person(text, ["Muster-Beispiel, Tine"]) is expected


@pytest.mark.unit
def test_no_full_name_matches_nothing() -> None:
    assert not is_person("Tine", ["Tine"]) and not is_person("tine example com", ["tine@example.com"])
    assert not is_person("Tine Beispiel", []) and is_person("Tine Beispiel", ["Dr. Tine Beispiel"])


@pytest.mark.unit
def test_only_invoices_from_me_to_somebody_else() -> None:
    assert wrote_invoice(OWN, [ME])
    assert not wrote_invoice(BOUGHT, [ME])
    assert not wrote_invoice({**OWN, "empfaenger": ME}, [ME])  # the model took me for both
    assert not wrote_invoice({**OWN, "kommunikationsart": "Privater_Brief", "document_type": "Brief"}, [ME])


def test_own_invoice_becomes_income(tine: Session) -> None:
    own, bought = _doc(tine, OWN), _doc(tine, BOUGHT, number=2)
    replace_ai_items(tine, own, dict(COST), OWN)
    replace_ai_items(tine, bought, dict(COST), BOUGHT)
    found = {i.file_id: (i.category, i.purpose, i.status) for i in tine.query(TaxItem)}
    assert found[own.id] == ("business_income", "business", "suggested")
    assert found[bought.id] == ("business_expense", "business", "suggested")


def test_rent_stays_rent(tine: Session) -> None:
    record = _doc(tine, OWN)
    replace_ai_items(tine, record, {**COST, "category": "rental", "purpose": None}, OWN)
    assert tine.query(TaxItem).one().category == "rental"


def test_a_business_name_from_the_tribe_counts(tine: Session) -> None:
    metadata = {**OWN, "absender": "Quizfabrik Musterstadt", "correspondent": "Quizfabrik"}
    record = _doc(tine, metadata)
    tribe = tine.get(Tribe, record.tribe_id)
    tine.add(RecipientProfile(tribe_id=tribe.id, user_id="tine", label="Tine", aliases='["Quizfabrik Musterstadt"]'))
    tine.commit()
    replace_ai_items(tine, record, dict(COST), metadata)
    assert tine.query(TaxItem).one().category == "business_income"


def test_nobody_is_asked_to_pay_an_own_invoice(tine: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extract, "SessionLocal", lambda: tine)
    own, bought = int(_doc(tine, OWN).id), int(_doc(tine, BOUGHT, number=2).id)
    raw = [
        {"kind": "payment_due", "due_date": "2099-07-23", "amount_cents": 7501, "currency": "EUR", "label": "Zahlen"}
    ]
    extract._store_facts(own, OWN, raw)
    extract._store_facts(bought, BOUGHT, raw)
    assert [f.file_id for f in tine.query(DocumentFact)] == [bought]


BILL = {**OWN, "document_type": "Nebenkostenabrechnung", "title": "Nebenkosten- und Heizkostenabrechnung 2024",
        "empfaenger": "Eheleute Schmidt"}  # fmt: skip
HOUSEHOLD = {**COST, "category": "household_services", "purpose": None}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("recipient", "expected"),
    [
        ("Eheleute Schmidt", True),
        ("Jan Muster-Beispiel", False),  # a relative: the person may do their tax return
        ("Tine Beispiel", False),
        ("Tine Beispiel und Jan Schmidt", False),
        ("Familie Beispiel", False),  # may be me: the person decides
        ("Unknown", False),
        (None, False),
    ],
)
def test_a_utility_bill_counts_for_its_recipient(recipient, expected) -> None:
    bill = {**BILL, "empfaenger": recipient}
    assert is_bill_of_others(bill, [ME], "household_services") is expected
    assert not is_bill_of_others(bill, [ME], "rental") and not is_bill_of_others(bill, [], "household_services")
    assert not is_bill_of_others({**OWN, "empfaenger": recipient}, [ME], "household_services")


@pytest.mark.parametrize("category", ["household_services", "other", "business_expense"])
def test_a_bill_to_tenants_is_no_cost_and_no_business_income(tine: Session, category: str) -> None:
    mine = {**BILL, "absender": "Hausverwaltung GmbH", "correspondent": "Hausverwaltung", "empfaenger": ME}
    sent, got = _doc(tine, BILL), _doc(tine, mine, number=2)
    replace_ai_items(tine, sent, {**HOUSEHOLD, "category": category}, BILL)
    replace_ai_items(tine, got, {**HOUSEHOLD, "category": category}, mine)
    assert [(i.file_id, i.category) for i in tine.query(TaxItem)] == [(got.id, category)]


def test_old_suggestions_on_bills_of_others_are_rejected(
    client: TestClient, tine: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tax_api, "queue_sidecar_refresh", lambda *a, **k: None)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "tine"})
    sent = _item(tine, _doc(tine, BILL), category="household_services")
    mine = _item(tine, _doc(tine, {**BILL, "empfaenger": ME}, number=2), category="household_services")
    cleaner = _item(tine, _doc(tine, OWN, number=3), category="household_services")
    assert client.post("/api/tax-items/own-invoices", json={}).json()["file_ids"] == [sent.file_id]
    client.post("/api/tax-items/own-invoices", json={"apply": True})
    tine.expire_all()
    assert [i.status for i in (sent, mine, cleaner)] == ["rejected", "suggested", "suggested"]
    assert {i.category for i in (sent, mine, cleaner)} == {"household_services"}


def test_correcting_old_suggestions(client: TestClient, tine: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tax_api, "queue_sidecar_refresh", lambda *a, **k: None)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "tine"})
    tine.add(UserProfile(user_id="jan", display_name="Tine Beispiel"))
    wrong = _item(tine, _doc(tine, OWN))
    kept = [
        _item(tine, _doc(tine, OWN, number=2), status="confirmed", source="user"),
        _item(tine, _doc(tine, BOUGHT, number=3)),
        _item(tine, _doc(tine, OWN, owner="jan")),  # another user's document
    ]
    tine.add(DocumentFact(file_id=wrong.file_id, owner_id="tine", kind="payment_due", label="Zahlen", status="open",
                          source="ai"))  # fmt: skip
    tine.commit()

    dry = client.post("/api/tax-items/own-invoices", json={}).json()
    assert dry == {"dry_run": True, "documents": 1, "file_ids": [wrong.file_id]}
    tine.expire_all()
    assert wrong.category == "business_expense"

    assert client.post("/api/tax-items/own-invoices", json={"apply": True}).json()["documents"] == 1
    tine.expire_all()
    assert (wrong.category, wrong.status) == ("business_income", "suggested")
    assert {item.category for item in kept} == {"business_expense"}
    assert tine.query(DocumentFact).one().status == "dismissed"
    assert client.post("/api/tax-items/own-invoices", json={"apply": True}).json()["documents"] == 0


@pytest.mark.unit
def test_older_answers_do_not_make_an_own_invoice_a_cost(tine) -> None:
    """Own invoices were confirmed as costs before the app knew income; the learned rule must not bring that back."""
    for number in (1, 2):
        _item(tine, _doc(tine, OWN, number=number), status="confirmed", source="user")
    record = _doc(tine, OWN, number=3)
    assert replace_ai_items(tine, record, COST, OWN) == 1
    assert tine.query(TaxItem).filter_by(file_id=record.id).one().category == "business_income"

    learned = _doc(tine, OWN, number=4)
    item = _item(tine, learned, category="work_expenses", first_category="business_expense", advice="answers")
    assert correct_suggestions(tine, [(item, learned)], apply=True) == [learned.id]
    look_again(tine, "tine", "tine")
    tine.commit()
    assert (item.category, item.first_category, item.advice) == ("business_income", None, None)
