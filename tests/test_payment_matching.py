"""Payments and their receipts (#1606) and the package for the tax adviser (#1618)."""

import csv
import io
import json
import re
import zipfile
from datetime import date, datetime, timezone
from itertools import count
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    AttentionItem,
    BankLine,
    DocumentFact,
    FileRecord,
    FinancialAccount,
    FinancialAccountDocument,
    PaymentLink,
    TaxExport,
    TaxItem,
    Tribe,
    TribeMembership,
)
from app.services import adviser_package
from app.services import payment_matching as pm
from app.tasks.payment_matching import match_payments
from app.utils.attention_items import answer_question, produce_fact_due
from app.utils.document_facts import replace_ai_facts
from app.utils.document_transfer import transfer
from app.utils.encryption import encrypt_value
from app.utils.learned_identifiers import digest
from app.utils.payment_rules import Payment, Receipt, copies, match, similar, words
from app.utils.tax_folder import create_export, run_export
from app.utils.tribe_scope import ensure_document_scope
from tests.next_pages import signed_in

PAYEE = "DE02500105170137075030"
SAVINGS = "DE02120300000000202051"
numbers = count(1)


def _pay(id: int, day: str, cents: int, **more) -> Payment:
    return Payment(id=id, day=date.fromisoformat(day), cents=cents, **more)


def _receipt(id: int, day: str | None, cents: int, **more) -> Receipt:
    due = more.pop("due", None)
    return Receipt(
        id=id,
        amounts=frozenset({("EUR", cents)}),
        day=date.fromisoformat(day) if day else None,
        due=date.fromisoformat(due) if due else None,
        **more,
    )


def _result(payments, receipts, refused=()) -> list[tuple[int, int, str, bool]]:
    return sorted((m.payment_id, m.receipt_id, m.rule, m.certain) for m in match(payments, receipts, refused))


@pytest.mark.unit
class TestRules:
    @pytest.mark.parametrize(
        "text,found",
        [
            ("Rechnung RE-2026-0815 vom 01.03.", True),
            ("RE2026 0815", True),  # the bank broke the text and dropped the separators
            ("re/2026/0815", True),
            ("RE-2026-08155", False),  # another, longer number
            ("Rechnung", False),
        ],
    )
    def test_invoice_number_and_amount(self, text, found):
        receipts = [_receipt(1, "2026-03-01", 4990, numbers=("RE-2026-0815",))]
        got = _result([_pay(7, "2026-03-20", -4990, text=text)], receipts)
        assert got == ([(7, 1, "reference", True)] if found else [])

    def test_the_amount_must_be_equal(self):
        receipts = [_receipt(1, "2026-03-01", 4990, numbers=("RE-2026-0815",))]
        assert _result([_pay(7, "2026-03-20", -4991, text="RE-2026-0815")], receipts) == []

    def test_short_numbers_prove_nothing(self):
        assert (
            _result([_pay(7, "2026-03-20", -4990, text="4711")], [_receipt(1, "2026-03-01", 4990, numbers=("4711",))])
            == []
        )

    def test_money_for_an_own_invoice(self):
        receipts = [_receipt(1, "2026-03-01", 100000, numbers=("2026-0042",))]
        assert _result([_pay(7, "2026-03-20", 100000, text="Rg 2026-0042")], receipts) == [(7, 1, "reference", True)]

    def test_iban_amount_and_due_date(self):
        receipt = _receipt(1, "2026-03-01", 4990, due="2026-03-15", iban_keys=frozenset({"k"}))
        assert _result([_pay(7, "2026-04-14", -4990, iban_key="k")], [receipt]) == [(7, 1, "iban", True)]
        assert _result([_pay(7, "2026-04-15", -4990, iban_key="k")], [receipt]) == []
        assert _result([_pay(7, "2026-04-14", -4990, iban_key="other")], [receipt]) == []

    def test_monthly_bills_of_one_sender_find_their_month(self):
        receipts = [_receipt(m, f"2026-0{m}-01", 1999, iban_keys=frozenset({"k"})) for m in (1, 2, 3)]
        payments = [_pay(10 + m, f"2026-0{m}-04", -1999, iban_key="k") for m in (1, 2, 3)]
        assert _result(payments, receipts) == [(11, 1, "iban", True), (12, 2, "iban", True), (13, 3, "iban", True)]

    def test_two_that_fit_equally_well_are_only_suggested(self):
        same = {"iban_keys": frozenset({"k"})}
        receipts = [_receipt(1, "2026-03-01", 4990, **same), _receipt(2, "2026-03-03", 4990, **same)]
        assert _result([_pay(7, "2026-03-04", -4990, iban_key="k")], receipts) == [(7, 2, "iban", False)]

    def test_similar_name_is_only_a_suggestion(self):
        receipt = _receipt(1, "2026-03-01", 4990, names=("Müller Bürobedarf GmbH",))
        assert _result([_pay(7, "2026-03-11", -4990, name="MUELLER SAGT DANKE")], [receipt]) == [
            (7, 1, "similar", False)
        ]
        assert _result([_pay(7, "2026-03-12", -4990, name="MUELLER SAGT DANKE")], [receipt]) == []
        assert _result([_pay(7, "2026-03-02", -4990, name="Schulze GmbH")], [receipt]) == []

    def test_receipts_that_add_up(self):
        receipts = [
            _receipt(i, "2026-03-01", cents, names=("Druckerei Blau",)) for i, cents in ((1, 1000), (2, 2500), (3, 400))
        ]
        assert _result([_pay(7, "2026-03-20", -3500, name="Druckerei Blau")], receipts) == [
            (7, 1, "sum", False),
            (7, 2, "sum", False),
        ]

    def test_refused_pairs_do_not_come_back(self):
        receipts = [_receipt(1, "2026-03-01", 4990, names=("Schulze",))]
        assert _result([_pay(7, "2026-03-02", -4990, name="Schulze")], receipts, {(7, 1)}) == []

    def test_second_scan_of_an_invoice_does_not_make_it_doubtful(self):
        receipts = [_receipt(n, "2026-03-01", 4990, numbers=("RE-2026-0815",)) for n in (1, 2)]
        assert _result([_pay(7, "2026-03-20", -4990, text="RE-2026-0815")], receipts) == [(7, 1, "reference", True)]
        assert copies(receipts) == {2: 1}
        customer = [_receipt(n, "2026-03-01", 4990, numbers=(f"RE-2026-081{n}", "KD-7700451")) for n in (1, 2)]
        assert copies(customer) == {}  # two invoices for one customer number
        assert copies([_receipt(n, "2026-03-01", 4990) for n in (1, 2)]) == {}  # two tickets without a number

    def test_words(self):
        assert words("Bäcker & Söhne GmbH") == {"baecker", "soehne"}
        assert similar(words("AMAZON.DE"), words("Amazon Europe"))
        assert not similar(words("Deutsche Bank"), words("Deutsche Bahn"))


