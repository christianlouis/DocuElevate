"""Contracts and fixed costs (#1531): matching, price history, monthly total, cancel-by dates and scoping."""

import datetime as dt
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Contract, ContractDocument, ContractPrice, DocumentFact, FileRecord
from app.utils.contracts import (
    attach_document,
    is_contract_document,
    monthly_total,
    next_cancel_dates,
    provider_key,
    same_contract,
)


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
    assert len(merged["documents"]) == 2 and [one["id"] for one in merged["merged"]] == [two.id]
    assert [one["id"] for one in listing["contracts"]] == [one.id]
    db_session.refresh(two)
    assert two.status == "merged" and two.merged_into_id == one.id
    for call in (
        client.patch(f"/api/contracts/{two.id}", json={"status": "active"}),
        client.post(f"/api/contracts/{two.id}/merge", json={"other_id": one.id}),
        client.post(f"/api/contracts/{one.id}/unmerge"),
    ):
        assert call.status_code == 404  # only the way back is left, and only for the merged one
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


@pytest.mark.unit
@pytest.mark.parametrize(
    "kind",
    [
        "Online train ticket",
        "Online-Bahnticket",
        "Fahrkarte",
        "Museum admission ticket",
        "Brewery tour voucher",
        "Gutschein",
        "Fahrgastrechte-Entschädigung und Gutsche",
        "Gift Card",
        "Geschenkkarte",
    ],
)
def test_tickets_and_vouchers_are_no_contracts(kind: str) -> None:
    facts = [DocumentFact(kind="cancel_by", due_date=dt.date(2027, 1, 1))]
    assert not is_contract_document({"document_type": kind, "kommunikationsart": "Vertrag"}, facts)


@pytest.mark.unit
@pytest.mark.parametrize(
    "kind",
    [
        "Vertrag über ein Deutschlandticket",
        "Deutschlandticket",
        "Season ticket",
        "Ticket insurance policy",
        "Mietvertrag mit Gutschein",
        "Service contract with voucher",
        "Gutschrift",
        "Stromliefervertrag",
    ],
)
def test_real_contracts_that_mention_a_ticket_or_voucher_stay(kind: str) -> None:
    assert is_contract_document({"document_type": kind, "kommunikationsart": "Vertrag"}, [])


def _row(id_: int, number: str | None, **values) -> Contract:
    fields = {"owner_id": "alice", "provider_key": "muster", "status": "suggested", "source": "ai", **values}
    return Contract(id=id_, reference_key=number, **fields)


@pytest.mark.unit
def test_same_contract_finds_the_number_with_and_without_letters_only() -> None:
    twins = same_contract([_row(1, "l1234567"), _row(2, "1234567")])
    assert {k: v.id for k, v in twins.items()} == {2: 1}
    confirmed = same_contract([_row(1, "l1234567"), _row(2, "1234567", status="active")])
    assert {k: v.id for k, v in confirmed.items()} == {1: 2}

    apart = [
        [_row(1, "l1234567"), _row(2, "k1234567")],  # two letters: may be two contracts
        [_row(1, "l1234567"), _row(2, "1234568")],
        [_row(1, "a1"), _row(2, "1")],  # too short to mean anything
        [_row(1, "l1234567"), _row(2, "1234567", provider_key="other")],
        [_row(1, "l1234567"), _row(2, "1234567", owner_id="bob")],
        [_row(1, "l1234567"), _row(2, "1234567", status="ended")],
        [_row(1, "l1234567"), _row(2, "1234567", status="dismissed")],
    ]
    assert all(same_contract(rows) == {} for rows in apart)


@pytest.mark.integration
def test_listing_only_hints_and_a_merge_keeps_both_numbers(client: TestClient, db_session: Session, as_user) -> None:
    metas = [_meta("L 1234567"), _meta("1234567")]
    docs = [_doc(db_session, "with"), _doc(db_session, "without")]
    for doc, meta in zip(docs, metas, strict=True):
        doc.ai_metadata = json.dumps(meta)
    one, two = (attach_document(db_session, d, m) for d, m in zip(docs, metas, strict=True))
    db_session.commit()
    keep_id, other_id = one.id, two.id
    as_user("alice")

    rows = {c["id"]: c for c in client.get("/api/contracts").json()["contracts"]}
    assert len(rows) == 2 and rows[keep_id]["same_as"] is None
    assert rows[other_id]["same_as"] == {
        "id": keep_id,
        "name": None,
        "provider": "Muster Versicherung AG",
        "reference": "L 1234567",
    }

    assert client.post(f"/api/contracts/{keep_id}/merge", json={"other_id": other_id}).status_code == 200
    db_session.expire_all()
    later = attach_document(db_session, _doc(db_session, "later"), _meta("1234567"))
    db_session.commit()
    assert later.id == keep_id and db_session.query(Contract).filter(Contract.status != "merged").count() == 1


