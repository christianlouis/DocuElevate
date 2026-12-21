"""Contracts and fixed costs (#1531): matching, price history, monthly total, cancel-by dates and scoping."""

import datetime as dt

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Contract, ContractDocument, ContractPrice, DocumentFact, FileRecord
from app.utils.contracts import attach_document, monthly_total, next_cancel_dates, provider_key


def _doc(db: Session, name: str, owner: str = "alice", facts: list[dict] | None = None) -> FileRecord:
    record = FileRecord(
        filehash=f"h-{name}",
        original_filename=f"{name}.pdf",
        local_filename=f"{name}.pdf",
        owner_id=owner,
        file_size=1,
    )
    db.add(record)
    db.commit()
    for fact in facts or []:
        db.add(DocumentFact(file_id=record.id, owner_id=owner, label="x", source="ai", **fact))
    db.commit()
    return record


def _meta(reference: str | None, provider: str = "Muster Versicherung AG", kind: str = "Vertrag") -> dict:
    return {
        "correspondent": provider,
        "reference_number": reference,
        "kommunikationsart": kind,
        "document_type": "Insurance policy",
    }


@pytest.mark.integration
def test_same_provider_and_reference_end_in_one_contract(db_session: Session) -> None:
    first = attach_document(db_session, _doc(db_session, "policy"), _meta("VS-123 456"))
    second = attach_document(
        db_session, _doc(db_session, "letter"), _meta("vs123456", provider="Muster Versicherung", kind="Sonstiges")
    )
    other = attach_document(db_session, _doc(db_session, "other"), _meta("VS-999"))
    again = attach_document(
        db_session, db_session.query(FileRecord).filter_by(filehash="h-policy").one(), _meta("VS-123 456")
    )
    db_session.commit()

    assert first is not None and second is not None and other is not None
    assert first.id == second.id == again.id and other.id != first.id
    assert db_session.query(ContractDocument).filter_by(contract_id=first.id).count() == 2
    assert first.status == "suggested"


@pytest.mark.integration
def test_no_contract_without_reference_or_across_providers_or_from_plain_letters(db_session: Session) -> None:
    assert attach_document(db_session, _doc(db_session, "a"), _meta(None)) is None
    attach_document(db_session, _doc(db_session, "b"), _meta("123"))
    other_provider = attach_document(db_session, _doc(db_session, "c"), _meta("123", provider="Stadtwerke"))
    plain = attach_document(
        db_session,
        _doc(db_session, "d"),
        {"correspondent": "Bank", "reference_number": "9", "kommunikationsart": "Brief"},
    )
    db_session.commit()
    assert db_session.query(Contract).count() == 2 and plain is None
    assert other_provider is not None and other_provider.provider_key == provider_key("Stadtwerke")


@pytest.mark.integration
def test_price_notice_updates_price_and_keeps_history(db_session: Session) -> None:
    contract = attach_document(db_session, _doc(db_session, "policy"), _meta("K-1"))
    contract.price_cents, contract.currency, contract.period = 3999, "EUR", "month"
    db_session.commit()
    notice = _doc(
        db_session,
        "notice",
        facts=[{"kind": "price_change", "due_date": dt.date(2026, 4, 1), "amount_cents": 4499, "currency": "EUR"}],
    )
    attach_document(db_session, notice, _meta("K-1", kind="Sonstiges"))
    db_session.commit()

    history = db_session.query(ContractPrice).filter_by(contract_id=contract.id).one()
    assert contract.price_cents == 4499
    assert history.price_cents == 3999 and history.valid_until == dt.date(2026, 3, 31) and history.file_id == notice.id


@pytest.mark.unit
def test_monthly_total_normalises_periods() -> None:
    contracts = [
        Contract(status="active", price_cents=1000, period="month"),
        Contract(status="active", price_cents=3000, period="quarter"),
        Contract(status="active", price_cents=12000, period="year"),
        Contract(status="active", price_cents=600, period="half_year"),
        Contract(status="suggested", price_cents=99999, period="month"),
        Contract(status="ended", price_cents=99999, period="month"),
        Contract(status="active", price_cents=None, period="month"),
    ]
    assert monthly_total(contracts) == 1000 + 1000 + 1000 + 100