# --- With the database -----------------------------------------------------------------------------------------------


def _account(db: Session, owner: str, purpose: str, label: str, iban: str | None = None) -> FinancialAccount:
    account = FinancialAccount(
        owner_id=owner,
        label=label,
        purpose=purpose,
        status="confirmed",
        number_hash=digest("account", iban) if iban else None,
        number_last4=iban[-4:] if iban else None,
    )
    db.add(account)
    db.flush()
    return account


def _line(db: Session, account: FinancialAccount, day: str, cents: int, name: str, text: str = "", **more) -> BankLine:
    iban = more.pop("iban", None)
    line = BankLine(
        account_id=account.id,
        owner_id=account.owner_id,
        booking_date=date.fromisoformat(day),
        amount_cents=cents,
        counterparty=name,
        reference=text,
        counterparty_key=digest("account", iban) if iban else None,
        line_hash=f"{next(numbers):064d}",
        **more,
    )
    db.add(line)
    db.flush()
    return line


def _document(db: Session, owner: str, folder: Path, name: str, day: str, sender: str, cents: int | None, **more):
    path = folder / f"{name}.pdf"
    path.write_bytes(b"%PDF-1.4 " + name.encode())
    metadata = {"date": day, "correspondent": sender, "title": name, "reference_number": more.get("number")}
    record = FileRecord(
        owner_id=owner,
        filehash=f"{next(numbers):064d}",
        original_filename=f"{name}.pdf",
        local_filename=str(path),
        original_file_path=str(path),
        file_size=10,
        mime_type="application/pdf",
        ai_metadata=json.dumps(metadata),
        is_duplicate=more.get("duplicate", False),
    )
    db.add(record)
    db.flush()
    if cents is not None:
        db.add(
            TaxItem(
                file_id=record.id,
                owner_id=owner,
                tax_year=int(day[:4]),
                category="business_expense",
                amount_cents=cents,
                purpose=more.get("purpose", "business"),
                status=more.get("status", "confirmed"),
                source="user",
            )
        )
        if more.get("iban"):
            db.add(
                DocumentFact(
                    file_id=record.id, owner_id=owner, kind="payment_due", label="Pay", amount_cents=cents,
                    currency="EUR", iban=encrypt_value(more["iban"]), due_date=date.fromisoformat(day),
                )
            )  # fmt: skip
    db.flush()
    return record


@pytest.fixture
def tine(db_session: Session, tmp_path, monkeypatch):
    """A year of a self-employed person: a business and a private account, receipts for some of the payments."""
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    db, me = db_session, "alice"
    shop = _account(db, me, "business", "Studio", "DE89370400440532013000")
    home = _account(db, me, "private", "Haushalt")
    _account(db, me, "private", "Tagesgeld", SAVINGS)
    made = {
        "shop": shop,
        "home": home,
        "number": _line(db, shop, "2026-03-10", -11900, "Fotoladen", "RE-2026-0815"),
        "iban": _line(db, shop, "2026-04-02", -4990, "Hoster", "Kunde 1", iban=PAYEE),
        "similar": _line(db, shop, "2026-05-04", -2500, "Taxi Blitz", "Karte"),
        "missing": _line(db, shop, "2026-06-01", -7700, "Laden ohne Beleg", "=1+1"),
        "transfer": _line(db, shop, "2026-06-02", -100000, "Alice", "Umbuchung", iban=SAVINGS),
        "income": _line(db, shop, "2026-06-03", 50000, "Kundin", "Hochzeit"),
        "private": _line(db, home, "2026-07-01", -3300, "Papierhaus", "RG 77001122"),
        "secret": _line(db, home, "2026-07-02", -6600, "Arztpraxis", "Behandlung"),
        "camera": _document(db, me, tmp_path, "Kamera", "2026-03-01", "Fotoladen", 11900, number="RE-2026-0815"),
        "hosting": _document(db, me, tmp_path, "Hosting", "2026-04-01", "Hoster AG", 4990, iban=PAYEE),
        "taxi": _document(db, me, tmp_path, "Taxi", "2026-05-03", "Taxi Blitz", 2500),
        "paper": _document(db, me, tmp_path, "Papier", "2026-06-28", "Papierhaus", 3300, number="77001122"),
        "cash": _document(db, me, tmp_path, "Barkauf", "2026-08-08", "Kiosk", 800),
        "copy": _document(db, me, tmp_path, "Kopie", "2026-03-01", "Fotoladen", 11900, duplicate=True),
    }
    db.commit()
    return made