@pytest.mark.unit
def test_same_contract_finds_one_contract_under_two_providers() -> None:
    club = {"category": "membership", "name": "Mitgliedschaft Seeverein"}
    twins = [
        [_row(1, None, **club, price_cents=800), _row(2, None, **club, provider_key="other", price_cents=800)],
        [_row(1, None, **club), _row(2, "77123", **club, provider_key="musterev")],
        [_row(1, "77123", **club), _row(2, "77123", category="membership", name="Seeverein", provider_key="other")],
    ]
    assert all(list(same_contract(rows)) == [2] for rows in twins)

    power = {"category": "energy", "name": "Strom Seeweg"}
    apart = [
        [_row(1, None, **club), _row(2, None, **club, provider_key="other")],  # only the name
        [_row(1, "77123", **club, price_cents=800), _row(2, "77124", **club, price_cents=800)],
        [_row(1, "77123", **power), _row(2, "77123", category="energy", name="Wasser Hof")],  # a customer number
        [_row(1, "77123", **power, project_id=1), _row(2, "77123", **power, project_id=2)],
        [_row(1, "77123", **power), _row(2, "77123", category="service", name="Strom Seeweg")],
    ]
    assert all(same_contract(rows) == {} for rows in apart)


@pytest.mark.integration
def test_a_merge_can_be_undone(client: TestClient, db_session: Session, as_user) -> None:
    keep = attach_document(db_session, _doc(db_session, "p1"), _meta("A-1"))
    other = attach_document(db_session, _doc(db_session, "p2"), _meta("A-2"))
    other.status, other.price_cents, other.period, other.start_date = "active", 900, "month", dt.date(2024, 1, 1)
    db_session.add(ContractPrice(contract_id=other.id, price_cents=800, currency="EUR", period="month"))
    db_session.commit()
    ids = (keep.id, other.id)
    as_user("alice")

    def listing() -> dict:
        return {c["id"]: c for c in client.get("/api/contracts").json()["contracts"]}

    before = listing()

    merged = client.post(f"/api/contracts/{ids[0]}/merge", json={"other_id": ids[1]}).json()
    assert (merged["status"], merged["price_cents"], merged["start_date"]) == ("active", 900, "2024-01-01")
    assert len(merged["price_history"]) == 1 and len(merged["documents"]) == 2
    # What a person changes after the merge stays when they undo it.
    assert client.patch(f"/api/contracts/{ids[0]}", json={"start_date": "2025-05-05"}).status_code == 200

    as_user("bob")
    assert client.post(f"/api/contracts/{ids[1]}/unmerge").status_code == 404
    as_user("alice")
    assert client.post(f"/api/contracts/{ids[1]}/unmerge").status_code == 200
    after = listing()
    assert after[ids[1]] == before[ids[1]]
    assert after[ids[0]] == before[ids[0]] | {"start_date": "2025-05-05"}
    assert client.post(f"/api/contracts/{ids[1]}/unmerge").status_code == 404


@pytest.mark.integration
def test_dismissed_entries_leave_the_list_and_can_be_put_back(client: TestClient, db_session: Session, as_user) -> None:
    ticket = attach_document(db_session, _doc(db_session, "t"), _meta("T-1"))
    ticket.kind = "Online train ticket"  # stored before tickets were left out
    active = attach_document(db_session, _doc(db_session, "p"), _meta("P-1"))
    active.status = "active"
    theirs = attach_document(db_session, _doc(db_session, "b", owner="bob"), _meta("T-1"))
    db_session.commit()
    as_user("alice")

    assert {c["id"]: c["one_off"] for c in client.get("/api/contracts").json()["contracts"]} == {
        ticket.id: True,
        active.id: False,
    }
    mixed = client.post("/api/contracts/dismiss", json={"ids": [ticket.id, theirs.id]})
    db_session.expire_all()
    assert mixed.status_code == 404 and ticket.status == theirs.status == "suggested"

    done = client.post("/api/contracts/dismiss", json={"ids": [ticket.id, active.id]}).json()
    db_session.expire_all()
    assert done == {"dismissed": 1} and active.status == "active"  # a confirmed contract is never dismissed
    assert [c["id"] for c in client.get("/api/contracts").json()["contracts"]] == [active.id]
    assert [c["id"] for c in client.get("/api/contracts?status=dismissed").json()["contracts"]] == [ticket.id]
    again = attach_document(db_session, _doc(db_session, "t2"), _meta("T-1"))
    assert again.id == ticket.id and again.status == "dismissed"

    client.patch(f"/api/contracts/{ticket.id}", json={"status": "suggested"})
    assert len(client.get("/api/contracts").json()["contracts"]) == 2


@pytest.mark.integration
def test_dismissed_contract_has_no_note(db_session: Session) -> None:
    from app.utils.agent_notes import contract_notes

    contract = attach_document(db_session, _doc(db_session, "n"), _meta("N-1"))
    db_session.commit()
    assert [n.key for n in contract_notes(db_session, "alice", {}, None)] == [f"contract:{contract.id}"]
    contract.status = "dismissed"
    db_session.commit()
    assert contract_notes(db_session, "alice", {}, None) == []
