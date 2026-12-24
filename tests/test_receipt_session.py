"""Monthly receipts session (#1620): groups, confirm, close, reminder and access. Invented data only."""

from __future__ import annotations

import datetime as dt
import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    FileRecord,
    FinancialAccount,
    FinancialAccountDocument,
    ReceiptMonth,
    ReceiptReminder,
    TaxItem,
)
from app.utils import receipt_session as rs
from app.utils.tax_items import replace_ai_items
from app.utils.tribe_scope import ensure_document_scope

MONTH = "2026-11"
IN_MONTH = dt.datetime(2026, 11, 14, 9, 0, tzinfo=dt.timezone.utc)
KNOWN = dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)  # accounts known since June


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)


def _doc(db: Session, label: str, owner: str = "alice", when: dt.datetime = IN_MONTH, processed: bool = True,
         **fields) -> FileRecord:  # fmt: skip
    tenant, tribe = ensure_document_scope(db, owner)
    metadata = {"title": label, "correspondent": f"Absender {label}", "filename": f"2026-11-02_{label}"}
    record = FileRecord(filehash=f"h-{owner}-{label}", original_filename=f"{label}.pdf", local_filename=label,
                        owner_id=owner, tenant_id=tenant, tribe_id=tribe, file_size=1,
                        ai_metadata=json.dumps(metadata) if processed else None, created_at=when, **fields)  # fmt: skip
    db.add(record)
    db.commit()
    return record


def _item(db: Session, record: FileRecord, purpose: str | None, status: str = "suggested", source: str = "ai",
          category: str = "other", cents: int | None = 1000) -> TaxItem:  # fmt: skip
    item = TaxItem(file_id=record.id, owner_id=record.owner_id, person_owner_id=record.owner_id, tax_year=2026,
                   category=category, amount_cents=cents, status=status, source=source, purpose=purpose,
                   reason=f"Grund {record.original_filename}")  # fmt: skip
    db.add(item)
    db.commit()
    return item


@pytest.fixture
def month(db_session: Session) -> Session:
    """Alice, November 2026: ten documents in, two accounts (one statement there, one missing)."""
    db = db_session
    _item(db, _doc(db, "KAMERA"), "business")
    _item(db, _doc(db, "ADOBE"), "business")
    _item(db, _doc(db, "ZAHNARZT"), "private", category="health")
    _item(db, _doc(db, "SPENDE"), "private", status="confirmed", source="user", category="donations")
    _item(db, _doc(db, "HAUSGELD"), "rental")
    _item(db, _doc(db, "OHNEZWECK"), None)  # suggested without purpose = unclear
    _doc(db, "WERBUNG")  # processed, no entry = not relevant
    _doc(db, "NEWSLETTER")
    _doc(db, "FOTO", processed=False)  # not processed = unclear
    statement = _doc(db, "AUSZUG")
    # Outside: October intake, a duplicate, another owner.
    _item(db, _doc(db, "OKTOBER", when=dt.datetime(2026, 10, 30, tzinfo=dt.timezone.utc)), "business")
    _doc(db, "DOPPELT", is_duplicate=True)
    _item(db, _doc(db, "FREMD", owner="bob"), "business")
    giro = FinancialAccount(owner_id="alice", institution="Sparkasse", kind="current", rhythm="monthly",
                            status="confirmed", number_last4="1234", created_at=KNOWN)  # fmt: skip
    card = FinancialAccount(owner_id="alice", institution="Amex", kind="credit_card", rhythm="monthly", status="confirmed",
                            created_at=KNOWN)  # fmt: skip
    db.add_all([giro, card])
    db.commit()
    db.add(FinancialAccountDocument(account_id=giro.id, file_id=statement.id, owner_id="alice", statement_month=MONTH))
    db.commit()
    return db


def _own(db: Session, owner: str = "alice"):
    return db.query(FileRecord).filter(FileRecord.owner_id == owner)


def test_ten_documents_in_groups_with_suggestions(month: Session) -> None:
    data = rs.session(month, _own(month), "alice", MONTH)
    assert data["summary"]["documents"] == 10
    tax = {g["purpose"]: [d["title"] for d in g["documents"]] for g in data["tax"]}
    assert tax == {"business": ["KAMERA", "ADOBE"], "private": ["ZAHNARZT", "SPENDE"], "rental": ["HAUSGELD"]}
    assert [d["title"] for d in data["unclear"]] == ["OHNEZWECK", "FOTO.pdf"]
    assert [d["title"] for d in data["not_relevant"]] == ["WERBUNG", "NEWSLETTER", "AUSZUG"]
    kamera = data["tax"][0]["documents"][0]
    assert kamera["items"][0]["reason"] == "Grund KAMERA.pdf" and not kamera["confirmed"]
    assert [(a["institution"], a["present"]) for a in data["statements"]] == [("Amex", False), ("Sparkasse", True)]
    assert data["summary"]["to_confirm"] == 4 and data["state"] == "open"