def _pairs(db: Session, status: str) -> set[tuple[int, int]]:
    return {(x.line_id, x.file_id) for x in db.query(PaymentLink).filter(PaymentLink.status == status)}


@pytest.mark.unit
class TestMatching:
    def test_finds_the_expected_pairs(self, db_session: Session, tine):
        assert pm.run(db_session, "alice") == {"linked": 3, "suggested": 1}
        assert _pairs(db_session, "linked") == {
            (tine["number"].id, tine["camera"].id),
            (tine["iban"].id, tine["hosting"].id),
            (tine["private"].id, tine["paper"].id),
        }
        assert _pairs(db_session, "suggested") == {(tine["similar"].id, tine["taxi"].id)}
        assert pm.run(db_session, "alice") == {"linked": 0, "suggested": 1}  # a second run changes nothing
        assert db_session.query(PaymentLink).count() == 4

    def test_lists_match_the_fixture(self, db_session: Session, tine):
        pm.run(db_session, "alice")
        data = pm.overview(db_session, "alice", 2026)
        assert [p["line_id"] for p in data["missing"]] == [tine["missing"].id]
        assert [d["file_id"] for d in data["unpaid"]] == [tine["cash"].id]  # the taxi waits for a yes, see below
        assert [p["line_id"] for p in data["suggested"]] == [tine["similar"].id]
        assert data["summary"]["matched"] == 3 and data["summary"]["missing_cents"] == -7700
        assert data["business_accounts"] == ["Studio •••• 3000"]
        assert pm.overview(db_session, "alice", 2026, "2026-05")["summary"]["missing"] == 0
        assert pm.overview(db_session, "alice", 2025)["summary"]["matched"] == 0

    def test_open_suggestions_per_year(self, db_session: Session, tine, tmp_path):
        """What the start page counts is what the page lists (#1806)."""
        old = _line(db_session, tine["shop"], "2025-05-04", -1700, "Taxi Blitz", "Karte")
        receipt = _document(db_session, "alice", tmp_path, "Taxi alt", "2025-05-03", "Taxi Blitz", 1700)
        assert pm.open_suggestions(db_session, "alice") == {}
        pm.run(db_session, "alice")
        assert list(pm.open_suggestions(db_session, "alice").items()) == [(2026, 1), (2025, 1)]
        assert pm.open_suggestions(db_session, "bob") == {}
        receipt.deleted_at = datetime.now(timezone.utc)  # in the trash
        db_session.flush()
        assert pm.open_suggestions(db_session, "alice") == {2026: 1}
        assert pm.overview(db_session, "alice", 2025)["suggested"] == []
        receipt.deleted_at = None
        tine["shop"].status = "ignored"
        db_session.flush()
        assert pm.open_suggestions(db_session, "alice") == {}
        tine["shop"].status = "confirmed"
        assert pm.accept(db_session, old) == 1 and pm.undo(db_session, tine["similar"]) == 1
        assert pm.open_suggestions(db_session, "alice") == {}

    def test_a_new_document_finds_its_payment(self, db_session: Session, tine, tmp_path):
        new = _document(db_session, "alice", tmp_path, "Nachzügler", "2026-05-30", "Laden ohne Beleg", 7700)
        assert pm.run(db_session, "alice", int(new.id)) == {"linked": 0, "suggested": 1}
        assert _pairs(db_session, "suggested") == {(tine["missing"].id, new.id)}

    def test_the_last_part_of_a_delivery_finds_the_payment_for_both(self, db_session: Session, tine, tmp_path):
        paid = _line(db_session, tine["shop"], "2026-09-09", -4539, "Versandhaus Schnell", "Bestellung 302")
        first = _document(db_session, "alice", tmp_path, "Teil1", "2026-09-04", "Versandhaus Schnell", 2990)
        assert pm.run(db_session, "alice", int(first.id))["suggested"] == 1  # only the taxi: no sum yet
        assert paid.id not in {line for line, _ in _pairs(db_session, "suggested")}
        second = _document(db_session, "alice", tmp_path, "Teil2", "2026-09-05", "Versandhaus Schnell", 1549)
        pm.run(db_session, "alice", int(second.id))
        assert {(paid.id, first.id), (paid.id, second.id)} <= _pairs(db_session, "suggested")

    def test_credit_note_that_names_two_numbers(self, db_session: Session, tine, tmp_path):
        back = _line(db_session, tine["shop"], "2026-09-11", 8900, "Fotoladen", "Gutschrift GS-2026-0091")
        note = _document(db_session, "alice", tmp_path, "Gutschrift", "2026-09-06", "Fotoladen", 8900,
                         number="GS-2026-0091; Bezug: RE-2026-0815")  # fmt: skip
        pm.run(db_session, "alice", int(note.id))
        assert (back.id, note.id) in _pairs(db_session, "linked")

    def test_receipt_in_another_currency_can_be_chosen(self, db_session: Session, tine, tmp_path):
        paid = _line(db_session, tine["shop"], "2026-09-17", -4512, "PRESETHUB INC AUSTIN", "USD 49,00")
        dollars = _document(db_session, "alice", tmp_path, "Presets", "2026-09-16", "PresetHub", 1)
        db_session.query(TaxItem).filter(TaxItem.file_id == dollars.id).one().amount_cents = None
        db_session.flush()
        pm.run(db_session, "alice")
        assert paid.id not in {line for state in ("linked", "suggested") for line, _ in _pairs(db_session, state)}
        assert [c["file_id"] for c in pm.candidates(db_session, paid)] == [dollars.id]

    def test_undone_links_stay_undone(self, db_session: Session, tine):
        pm.run(db_session, "alice")
        assert pm.undo(db_session, tine["number"]) == 1
        pm.run(db_session, "alice")
        assert (tine["number"].id, tine["camera"].id) in _pairs(db_session, "rejected")
        pm.link(db_session, tine["number"], [int(tine["camera"].id)])  # by hand it works again
        assert (tine["number"].id, tine["camera"].id) in _pairs(db_session, "linked")

    def test_documents_of_others_and_statements_are_no_receipts(self, db_session: Session, tine, tmp_path):
        foreign = _document(db_session, "bob", tmp_path, "Fremd", "2026-06-01", "Laden ohne Beleg", 7700)
        statement = _document(db_session, "alice", tmp_path, "Auszug", "2026-06-01", "Laden ohne Beleg", 7700)
        db_session.add(FinancialAccountDocument(account_id=tine["shop"].id, file_id=statement.id, owner_id="alice"))
        db_session.flush()
        pm.run(db_session, "alice")
        assert not {foreign.id, statement.id} & {f for s in ("linked", "suggested") for _, f in _pairs(db_session, s)}
        for record in (foreign, statement):
            with pytest.raises(pm.PaymentError):
                pm.link(db_session, tine["missing"], [int(record.id)])

    def test_a_document_given_away_no_longer_counts(self, db_session: Session, tine):
        pm.run(db_session, "alice")
        tine["camera"].owner_id = "bob"
        db_session.flush()
        assert tine["number"].id in [p["line_id"] for p in pm.overview(db_session, "alice", 2026)["missing"]]

    def test_task(self, db_session: Session, tine, monkeypatch, caplog):
        class Same:
            def __enter__(self):
                return db_session

            def __exit__(self, *_):
                return False

        monkeypatch.setattr("app.tasks.payment_matching.SessionLocal", Same)
        with caplog.at_level("INFO"):
            assert match_payments("alice") == {"linked": 3, "suggested": 1}
        assert "Fotoladen" not in caplog.text and "119" not in caplog.text


