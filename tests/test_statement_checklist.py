"""Monthly checklist of statements to fetch (#1630): states, automatic ticks, labels only in reminders, scoping."""

import json
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BankLine, FileRecord, FinancialAccount, FinancialAccountDocument, FinancialAccountMonth
from app.tasks import bank_statements
from app.utils import receipt_session as rs
from app.utils.financial_accounts import _sources, link_statement, number_key, statement_month, statement_source
from app.utils.tribe_scope import ensure_document_scope

MONTH = "2026-11"
IBANS = {"Haushalt": "DE89370400440532013000", "Firma": "DE02120300000000202051", "Sparen": "DE02500105170137075030"}


def _account(db: Session, label: str, owner: str = "alice", **more) -> FinancialAccount:
    key, last4, _ = number_key(IBANS[label])
    values = {"institution": "comdirect", "kind": "current", "status": "confirmed", "rhythm": "monthly", **more}
    account = FinancialAccount(
        owner_id=owner, label=label, number_hash=key, number_last4=last4,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc), **values,
    )  # fmt: skip
    db.add(account)
    db.commit()
    return account


def _statement(db: Session, iban: str, filename: str = "2026-11-30_Kontoauszug", owner: str = "alice", **more):
    tenant, tribe = ensure_document_scope(db, owner)
    metadata = {"document_type": "Kontoauszug", "correspondent": "comdirect", "filename": filename}
    values = {"ocr_text": f"Kontoauszug\nIBAN: {iban}", "filehash": f"{filename}{iban}{owner}"[:64], **more}
    record = FileRecord(
        original_filename="a.pdf", local_filename="a.pdf", file_size=1, owner_id=owner, tenant_id=tenant,
        tribe_id=tribe, ai_metadata=json.dumps(metadata), **values,
    )  # fmt: skip
    db.add(record)
    db.commit()
    return record