def test_a_stack_that_was_cut_is_left_out_and_unread_parts_are_open(month: Session) -> None:
    stack = _doc(month, "STAPEL", processed=False)
    part = _doc(month, "TEIL", processed=False, split_parent_id=stack.id)
    part.ai_metadata = json.dumps({"scan_cleanup_copy": "x.pdf"})
    month.commit()
    data = rs.session(month, _own(month), "alice", MONTH)
    assert data["summary"]["documents"] == 11
    assert [d["title"] for d in data["unclear"]] == ["OHNEZWECK", "FOTO.pdf", "TEIL.pdf"]


def test_confirm_group_and_user_decision_survives_extraction(month: Session) -> None:
    changed, files = rs.confirm_group(month, _own(month), MONTH, "business", lambda record: True)
    assert changed == 2 and len(files) == 2
    kamera = month.query(FileRecord).filter(FileRecord.original_filename == "KAMERA.pdf").one()
    item = month.query(TaxItem).filter(TaxItem.file_id == kamera.id).one()
    assert (item.status, item.source) == ("confirmed", "user")
    # A later extraction replaces only open AI suggestions; the confirmed entry stays as it is.
    replace_ai_items(month, kamera, {"tax_year": 2026, "category": "health", "amount_cents": 5, "note": None,
                                     "confidence": 90})  # fmt: skip
    items = month.query(TaxItem).filter(TaxItem.file_id == kamera.id).all()
    assert any(i.id == item.id and i.status == "confirmed" and i.amount_cents == 1000 for i in items)
    # Other owners' documents are never touched.
    fremd = month.query(TaxItem).join(FileRecord, FileRecord.id == TaxItem.file_id).filter(FileRecord.owner_id == "bob")
    assert fremd.one().status == "suggested"


def test_close_with_gaps_close_clean_and_reopen(month: Session) -> None:
    assert rs.close_month(month, _own(month), "alice", MONTH) == "closed_gaps"
    assert rs.reopen_month(month, "alice", MONTH) == "open"
    assert rs.month_state(month, "alice", MONTH).state == "open"
    # A month with nothing open closes clean.
    assert rs.close_month(month, _own(month), "alice", "2026-05") == "closed"
    assert month.query(ReceiptMonth).count() == 2


def test_reminder_days() -> None:
    assert rs.reminder_day(2026, 12, 5, 1) == dt.date(2026, 12, 5)  # first Saturday
    assert rs.reminder_day(2026, 12, 0, 5) == dt.date(2026, 12, 28)  # last Monday
    assert rs.next_reminder(5, 1, dt.date(2026, 12, 6)) == dt.date(2027, 1, 2)
    assert rs.previous_month(dt.date(2027, 1, 2)) == "2026-12"
    with pytest.raises(ValueError):
        rs.save_reminder(None, "x", True, 7, 1)  # type: ignore[arg-type]


def test_reminder_off_by_default_and_sends_once_when_on(month: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr("app.utils.user_notification.create_in_app_notification",
                        lambda owner, event, title, body: sent.append((owner, body)))  # fmt: skip
    saturday = dt.date(2026, 12, 5)
    assert rs.reminder_view(None)["enabled"] is False
    assert rs.send_reminders(month, saturday, "https://de.example") == 0 and sent == []
    assert rs.calendar_lines(month, "alice", "https://de.example", "20261201T000000Z", saturday) == []
    rs.save_reminder(month, "alice", True, 5, 1)
    assert rs.send_reminders(month, dt.date(2026, 12, 4), "https://de.example") == 0  # not the day
    assert rs.send_reminders(month, saturday, "https://de.example") == 1
    owner, body = sent[0]
    assert owner == "alice" and "Amex" in body and "Sparkasse" not in body
    assert body.endswith("https://de.example/receipts/2026-11")
    assert rs.send_reminders(month, saturday, "https://de.example") == 0  # never twice for the same month
    assert month.query(ReceiptReminder).one().last_sent_month == MONTH
    lines = rs.calendar_lines(month, "alice", "https://de.example", "20261201T000000Z", dt.date(2026, 12, 6))
    assert "DTSTART;VALUE=DATE:20270102" in lines and "UID:receipts-2026-12@docuelevate" in lines


def test_calendar_feed_contains_the_reminder(month: Session) -> None:
    from app.utils.calendar_feed import build_ics

    assert "receipts-" not in build_ics(month, "alice", "https://de.example")
    rs.save_reminder(month, "alice", True, 5, 1)
    assert "UID:receipts-" in build_ics(month, "alice", "https://de.example")
    assert "UID:receipts-" not in build_ics(month, "bob", "https://de.example")


# --------------------------------------------------------------------------- API and access


def _as(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})
    monkeypatch.setattr("app.api.receipt_session.queue_sidecar_refresh", lambda *a, **k: None)
    monkeypatch.setattr("app.api.receipt_session.queue_after_confirm", lambda *a, **k: None)