def _csv(archive: zipfile.ZipFile, name: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(archive.read(name).decode("utf-8-sig")), delimiter=";"))


@pytest.mark.unit
class TestPackage:
    def _build(self, db: Session, folder: Path) -> zipfile.ZipFile:
        export = create_export(db, "alice", 2026, "alice", False, export_format="package")
        assert run_export(db, export.id) == "ready"
        return zipfile.ZipFile(db.get(TaxExport, export.id).file_path)

    def test_holds_business_and_nothing_private(self, db_session: Session, tine, tmp_path):
        own = _document(db_session, "alice", tmp_path, "Auszug-Studio", "2026-03-31", "Bank", None)
        mixed = _document(db_session, "alice", tmp_path, "Auszug-Beide", "2026-04-30", "Bank", None)
        for record, month in ((own, "2026-03"), (mixed, "2026-04")):
            db_session.add(
                FinancialAccountDocument(
                    account_id=tine["shop"].id, file_id=record.id, owner_id="alice", statement_month=month
                )
            )
        tine["secret"].file_id = mixed.id  # this report shows the private account too
        _document(db_session, "alice", tmp_path, "Unbestaetigt", "2026-09-01", "Laden", 100, status="suggested")
        _document(db_session, "alice", tmp_path, "Privat", "2026-09-01", "Laden", 200, purpose="private")
        pm.run(db_session, "alice")
        db_session.commit()
        with self._build(db_session, tmp_path) as archive:
            names = set(archive.namelist())
            assert names == {
                "Uebersicht.pdf",
                "Zahlungen.csv",
                "Zahlungen_ohne_Beleg.csv",
                "Belege_ohne_Zahlung.csv",
                "Belege/2026-03/Kamera.pdf",
                "Belege/2026-04/Hosting.pdf",
                "Belege/2026-05/Taxi.pdf",
                "Belege/2026-06/Papier.pdf",
                "Belege/2026-08/Barkauf.pdf",
                "Kontoauszuege/Auszug-Studio.pdf",
            }
            payments = _csv(archive, "Zahlungen.csv")
            everything = b"".join(archive.read(name) for name in names).decode("utf-8", "replace")
            missing = _csv(archive, "Zahlungen_ohne_Beleg.csv")
            unpaid = _csv(archive, "Belege_ohne_Zahlung.csv")
            index = archive.read("Uebersicht.pdf")
        assert "Arztpraxis" not in everything
        assert len(payments) == 1 + 7  # six lines of the business account and the paper from the private one
        by_name = {row[5]: row for row in payments[1:]}
        assert by_name["Fotoladen"][3] == "-119,00" and by_name["Fotoladen"][7:] == [
            "Belege/2026-03/Kamera.pdf",
            "zugeordnet",
        ]
        assert by_name["Papierhaus"][2] == "Haushalt"
        assert by_name["Laden ohne Beleg"][6:] == ["'=1+1", "", "Beleg fehlt"]
        assert [row[5] for row in missing[1:]] == ["Laden ohne Beleg", "Taxi Blitz"][::-1]
        assert {row[2] for row in unpaid[1:]} == {"Barkauf", "Taxi"}
        assert index.count(b"/Type /Page ") == 1
        assert "5 bestätigte geschäftliche Belege, davon 5 als Datei".encode("cp1252") in index  # not the copy

    def test_an_invoice_scanned_twice_is_marked(self, db_session: Session, tine, tmp_path):
        twin = _document(db_session, "alice", tmp_path, "Nochmal", "2026-03-01", "Fotoladen", 11900,
                         number="RE-2026-0815")  # fmt: skip
        pm.run(db_session, "alice")
        db_session.commit()
        with self._build(db_session, tmp_path) as archive:
            rows = {row[2]: row[5] for row in _csv(archive, "Belege_ohne_Zahlung.csv")[1:]}
        assert rows["Nochmal"] == "Wohl doppelt: Belege/2026-03/Kamera.pdf" and rows["Barkauf"] == ""
        assert adviser_package.collect(db_session, "alice", 2026).copies == {twin.id: tine["camera"].id}

    def test_no_receipt_needed_is_not_missing(self, db_session: Session, tine):
        tine["missing"].no_receipt_needed = True
        db_session.commit()
        package = adviser_package.collect(db_session, "alice", 2026)
        assert tine["missing"].id not in [line.id for line in package.missing]