@pytest.fixture
def accounts(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> dict[str, FinancialAccount]:
    """Alice has three confirmed accounts and the November statement of the first one."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    found = {label: _account(db_session, label) for label in IBANS}
    assert link_statement(db_session, _statement(db_session, IBANS["Haushalt"])) is not None
    db_session.commit()
    return found


def _states(db: Session, owner: str = "alice") -> dict[str, str]:
    return {row["label"]: row["state"] for row in rs.statements(db, owner, MONTH)}


@pytest.mark.unit
class TestChecklist:
    def test_one_ticked_two_missing(self, db_session: Session, accounts):
        assert _states(db_session) == {"Haushalt": "filed", "Firma": "missing", "Sparen": "missing"}

    def test_filing_ticks_without_user_action(self, db_session: Session, accounts, monkeypatch):
        """The step after the metadata is stored links the statement and queues reading its lines."""
        queued: list[int] = []
        monkeypatch.setattr(bank_statements, "SessionLocal", lambda: db_session)
        monkeypatch.setattr(bank_statements.read_bank_statement, "delay", queued.append)
        file_id = _statement(db_session, IBANS["Firma"]).id
        bank_statements.link_statement_or_payment(file_id)
        assert _states(db_session)["Firma"] == "filed" and queued == [file_id]

    def test_only_confirmed_accounts_with_a_rhythm(self, db_session: Session, accounts):
        accounts["Firma"].status = "ignored"
        accounts["Sparen"].rhythm = "none"
        db_session.commit()
        assert set(_states(db_session)) == {"Haushalt"}

    def test_reminder_names_labels_only(self, db_session: Session, accounts):
        _, body = rs.reminder_text(db_session, "alice", MONTH, "en", "https://de.example")
        assert "Missing for 2026-11: Firma, Sparen" in body and "Haushalt" not in body
        for iban in IBANS.values():
            assert iban not in body and iban[-4:] not in body

    def test_not_needed_is_not_missing(self, db_session: Session, accounts):
        rs.month_note(db_session, accounts["Firma"], MONTH).not_needed = True
        db_session.commit()
        assert _states(db_session)["Firma"] == "not_needed"
        assert "Firma" not in rs.reminder_text(db_session, "alice", MONTH, "en", "https://x")[1]

    def test_one_report_ticks_every_account_it_has_lines_for(self, db_session: Session, accounts):
        file_id = db_session.query(FinancialAccountDocument).one().file_id
        db_session.add(
            BankLine(account_id=accounts["Sparen"].id, owner_id="alice", booking_date=datetime(2026, 11, 3).date(),
                     amount_cents=1, source="pdf", file_id=file_id, line_hash="x")
        )  # fmt: skip
        db_session.commit()
        assert _states(db_session)["Sparen"] == "filed"


@pytest.mark.unit
class TestLinking:
    def test_unknown_account_is_not_added(self, db_session: Session, accounts):
        record = _statement(db_session, "DE75512108001245126199")
        assert link_statement(db_session, record) is None
        assert db_session.query(FinancialAccount).count() == 3

    def test_ignored_and_foreign_accounts_get_nothing(self, db_session: Session, accounts):
        accounts["Firma"].status = "ignored"
        db_session.commit()
        assert link_statement(db_session, _statement(db_session, IBANS["Firma"])) is None
        assert link_statement(db_session, _statement(db_session, IBANS["Sparen"], owner="bob")) is None

    def test_card_with_another_spelling_of_the_issuer(self, db_session: Session):
        card = FinancialAccount(owner_id="alice", institution="Deutsche Kreditbank", kind="credit_card",
                                number_last4="1234", number_hash="x", status="confirmed")  # fmt: skip
        db_session.add(card)
        db_session.commit()
        text = "Ihre Kreditkarte 4111 XXXX XXXX 1234\nAbrechnung vom 24.10.2026 bis 23.11.2026"
        link = link_statement(db_session, _statement(db_session, "", ocr_text=text))
        assert (link.account_id, link.statement_month) == (card.id, MONTH)

    @pytest.mark.parametrize(
        ("text", "filename", "month"),
        [
            ("Auszug vom 01.11.2026 bis 30.11.2026", "2026-12-02_x", "2026-11"),
            ("Auszug vom 01.12.26 bis 02.01.27", "2027-01-02_x", "2026-12"),
            ("ohne Zeitraum", "2026-12-01_x", "2026-11"),
            ("ohne Zeitraum", "2026-12-20_x", "2026-12"),
        ],
    )
    def test_month_a_statement_is_about(self, text, filename, month):
        assert statement_month(FileRecord(ocr_text=text), {"filename": filename}) == month


@pytest.mark.unit
class TestSources:
    def test_defaults_are_complete(self):
        hints = {"postbox", "card", "account", "paypal"}
        for source in _sources():
            assert source["url"].startswith("https://") and source["hint"] in hints
            assert datetime.strptime(source["checked"], "%Y-%m-%d")

    def test_own_link_and_note_win(self):
        account = FinancialAccount(institution="comdirect bank AG")
        assert statement_source(account)["hint_key"] == "postbox"
        account.statement_url, account.statement_hint = "https://bank.example/x", "Dritter Reiter"
        assert statement_source(account) == {
            "url": "https://bank.example/x", "hint": "Dritter Reiter", "hint_key": None, "checked": None,
        }  # fmt: skip
        assert statement_source(FinancialAccount(institution="Bank Unbekannt"))["url"] is None
        assert statement_source(FinancialAccount(institution="Buchungsservice"))["url"] is None


def _login(monkeypatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})


@pytest.mark.unit
class TestApi:
    def test_not_needed_and_back(self, client: TestClient, db_session: Session, accounts, monkeypatch):
        _login(monkeypatch, "alice")
        url = f"/api/receipt-months/{MONTH}/accounts/{accounts['Firma'].id}"
        assert client.put(url, json={"not_needed": True}).json() == {"state": "not_needed"}
        assert len(client.get(f"/api/receipt-months/{MONTH}").json()["summary"]["missing_statements"]) == 1
        assert client.put(url, json={"not_needed": False}).json() == {"state": "missing"}
        assert client.put(url, json={"upload_hash": "zz"}).status_code == 422

    def test_uploaded_file_counts_even_without_a_readable_number(self, client, db_session, accounts, monkeypatch):
        _login(monkeypatch, "alice")
        queued: list[int] = []
        monkeypatch.setattr("app.api.receipt_session.read_bank_statement.delay", queued.append)
        url = f"/api/receipt-months/{MONTH}/accounts/{accounts['Firma'].id}"
        digest = "b" * 64
        assert client.put(url, json={"upload_hash": digest}).json() == {"state": "uploaded"}
        record = _statement(db_session, "", "2027-02-01_Scan", ocr_text="unlesbar", filehash=digest)
        assert link_statement(db_session, record).statement_month == MONTH
        db_session.commit()
        assert _states(db_session)["Firma"] == "filed" and queued == []
        # Chosen by hand for another account although it is filed already: it moves there at once.
        other = f"/api/receipt-months/{MONTH}/accounts/{accounts['Sparen'].id}"
        assert client.put(other, json={"upload_hash": digest}).json() == {"state": "filed"}
        assert queued == [record.id] and _states(db_session)["Firma"] == "missing"

    def test_link_must_be_a_web_address(self, client: TestClient, db_session: Session, accounts, monkeypatch):
        _login(monkeypatch, "alice")
        url = f"/api/financial-accounts/{accounts['Firma'].id}"
        for bad in ("javascript:alert(1)", "http://bank.example", "https://user:pw@bank.example"):
            assert client.patch(url, json={"statement_url": bad}).status_code == 422
        saved = client.patch(url, json={"statement_url": " https://bank.example/a ", "statement_hint": " "}).json()
        assert (saved["statement_url"], saved["statement_hint"]) == ("https://bank.example/a", None)

    @pytest.mark.parametrize("stranger", ["bob", "carol"])  # bob is in alice's Tribe, carol in her own
    def test_second_user_and_second_tribe(self, client, db_session: Session, accounts, monkeypatch, stranger):
        from app.models import TribeMembership

        tenant, tribe = ensure_document_scope(db_session, "alice")
        db_session.add(TribeMembership(tenant_id=tenant, tribe_id=tribe, user_id="bob", role="member"))
        ensure_document_scope(db_session, "carol")
        db_session.commit()
        _login(monkeypatch, stranger)
        assert client.get(f"/api/receipt-months/{MONTH}").json()["statements"] == []
        account = accounts["Firma"].id
        url = f"/api/receipt-months/{MONTH}/accounts/{account}"
        assert client.put(url, json={"not_needed": True}).status_code == 404
        assert client.patch(f"/api/financial-accounts/{account}", json={"statement_hint": "x"}).status_code == 404
        assert db_session.query(FinancialAccountMonth).count() == 0