def test_api_flow(client: TestClient, month: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "alice")
    data = client.get(f"/api/receipt-months/{MONTH}").json()
    assert data["summary"]["documents"] == 10
    assert client.post(f"/api/receipt-months/{MONTH}/confirm", json={"purpose": "business"}).json() == {"confirmed": 2}
    assert client.post(f"/api/receipt-months/{MONTH}/confirm", json={"purpose": "nonsense"}).status_code == 422
    assert client.post(f"/api/receipt-months/{MONTH}/close").json() == {"state": "closed_gaps"}
    assert client.post(f"/api/receipt-months/{MONTH}/reopen").json() == {"state": "open"}
    assert client.get("/api/receipt-months/reminder").json()["enabled"] is False
    saved = client.put("/api/receipt-months/reminder", json={"enabled": True, "weekday": 5, "week": 1}).json()
    assert saved["enabled"] is True and saved["next"]
    assert client.put("/api/receipt-months/reminder", json={"enabled": True, "weekday": 9}).status_code == 422
    assert client.get("/api/receipt-months/2026-13").status_code == 422
    page = client.get(f"/receipts/{MONTH}")
    assert page.status_code == 200
    assert client.get("/receipts/abc").status_code == 404
    assert client.get("/receipts", follow_redirects=False).status_code == 302


def test_statement_checklist_for_the_browser_extension(client: TestClient, month: Session, monkeypatch) -> None:
    """#1631: only the accounts, the instruction as text; another person's checklist stays empty."""
    account = FinancialAccount(
        owner_id="alice", institution="DKB", label="Giro", number_last4="1234", kind="giro", status="confirmed",
        rhythm="monthly", created_at=KNOWN,
    )  # fmt: skip
    month.add(account)
    month.commit()
    account_id = account.id
    _as(monkeypatch, "alice")
    data = client.get(f"/api/receipt-months/{MONTH}/statements", headers={"Accept-Language": "en"}).json()
    assert set(data) == {"month", "statements"}
    row = next(r for r in data["statements"] if r["account_id"] == account_id)
    assert row["state"] == "missing"
    assert row["source"]["url"].startswith("https://") and "download" in row["source"]["hint"]
    assert client.get("/api/receipt-months/2026-13/statements").status_code == 422
    for other in ("carol", "bob"):
        _as(monkeypatch, other)
        rows = client.get(f"/api/receipt-months/{MONTH}/statements").json()["statements"]
        assert account_id not in [r["account_id"] for r in rows]
        saved = client.put(f"/api/receipt-months/{MONTH}/accounts/{account_id}", json={"upload_hash": "a" * 64})
        assert saved.status_code == 404


def test_second_user_and_second_tribe_see_nothing(client: TestClient, month: Session, monkeypatch) -> None:
    _as(monkeypatch, "carol")  # own account and Tribe
    ensure_document_scope(month, "carol")
    data = client.get(f"/api/receipt-months/{MONTH}").json()
    assert data["summary"]["documents"] == 0 and data["statements"] == []
    assert client.post(f"/api/receipt-months/{MONTH}/confirm", json={"purpose": "business"}).json() == {"confirmed": 0}
    _as(monkeypatch, "bob")  # another Tribe with one own document
    titles = [d["title"] for g in client.get(f"/api/receipt-months/{MONTH}").json()["tax"] for d in g["documents"]]
    assert titles == ["FREMD"]
    alice_items = month.query(TaxItem).join(FileRecord, FileRecord.id == TaxItem.file_id)
    assert all(
        i.status != "confirmed" or i.source == "user" for i in alice_items.filter(FileRecord.owner_id == "alice")
    )
    assert month.query(ReceiptMonth).count() == 0