def _login(monkeypatch, user: str) -> None:
    for module in ("app.auth", "app.utils.user_scope"):
        monkeypatch.setattr(f"{module}.get_current_user", lambda _r: {"sub": user}, raising=False)
    monkeypatch.setattr("app.api.financial_accounts.get_current_owner_id", lambda _r: user)
    monkeypatch.setattr("app.api.tax_folder.get_current_owner_id", lambda _r: user)


@pytest.mark.unit
class TestApi:
    def test_lists_yes_no_and_by_hand(self, client: TestClient, db_session: Session, tine, monkeypatch):
        _login(monkeypatch, "alice")
        pm.run(db_session, "alice")
        db_session.commit()
        lines = "/api/payments/lines"
        assert client.get("/api/payments/2026").json()["summary"]["suggested"] == 1
        assert client.post(f"{lines}/{tine['similar'].id}/accept").json() == {"linked": 1}
        assert client.post(f"{lines}/{tine['number'].id}/undo").json() == {"removed": 1}
        found = client.get(f"{lines}/{tine['number'].id}/candidates").json()["documents"]
        assert [d["file_id"] for d in found] == [tine["camera"].id]
        body = {"file_ids": [tine["camera"].id]}
        assert client.post(f"{lines}/{tine['number'].id}/links", json=body).status_code == 200
        assert client.put(f"{lines}/{tine['missing'].id}", json={"no_receipt_needed": True}).status_code == 200
        summary = client.get("/api/payments/2026").json()["summary"]
        assert (summary["matched"], summary["missing"], summary["not_needed"]) == (4, 0, 1)
        month = client.get("/api/receipt-months/2026-05").json()["summary"]
        assert month["payments"] == {"suggested": 0, "missing": 0}

    def test_package_is_queued(self, client: TestClient, db_session: Session, tine, monkeypatch):
        _login(monkeypatch, "alice")
        queued = []
        monkeypatch.setattr("app.api.payments.build_tax_export.delay", queued.append)
        started = client.post("/api/payments/2026/package").json()
        assert queued == [started["id"]]
        assert client.get(f"/api/tax-folder/exports/{started['id']}").json()["format"] == "package"
        assert client.post("/api/payments/2019/package").status_code == 409

    @pytest.mark.parametrize("stranger", ["bob", "carol"])  # same Tribe, another Tribe
    def test_nobody_else_reaches_them(self, client, db_session: Session, tine, monkeypatch, stranger):
        tenant, tribe = ensure_document_scope(db_session, "alice")
        db_session.add(TribeMembership(tenant_id=tenant, tribe_id=tribe, user_id="bob", role="member"))
        ensure_document_scope(db_session, "carol")
        pm.run(db_session, "alice")
        db_session.commit()
        _login(monkeypatch, stranger)
        data = client.get("/api/payments/2026").json()
        assert not any(data["summary"].values()) and data["has_lines"] is False
        base = f"/api/payments/lines/{tine['similar'].id}"
        assert client.get(f"{base}/candidates").status_code == 404
        assert client.post(f"{base}/accept").status_code == 404
        assert client.post(f"{base}/undo").status_code == 404
        assert client.post(f"{base}/links", json={"file_ids": [tine["taxi"].id]}).status_code == 404
        assert client.put(base, json={"no_receipt_needed": True}).status_code == 404
        assert client.post("/api/payments/2026/package").status_code == 409
        assert len(_pairs(db_session, "suggested")) == 1

    def test_pages(self, client: TestClient, monkeypatch):
        _login(monkeypatch, "alice")
        page = client.get("/payments/2026")
        assert page.status_code == 200 and "payments.js" in page.text
        assert client.get("/payments/1800").status_code == 404
        assert client.get("/payments", follow_redirects=False).status_code == 302