@pytest.mark.unit
def test_next_cancel_dates_are_the_next_three_active_ones() -> None:
    today = dt.date(2026, 12, 21)
    dates = [dt.date(2027, 3, 1), dt.date(2026, 12, 1), dt.date(2027, 1, 15), dt.date(2027, 2, 1), dt.date(2027, 6, 1)]
    contracts = [Contract(id=i, status="active", cancel_by=d) for i, d in enumerate(dates)]
    contracts.append(Contract(id=99, status="suggested", cancel_by=dt.date(2026, 12, 24)))
    assert [c.cancel_by for c in next_cancel_dates(contracts, today)] == [
        dt.date(2027, 1, 15),
        dt.date(2027, 2, 1),
        dt.date(2027, 3, 1),
    ]


@pytest.fixture
def as_user(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)

    def login(user: str) -> None:
        monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})

    return login


@pytest.mark.integration
def test_api_confirm_edit_merge_and_cancel_fact(client: TestClient, db_session: Session, as_user) -> None:
    one = attach_document(db_session, _doc(db_session, "p1"), _meta("A-1"))
    two = attach_document(db_session, _doc(db_session, "p2"), _meta("A-2"))
    db_session.commit()
    as_user("alice")

    confirmed = client.patch(
        f"/api/contracts/{one.id}",
        json={
            "status": "active",
            "price_cents": 2400,
            "currency": "eur",
            "period": "quarter",
            "cancel_by": "2027-02-01",
        },
    ).json()
    merged = client.post(f"/api/contracts/{one.id}/merge", json={"other_id": two.id}).json()
    listing = client.get("/api/contracts").json()

    assert confirmed["status"] == "active" and confirmed["monthly_cents"] == 800 and confirmed["currency"] == "EUR"
    assert len(merged["documents"]) == 2 and db_session.get(Contract, two.id) is None
    assert listing["monthly_total_cents"] == 800
    fact = db_session.query(DocumentFact).filter_by(kind="cancel_by").one()
    assert fact.due_date == dt.date(2027, 2, 1) and fact.source == "user"
    assert client.patch(f"/api/contracts/{one.id}", json={"period": "weekly"}).status_code == 422


@pytest.mark.integration
def test_other_users_never_see_or_change_a_contract(client: TestClient, db_session: Session, as_user) -> None:
    mine = attach_document(db_session, _doc(db_session, "mine"), _meta("M-1"))
    theirs = attach_document(db_session, _doc(db_session, "theirs", owner="bob"), _meta("M-1"))
    db_session.commit()
    assert mine.id != theirs.id  # the same number at another owner is another contract

    as_user("bob")
    listing = client.get("/api/contracts").json()
    assert [c["id"] for c in listing["contracts"]] == [theirs.id]
    assert client.patch(f"/api/contracts/{mine.id}", json={"status": "ended"}).status_code == 404
    assert client.post(f"/api/contracts/{theirs.id}/merge", json={"other_id": mine.id}).status_code == 404
    db_session.refresh(mine)
    assert mine.status == "suggested"


@pytest.mark.integration
def test_contracts_page_renders(client: TestClient, as_user) -> None:
    as_user("alice")
    response = client.get("/contracts")
    assert response.status_code == 200 and "contractsPage" in response.text


@pytest.mark.integration
def test_metadata_extraction_suggests_the_contract(db_session: Session) -> None:
    from unittest.mock import patch

    from app.tasks.extract_metadata_with_gpt import _store_facts

    record = _doc(db_session, "new-policy")
    raw = [{"kind": "cancel_by", "due_date": "2030-09-30", "label": "Kündigen bis", "confidence": 90}]
    with (
        patch("app.tasks.extract_metadata_with_gpt.SessionLocal", return_value=db_session),
        patch.object(db_session, "close"),
    ):
        _store_facts(record.id, _meta("P-77"), raw)

    contract = db_session.query(Contract).one()
    assert contract.reference == "P-77" and contract.cancel_by == dt.date(2030, 9, 30)