@pytest.mark.integration
class TestStartPage:
    """Open suggestions stand under "Needs you" (#1806)."""

    def _cards(self, client: TestClient, monkeypatch, user: str) -> list[str]:
        monkeypatch.setattr(settings, "multi_user_enabled", True)
        monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})
        page = client.get("/", headers={"Accept-Language": "en"})
        assert page.status_code == 200 and "could not load your tasks" not in page.text
        return re.findall(r'id="start-task-payments-(\d+)"', page.text)

    def test_two_suggestions_are_one_entry_until_both_are_decided(
        self, client: TestClient, db_session: Session, tine, tmp_path, monkeypatch
    ):
        _document(db_session, "alice", tmp_path, "Laden", "2026-05-30", "Laden ohne Beleg", 7700)
        pm.run(db_session, "alice")
        db_session.commit()
        assert pm.open_suggestions(db_session, "alice") == {2026: 2}
        assert self._cards(client, monkeypatch, "alice") == ["2026"]
        page = client.get("/", headers={"Accept-Language": "en"}).text
        assert 'href="/payments/2026"' in page and "Payments and receipts 2026" in page
        assert self._cards(client, monkeypatch, "bob") == []
        pm.accept(db_session, tine["similar"])
        db_session.commit()
        assert self._cards(client, monkeypatch, "alice") == ["2026"]
        pm.undo(db_session, tine["missing"])
        db_session.commit()
        assert self._cards(client, monkeypatch, "alice") == []

    def test_new_interface(self, client: TestClient, db_session: Session, tine, monkeypatch):
        monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
        for name, value in (("ui_interface_mode", "optional"), ("multi_user_enabled", True), ("auth_enabled", True)):
            monkeypatch.setattr(settings, name, value)
        pm.run(db_session, "alice")
        db_session.commit()
        with signed_in(client, "alice"):
            page = client.get("/").text
            data = client.get("/api/mobile/start").json()
        assert 'class="askcard" href="/payments/2026"' in page and "Suggestions for 2026: 1" in page
        assert data["open_total"] == 1
        assert [(c["key"], c["path"], c["title"], c["count"]) for c in data["cards"]] == [
            ("payments", "/payments/2026", "2026", 1)
        ]
        with signed_in(client, "bob"):
            assert "/payments/2026" not in client.get("/").text


@pytest.fixture
def due(db_session: Session, tine):
    """The invoice of the hoster with its payment reminder and the open question about it."""
    record = tine["hosting"]
    fact = db_session.query(DocumentFact).filter_by(file_id=record.id).one()
    item = produce_fact_due(db_session, fact, record)
    db_session.commit()
    return fact, item


@pytest.mark.unit
class TestPaidInvoices:
    """A payment that was found closes the payment reminder of the invoice (#1939)."""

    def test_a_certain_match_closes_the_reminder_and_undo_opens_it(self, db_session: Session, tine, due):
        fact, item = due
        pm.run(db_session, "alice")
        assert (fact.status, fact.paid_on, fact.paid_line_id) == ("done", date(2026, 4, 2), tine["iban"].id)
        assert fact.resolved_at is not None
        assert (item.state, item.answered_via) == ("answered", "payment")
        pm.undo(db_session, tine["iban"])
        assert (fact.status, fact.paid_on, fact.paid_line_id, fact.resolved_at) == ("open", None, None, None)
        assert (item.state, item.answered_via, item.answered_at) == ("open", None, None)
        pm.run(db_session, "alice")
        assert fact.status == "open"

    def test_a_mere_suggestion_changes_nothing_until_yes(self, db_session: Session, tine, due):
        fact, item = due
        tine["iban"].counterparty_key = None
        tine["hosting"].ai_metadata = json.dumps({"date": "2026-04-01", "correspondent": "Hoster AG"})
        pm.run(db_session, "alice")
        assert (tine["iban"].id, tine["hosting"].id) in _pairs(db_session, "suggested")
        assert (fact.status, item.state) == ("open", "open")
        pm.accept(db_session, tine["iban"])
        assert (fact.status, item.state) == ("done", "answered")

    def test_a_suggestion_that_becomes_certain(self, db_session: Session, tine, due):
        key, tine["iban"].counterparty_key = tine["iban"].counterparty_key, None
        pm.run(db_session, "alice")
        assert due[0].status == "open"
        tine["iban"].counterparty_key = key
        pm.run(db_session, "alice")
        assert due[0].status == "done"

    def test_linked_by_hand(self, db_session: Session, tine, due):
        pm.link(db_session, tine["iban"], [int(tine["hosting"].id)])
        assert due[0].status == "done"

    @pytest.mark.parametrize("change", [{"amount_cents": 5000}, {"currency": "USD"}, {"amount_cents": None}])
    def test_another_amount_stays_open(self, db_session: Session, tine, due, change):
        for name, value in change.items():
            setattr(due[0], name, value)
        pm.link(db_session, tine["iban"], [int(tine["hosting"].id)])
        assert (due[0].status, due[1].state) == ("open", "open")

    def test_money_that_came_in_pays_nothing(self, db_session: Session, tine, due):
        back = _line(db_session, tine["shop"], "2026-04-05", 4990, "Hoster", "Rücklastschrift")
        pm.link(db_session, back, [int(tine["hosting"].id)])
        assert due[0].status == "open"

    @pytest.mark.parametrize("first", ["open", "done"])
    def test_several_instalments_stay_open(self, db_session: Session, tine, due, first):
        db_session.add(
            DocumentFact(
                file_id=tine["hosting"].id, owner_id="alice", kind="payment_due", label="Rate 1", amount_cents=4990,
                currency="EUR", due_date=date(2026, 3, 20), status=first,
            )
        )  # fmt: skip
        db_session.flush()
        pm.run(db_session, "alice")
        assert (tine["iban"].id, tine["hosting"].id) in _pairs(db_session, "linked")
        assert due[0].status == "open"

    def test_undo_leaves_what_a_person_closed(self, db_session: Session, tine, due):
        fact, item = due
        answer_question(db_session, item.id, "done", "alice", "web")
        pm.run(db_session, "alice")
        assert fact.paid_on is None
        pm.undo(db_session, tine["iban"])
        assert (fact.status, item.state) == ("done", "answered")

    def test_a_person_can_take_over(self, client: TestClient, db_session: Session, tine, due, monkeypatch):
        fact, _ = due
        _login(monkeypatch, "alice")
        pm.run(db_session, "alice")
        db_session.commit()
        assert client.get(f"/api/files/{tine['hosting'].id}/facts").json()["facts"][0]["paid_on"] == "2026-04-02"
        opened = client.patch(f"/api/facts/{fact.id}", json={"status": "open"}).json()
        assert (opened["status"], opened["paid_on"]) == ("open", None)
        pm.run(db_session, "alice")  # the link is still there and does not close it again
        assert fact.status == "open"
        client.patch(f"/api/facts/{fact.id}", json={"status": "done"})
        client.post(f"/api/payments/lines/{tine['iban'].id}/undo")
        db_session.refresh(fact)
        assert fact.status == "done"

    def test_undo_keeps_one_open_question(self, db_session: Session, tine, due):
        fact, item = due
        pm.run(db_session, "alice")
        other = produce_fact_due(db_session, fact, tine["hosting"])
        assert other.id != item.id
        pm.undo(db_session, tine["iban"])
        assert db_session.query(AttentionItem).filter_by(kind="fact_due", state="open").all() == [other]

    @pytest.mark.parametrize("reader,seen", [("alice", "2026-04-02"), ("bob", None)])
    def test_the_date_is_for_the_owner_alone(
        self, client: TestClient, db_session: Session, tine, due, monkeypatch, reader, seen
    ):
        tenant, tribe = ensure_document_scope(db_session, "alice")
        db_session.add(TribeMembership(tenant_id=tenant, tribe_id=tribe, user_id="bob", role="member"))
        record = tine["hosting"]
        record.tenant_id, record.tribe_id, record.is_private = tenant, tribe, False
        pm.run(db_session, "alice")
        db_session.commit()
        monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
        for name, value in (("ui_interface_mode", "optional"), ("multi_user_enabled", True), ("auth_enabled", True)):
            monkeypatch.setattr(settings, name, value)
        with signed_in(client, reader):
            facts = client.get(f"/api/files/{record.id}/facts").json()["facts"]
            page = client.get(f"/files/{record.id}", headers={"Accept-Language": "en"})
            done = client.get("/upcoming?status=done", headers={"Accept-Language": "en"}).text
        assert [(fact["status"], fact["paid_on"]) for fact in facts] == [("done", seen)]
        assert page.status_code == 200 and "letterpage" in page.text
        for text in (page.text, done):
            assert ("according to the bank statement" in text) is bool(seen)

    def test_a_document_given_away_forgets_the_payment(self, db_session: Session, tine, due, monkeypatch):
        tenant, tribe = ensure_document_scope(db_session, "alice")
        db_session.add(TribeMembership(tenant_id=tenant, tribe_id=tribe, user_id="bob", role="member"))
        tine["hosting"].tenant_id, tine["hosting"].tribe_id = tenant, tribe
        pm.run(db_session, "alice")
        db_session.commit()
        monkeypatch.setattr("app.utils.document_transfer.drop_vector_chunks", lambda _records: None)
        home = db_session.get(Tribe, tribe)
        transfer(db_session, [tine["hosting"]], actor_id="alice", tribe=home, target_id="bob", visibility="private")
        db_session.commit()
        db_session.expire_all()
        assert (due[0].owner_id, due[0].status, due[0].paid_on) == ("bob", "done", None)


@pytest.fixture
def earlier(db_session: Session, tine, due):
    """The payment of the hoster was linked before links closed reminders."""
    line, record = tine["iban"], tine["hosting"]
    db_session.add(PaymentLink(owner_id="alice", line_id=line.id, file_id=record.id, status="linked", rule="iban"))
    db_session.commit()
    return due


@pytest.mark.unit
class TestLinkedEarlier:
    """The run over payments that were linked before links closed reminders (#1970)."""

    def test_a_trial_run_changes_nothing(self, db_session: Session, tine, earlier):
        fact, item = earlier
        found = pm.close_linked_earlier(db_session, "alice", apply=False)
        assert not db_session.dirty and not db_session.new
        assert (found["dry_run"], found["links"], found["closed"], found["reopened"]) == (True, 1, 1, 0)
        assert found["documents"] == [
            {"file_id": tine["hosting"].id, "line_id": tine["iban"].id, "paid_on": "2026-04-02"}
        ]
        assert (fact.status, fact.paid_on, item.state) == ("open", None, "open")

    def test_a_second_run_closes_nothing_more(self, db_session: Session, tine, earlier):
        fact, item = earlier
        assert pm.close_linked_earlier(db_session, "alice", apply=True)["closed"] == 1
        assert (fact.status, fact.paid_on, fact.paid_line_id) == ("done", date(2026, 4, 2), tine["iban"].id)
        assert (item.state, item.answered_via) == ("answered", "payment")
        closed_at = fact.resolved_at
        assert pm.close_linked_earlier(db_session, "alice", apply=True)["closed"] == 0
        assert fact.resolved_at == closed_at
        pm.undo(db_session, tine["iban"])
        assert (fact.status, item.state) == ("open", "open")

    @pytest.mark.parametrize("first", ["payment", "person"])
    def test_what_a_person_opened_again_stays_open(
        self, client: TestClient, db_session: Session, tine, earlier, monkeypatch, first
    ):
        fact, _ = earlier
        _login(monkeypatch, "alice")
        if first == "payment":
            pm.close_linked_earlier(db_session, "alice", apply=True)
            db_session.commit()
        else:
            client.patch(f"/api/facts/{fact.id}", json={"status": "done"})
        client.patch(f"/api/facts/{fact.id}", json={"status": "open"})
        # Reading the document again replaces the fact and must not forget it.
        again = {name: getattr(fact, name) for name in ("kind", "due_date", "amount_cents", "currency", "label")}
        replace_ai_facts(db_session, tine["hosting"], [{**again, "iban": None}], today=date(2026, 4, 3))
        db_session.expire_all()
        found = pm.close_linked_earlier(db_session, "alice", apply=True)
        assert (found["closed"], found["reopened"]) == (0, 1)
        assert db_session.query(DocumentFact).filter_by(file_id=tine["hosting"].id).one().status == "open"

    def test_only_links_that_hold_and_only_own_ones(self, db_session: Session, tine, earlier):
        link = db_session.query(PaymentLink).one()
        assert pm.close_linked_earlier(db_session, "bob", apply=True)["links"] == 0
        for status in ("suggested", "rejected"):
            link.status = status
            db_session.flush()
            assert pm.close_linked_earlier(db_session, "alice", apply=True)["links"] == 0
        link.status, tine["hosting"].owner_id = "linked", "bob"
        db_session.flush()
        assert pm.close_linked_earlier(db_session, "alice", apply=True)["links"] == 0
        assert earlier[0].status == "open"

    def test_an_invoice_paid_twice_counts_once(self, db_session: Session, tine, earlier):
        twice = _line(db_session, tine["shop"], "2026-04-20", -4990, "Hoster", "nochmal")
        db_session.add(
            PaymentLink(
                owner_id="alice", line_id=twice.id, file_id=tine["hosting"].id, status="linked", rule="user"
            )
        )  # fmt: skip
        db_session.flush()
        trial = pm.close_linked_earlier(db_session, "alice", apply=False)
        assert (trial["links"], trial["closed"]) == (2, 1)
        assert pm.close_linked_earlier(db_session, "alice", apply=True)["documents"] == trial["documents"]
        assert earlier[0].paid_on == date(2026, 4, 2)

    def test_the_command_needs_the_switch_and_the_own_token(self, db_session: Session, earlier, monkeypatch):
        from app.cli import cli

        fact, _ = earlier
        call = ["payments-close", "--owner", "alice"]
        monkeypatch.setattr("app.utils.user_scope.get_current_owner_id", lambda _request: "alice")
        with patch("app.cli._get_token", return_value="t"), patch("app.database.SessionLocal", lambda: db_session):
            assert json.loads(CliRunner().invoke(cli, call).output)["closed"] == 1
            assert CliRunner().invoke(cli, [*call, "--apply"]).exit_code != 0
            assert CliRunner().invoke(cli, ["payments-close", "--owner", "bob"]).exit_code != 0
            assert db_session.get(DocumentFact, fact.id).status == "open"
            monkeypatch.setattr(settings, "paid_invoices_backfill_enabled", True)
            assert json.loads(CliRunner().invoke(cli, [*call, "--apply"]).output)["closed"] == 1
        assert db_session.get(DocumentFact, fact.id).status == "done"
