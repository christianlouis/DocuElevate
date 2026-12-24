"""Bank lines from CSV, CAMT.053, MT940 and statement PDFs (#1632): formats, no duplicates, proof, scoping."""

import json
import re
import shutil
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from fpdf import FPDF
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BankLine, FileRecord, FinancialAccount, FinancialAccountDocument, TribeMembership
from app.services.bank_lines import read_statement, store_lines
from app.services.fints_client import Line
from app.tasks.bank_statements import read_bank_statement
from app.utils import bank_import
from app.utils.bank_import import ImportProblem, cents, read_file
from app.utils.bank_statement_pdf import read_text
from app.utils.financial_accounts import number_key
from app.utils.tribe_scope import ensure_document_scope

GIRO = "DE89370400440532013000"
SAVINGS = "DE02120300000000202051"
PAYEE = "DE02500105170137075030"

DKB = f'''"Girokonto";"{GIRO}"
"Kontostand vom 30.11.2026:";"1.234,56 €"
""
"Buchungsdatum";"Wertstellung";"Status";"Zahlungspflichtige*r";"Zahlungsempfänger*in";"Verwendungszweck";"Umsatztyp";"IBAN";"Betrag (€)";"Gläubiger-ID"
"30.11.26";"30.11.26";"Gebucht";"Erika Muster";"Stadtwerke";"Rechnung 4711";"Ausgang";"{PAYEE}";"-1.050,20";""
"28.11.26";"28.11.26";"Gebucht";"Arbeitgeber GmbH";"Erika Muster";"Gehalt";"Eingang";"";"2.500";""
"27.11.26";"";"Vorgemerkt";"Erika Muster";"Laden";"";"Ausgang";"";"-5";""
'''
SPARKASSE = f'''"Auftragskonto";"Buchungstag";"Valutadatum";"Buchungstext";"Verwendungszweck";"Glaeubiger ID";"Beguenstigter/Zahlungspflichtiger";"Kontonummer/IBAN";"BIC (SWIFT-Code)";"Betrag";"Waehrung";"Info"
"{GIRO}";"30.11.26";"01.12.26";"FOLGELASTSCHRIFT";"Beitrag 11/26";"";"Verein für Übungen";"{PAYEE}";"X";"-12,50";"EUR";"Umsatz gebucht"
"{GIRO}";"30.11.26";"30.11.26";"KARTENZAHLUNG";"Danke";"";"Bäckerei";"";"";"-3,00";"EUR";"Umsatz gebucht"
"{GIRO}";"30.11.26";"30.11.26";"KARTENZAHLUNG";"Danke";"";"Bäckerei";"";"";"-3,00";"EUR";"Umsatz gebucht"
"{GIRO}";"30.11.26";"30.11.26";"KARTENZAHLUNG";"Danke";"";"Kiosk";"";"";"-1,00";"EUR";"Umsatz vorgemerkt"
'''
PAYPAL = """"Datum","Uhrzeit","Zeitzone","Name","Typ","Status","Währung","Brutto","Entgelt","Netto","Rechnungsnummer"
"02.11.2026","10:00:00","CET","Shop A","Zahlung","Abgeschlossen","EUR","-19,99","0,00","-19,99","R-1"
"03.11.2026","10:00:00","CET","Kunde B","Zahlung","Abgeschlossen","USD","100,00","-3,40","96,60",""
"04.11.2026","10:00:00","CET","Shop C","Autorisierung","Ausstehend","EUR","-5,00","0,00","-5,00",""
"""
CAMT = f"""<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.08"><BkToCstmrStmt><Stmt>
<Acct><Id><IBAN>{GIRO}</IBAN></Id></Acct>
<Ntry><Amt Ccy="EUR">49.90</Amt><CdtDbtInd>DBIT</CdtDbtInd><Sts><Cd>BOOK</Cd></Sts>
<BookgDt><Dt>2026-11-05</Dt></BookgDt><ValDt><Dt>2026-11-06</Dt></ValDt>
<NtryDtls><TxDtls><Refs><EndToEndId>RE-2026-77</EndToEndId></Refs>
<RltdPties><Cdtr><Pty><Nm>Druckerei Blau</Nm></Pty></Cdtr><CdtrAcct><Id><IBAN>{PAYEE}</IBAN></Id></CdtrAcct></RltdPties>
<RmtInf><Ustrd>Rechnung RE-2026-77</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry>
<Ntry><Amt Ccy="EUR">1000.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Sts><Cd>BOOK</Cd></Sts>
<BookgDt><Dt>2026-11-07</Dt></BookgDt><AddtlNtryInf>Gutschrift</AddtlNtryInf></Ntry>
<Ntry><Amt Ccy="EUR">1.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><Sts><Cd>PDNG</Cd></Sts></Ntry>
</Stmt></BkToCstmrStmt></Document>"""
MT940 = f""":20:STARTUMS
:25:{GIRO}
:28C:0
:60F:C261031EUR100,00
:61:2611051105DR49,90N033NONREF
:86:177?00ONLINE-UEBERWEISUNG?20Rechnung RE-2026-77?30DEUTDEDBXXX?31{PAYEE}?32Druckerei Blau
:62F:C261105EUR50,10
-
"""
UNKNOWN = """Tag;Text;Raus;Rein
05.11.2026;Druckerei Blau;49,90;
07.11.2026;Kunde;;1.000,00
"""

# What "pdftotext -layout" returns for the statements the rules were written for, with invented content.
DKB_PDF = f"""
  Kontoauszug 11/2026                                                          Seite 1 von 2
  Girokonto 0532013000, {GIRO}
   Datum       Erläuterung                                Betrag Soll EUR       Betrag Haben EUR
               Kontostand am 31.10.2026, Auszug Nr. 10                                   100,00
   05.11.2026 Überweisung                                          -49,90
               Druckerei Blau
               Rechnung RE-2026-77 vom 01.11.2026
   07.11.2026 Zahlungseingang / Wert: 08.11.2026                                       1.000,00
               Kunde GmbH
  Deutsche Bank AG   BIC: XXXXDEFFXXX                                          Seite 1 von 2
\f
   Datum       Erläuterung                                Betrag Soll EUR       Betrag Haben EUR
   30.11.2026 Lastschrift                                          -50,10
               Verein
               Kontostand am 30.11.2026 um 20:00 Uhr                                   1.000,00
"""
CARD_PDF = """
Ihre Abrechnung vom 24.10.2026 bis 23.11.2026                 Kartennummer 4111 XXXX XXXX 1234
Datum    Datum    Angabe des Unternehmens /        Währung   Betrag   Kurs     Betrag in
Beleg    Buchung  Verwendungszweck                                                   EUR
         24.10.26 Saldo letzte Abrechnung                                       200,00 -
27.10.26 27.10.26 Ausgleich Kreditkarte                                         200,00 +
02.11.26 03.11.26 Software Shop, Dublin            USD       10,00    1,1000      9,09 -
                  Zwischensumme von Seite 1                                       9,09 -
05.11.26 06.11.26 Buchladen, Köln                                                20,00 -
                  Neuer Saldo                                                    29,09 -
"""
AMEX_PDF = """
   Saldo der letzten       Gutschriften     Neue Belastungen     Neuer Saldo
   Abrechnung in EUR       in EUR           in EUR               in EUR
        1.000,00 -           1.000,00 +         29,99 =              29,99
Transaktionen          vom 24.12.26 bis 23.01.27
Umsatz vom  Buchungsdatum  Details                       Betrag in Fremdwährung   Betrag EUR
28.12       28.12          ZAHLUNG/ÜBERWEISUNG ERHALTEN BESTEN DANK               1.000,00
                           GUTSCHRIFT
05.01       06.01          BUCHLADEN KOELN                                           29,99
"""
COLUMNS_PDF = """
Kontoauszug Nummer 11 / 2026 vom 01.11.2026 bis 30.11.2026
Bu.Tag   Wert     Wir haben für Sie gebucht         Belastung in EUR   Gutschrift in EUR
05.11.   05.11.   Überweisung                                  49,90
                  Druckerei Blau
07.11.   07.11.   Zahlungseingang                                               1.000,00
                  Kunde GmbH
ALTER KONTOSTAND        100,00 H EUR
NEUER KONTOSTAND      1.050,10 H EUR
"""
REPORT_PDF = f"""
Finanzreport Nr. 11 per 30.11.2026
Ihre Salden                          IBAN                             Saldo in EUR
Girokonto                            DE89 3704 0044 0532 0130 00          +50,10
Tagesgeld PLUS-Konto                 DE02 1203 0000 0000 2020 51       +1.000,00

Girokonto
Buchungstag  Vorgang             Auftraggeber/Empfänger     Buchungstext       Ausgang
Alter Saldo  31.10.2026                                                        +100,00
05.11.2026   Lastschrift /       Druckerei Blau             Rechnung            -49,90
05.11.2026   Belastung
Neuer Saldo  30.11.2026                                                         +50,10

Tagesgeld PLUS-Konto
Alter Saldo  31.10.2026                                                        +900,00
10.11.2026   Übertrag / Einlage  Erika Muster               Sparen             +100,00
Neuer Saldo  30.11.2026                                                      +1.000,00
"""  # noqa: F541


def _amounts(lines: list[Line]) -> list[int]:
    return [line.amount_cents for line in lines]


@pytest.mark.unit
class TestFiles:
    def test_dkb(self):
        found = read_file(DKB.encode())
        assert found.format_name == "DKB" and found.own_ibans == {GIRO} and found.pending == 1
        assert found.lines == [
            Line(date(2026, 11, 30), date(2026, 11, 30), -105020, "EUR", "Stadtwerke", "Rechnung 4711", PAYEE),
            Line(date(2026, 11, 28), date(2026, 11, 28), 250000, "EUR", "Arbeitgeber GmbH", "Gehalt", None),
        ]

    def test_sparkasse_in_windows_encoding(self):
        found = read_file(SPARKASSE.encode("cp1252"))
        assert _amounts(found.lines) == [-1250, -300, -300] and found.pending == 1
        assert found.lines[0].counterparty == "Verein für Übungen"
        assert found.lines[0].reference == "Beitrag 11/26 FOLGELASTSCHRIFT"

    def test_paypal_net_amounts_and_currency(self):
        found = read_file(PAYPAL.encode("utf-8-sig"))
        assert [(line.amount_cents, line.currency) for line in found.lines] == [(-1999, "EUR"), (9660, "USD")]

    def test_camt(self):
        found = read_file(CAMT.encode())
        assert found.source == "camt" and found.own_ibans == {GIRO} and found.pending == 1
        assert found.lines[0] == Line(
            date(2026, 11, 5),
            date(2026, 11, 6),
            -4990,
            "EUR",
            "Druckerei Blau",
            "Rechnung RE-2026-77 RE-2026-77",
            PAYEE,
        )
        assert found.lines[1].amount_cents == 100000 and found.lines[1].reference == "Gutschrift"

    def test_camt_with_a_document_type_is_refused(self):
        evil = CAMT.replace("<Document", '<!DOCTYPE x [<!ENTITY a "b">]><Document', 1)
        with pytest.raises(ImportProblem, match="unknown_format"):
            read_file(evil.encode())

    def test_mt940(self):
        found = read_file(MT940.encode())
        assert found.source == "mt940" and found.own_ibans == {GIRO}
        assert _amounts(found.lines) == [-4990]
        assert found.lines[0].counterparty_iban == PAYEE

    def test_unknown_csv_asks_and_uses_the_mapping(self):
        asked = read_file(UNKNOWN.encode())
        assert asked.columns == ["Tag", "Text", "Raus", "Rein"] and len(asked.sample) == 2 and not asked.lines
        mapping = {"date": "Tag", "counterparty": "Text", "debit": "Raus", "credit": "Rein"}
        found = read_file(UNKNOWN.encode(), bank_import.check_mapping(mapping))
        assert _amounts(found.lines) == [-4990, 100000]
        with pytest.raises(ImportProblem, match="mapping_incomplete"):
            bank_import.check_mapping({"date": "Tag"})

    @pytest.mark.parametrize(
        ("content", "code"),
        [
            (b"  ", "empty"),
            (b"%PDF-1.7 x", "not_an_export"),
            (b"hello world", "unknown_format"),
            (b"<html></html>", "unknown_format"),
            (b"x" * (bank_import.MAX_BYTES + 1), "too_large"),
            (SPARKASSE.split("\n", maxsplit=1)[0].encode() + b"\n", "no_lines"),
        ],
    )
    def test_refused(self, content, code):
        with pytest.raises(ImportProblem) as problem:
            read_file(content)
        assert problem.value.code == code

    @pytest.mark.parametrize(
        ("text", "comma", "value"),
        [("1.234,56 €", True, 123456), ("-1,234.5", False, -123450), ("12,00-", True, -1200), ("−7", True, -700),
         ("abc", True, None), ("", True, None), ("1.050", True, 105000)],
    )  # fmt: skip
    def test_cents(self, text, comma, value):
        assert cents(text, comma) == value

    def test_every_built_in_format_names_its_columns(self):
        for layout in bank_import.csv_formats():
            names = {bank_import._key(name) for name in layout["match"]}
            assert {bank_import._key(layout["date"]), bank_import._key(layout["amount"])} <= names


@pytest.mark.unit
class TestStatementText:
    def test_signs_in_columns_over_two_pages(self):
        (block,) = read_text(DKB_PDF).blocks
        assert _amounts(block.lines) == [-4990, 100000, -5010]
        assert block.lines[0].counterparty == "Druckerei Blau"
        assert "RE-2026-77" in block.lines[0].reference

    def test_card_with_signs_behind(self):
        (block,) = read_text(CARD_PDF).blocks
        assert _amounts(block.lines) == [20000, -909, -2000]
        assert block.lines[1].booking_date == date(2026, 11, 2) and block.lines[1].value_date == date(2026, 11, 3)

    def test_card_without_signs_and_years_across_new_year(self):
        (block,) = read_text(AMEX_PDF).blocks
        assert _amounts(block.lines) == [100000, -2999]
        assert [line.booking_date for line in block.lines] == [date(2026, 12, 28), date(2027, 1, 5)]

    def test_amounts_by_column_with_balances_at_the_end(self):
        (block,) = read_text(COLUMNS_PDF).blocks
        assert _amounts(block.lines) == [-4990, 100000]

    def test_several_accounts_in_one_report(self):
        blocks = {block.iban: _amounts(block.lines) for block in read_text(REPORT_PDF).blocks}
        assert blocks == {GIRO: [-4990], SAVINGS: [10000]}

    def test_nothing_without_proof(self):
        found = read_text(DKB_PDF.replace("-50,10", "-50,11"))
        assert found.blocks == [] and found.unproven
        assert not read_text("Sehr geehrte Damen und Herren").unproven


def _account(db: Session, owner: str = "alice", iban: str = GIRO, **more) -> FinancialAccount:
    key, last4, _ = number_key(iban)
    account = FinancialAccount(
        owner_id=owner, institution="Testbank", number_hash=key, number_last4=last4, status="confirmed", **more
    )
    db.add(account)
    db.commit()
    return account


@pytest.fixture(autouse=True)
def _matching(monkeypatch) -> list:
    """New lines start the matching with receipts (#1606); there is no broker in a test."""
    queued: list = []
    monkeypatch.setattr("app.tasks.payment_matching.match_payments.delay", lambda *args: queued.append(args))
    return queued


@pytest.fixture(autouse=True)
def _poppler(monkeypatch) -> None:
    """Use the text next to the PDF where pdftotext is not installed (CI); the rules themselves run everywhere."""
    if shutil.which("pdftotext") is None:
        monkeypatch.setattr(
            "app.utils.bank_statement_pdf.pdf_text", lambda path: Path(path).with_suffix(".txt").read_text("utf-8")
        )


def _pdf(path: Path, text: str) -> Path:
    path.with_suffix(".txt").write_text(text, "utf-8")
    pdf = FPDF(orientation="landscape")
    pdf.set_font("Courier", size=9)
    for page in text.split("\f"):
        pdf.add_page()
        for row in page.split("\n"):
            pdf.cell(0, 4, row, new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(path))
    return path


def _record(db: Session, path: Path, account: FinancialAccount | None, owner: str = "alice") -> FileRecord:
    record = FileRecord(
        filehash="a" * 64, original_filename="a.pdf", local_filename="a.pdf", file_size=1, owner_id=owner,
        original_file_path=str(path),
    )  # fmt: skip
    db.add(record)
    db.flush()
    if account is not None:
        db.add(FinancialAccountDocument(account_id=account.id, file_id=record.id, owner_id=owner))
    db.commit()
    return record


@pytest.mark.unit
class TestStore:
    def test_same_payment_from_three_sources_is_one_line(self, db_session: Session):
        account = _account(db_session)
        day = date(2026, 11, 5)
        assert store_lines(db_session, account, [Line(day, day, -4990, "EUR", "Druckerei", "RE 77")]) == 1
        csv_line = Line(day, day, -4990, "EUR", "DRUCKEREI BLAU GMBH", "Rechnung RE-77", PAYEE)
        assert store_lines(db_session, account, [csv_line], "csv") == 0
        # The statement names the value date as booking date.
        pdf_line = Line(date(2026, 11, 6), day, -4990, "EUR", "Überweisung", "Druckerei Blau")
        assert store_lines(db_session, account, [pdf_line, pdf_line], "pdf") == 1
        row = db_session.query(BankLine).order_by(BankLine.id).first()
        assert row.counterparty == "Druckerei" and row.counterparty_key == number_key(PAYEE)[0]

    def test_equal_lines_of_one_source_stay_separate(self, db_session: Session):
        account = _account(db_session)
        day = date(2026, 11, 5)
        bread = Line(day, day, -300, "EUR", "Bäckerei", "Danke")
        assert store_lines(db_session, account, [bread, bread], "csv") == 2
        assert store_lines(db_session, account, [bread, bread, bread], "csv") == 1
        assert store_lines(db_session, account, [Line(day, day, -300, "EUR", "Kiosk", "Danke")], "csv") == 1

    def test_statement_pdf_by_rule_without_ai(self, db_session: Session, tmp_path, monkeypatch):
        def no_ai(*args, **kwargs):
            raise AssertionError("no AI call may happen")

        monkeypatch.setattr("app.utils.ai_provider.get_ai_provider", no_ai)
        account = _account(db_session)
        record = _record(db_session, _pdf(tmp_path / "a.pdf", DKB_PDF), account)
        assert read_statement(db_session, record, record.original_file_path) == {"status": "read", "new": 3}
        assert read_statement(db_session, record, record.original_file_path) == {"status": "read", "new": 0}
        rows = db_session.query(BankLine).all()
        assert sorted(row.amount_cents for row in rows) == [-5010, -4990, 100000]
        assert {(row.file_id, row.source, row.owner_id) for row in rows} == {(record.id, "pdf", "alice")}

    def test_scan_is_read_from_its_recognised_text(self, db_session: Session, tmp_path):
        """A scanned statement has no text layer. The balances still have to prove what was recognised."""
        record = _record(db_session, _pdf(tmp_path / "a.pdf", ""), _account(db_session))
        scanned = re.sub(r"(\d),(\d\d)$", r"\1, \2", DKB_PDF, flags=re.MULTILINE)
        assert scanned != DKB_PDF
        record.ocr_text = scanned.replace("50, 10", "50, 11")
        assert read_statement(db_session, record, record.original_file_path) == {"status": "unproven", "new": 0}
        record.ocr_text = scanned
        assert read_statement(db_session, record, record.original_file_path) == {"status": "read", "new": 3}

    def test_report_fills_only_own_accounts(self, db_session: Session, tmp_path):
        giro = _account(db_session)
        _account(db_session, "bob", SAVINGS)  # somebody else has the second account
        record = _record(db_session, _pdf(tmp_path / "a.pdf", REPORT_PDF), giro)
        assert read_statement(db_session, record, record.original_file_path)["new"] == 1
        assert db_session.query(BankLine).one().account_id == giro.id
        savings = _account(db_session, "alice", SAVINGS)
        assert read_statement(db_session, record, record.original_file_path)["new"] == 1
        assert db_session.query(BankLine).filter(BankLine.account_id == savings.id).one().amount_cents == 10000

    def test_a_document_without_an_account_is_left_alone(self, db_session: Session, tmp_path):
        record = _record(db_session, _pdf(tmp_path / "a.pdf", DKB_PDF), None)
        assert read_statement(db_session, record, record.original_file_path)["status"] == "not_linked"

    def test_task(self, db_session: Session, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "workdir", str(tmp_path))
        monkeypatch.setattr("app.tasks.bank_statements.SessionLocal", lambda: db_session)
        record = _record(db_session, _pdf(tmp_path / "a.pdf", DKB_PDF), _account(db_session))
        file_id = record.id
        assert read_bank_statement(file_id) == {"status": "read", "new": 3}
        assert read_bank_statement(999) == {"status": "no_pdf", "new": 0}


def _login(monkeypatch, user: str) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})
    monkeypatch.setattr("app.api.financial_accounts.get_current_owner_id", lambda request: user)


def _send(client: TestClient, account: int, content: str, apply: bool = False, mapping: dict | None = None):
    data = {"apply": str(apply).lower()}
    if mapping:
        data["mapping"] = json.dumps(mapping)
    return client.post(
        f"/api/financial-accounts/{account}/import", data=data, files={"file": ("x.csv", content.encode(), "text/csv")}
    )


@pytest.mark.unit
class TestApi:
    @pytest.mark.parametrize(("content", "count"), [(DKB, 2), (SPARKASSE, 3), (PAYPAL, 2), (CAMT, 2), (MT940, 1)])
    def test_import_twice_adds_nothing(
        self, client: TestClient, db_session: Session, monkeypatch, content, count, _matching
    ):
        _login(monkeypatch, "alice")
        account = _account(db_session).id
        preview = _send(client, account, content).json()
        assert (preview["status"], preview["new"]) == ("preview", count)
        assert db_session.query(BankLine).count() == 0  # the check stores nothing
        assert _send(client, account, content, apply=True).json()["new"] == count
        assert _send(client, account, content, apply=True).json()["new"] == 0
        assert db_session.query(BankLine).count() == count
        assert _matching == [("alice",)]  # once, for the new lines

    def test_mapping_is_remembered_and_can_be_forgotten(self, client, db_session: Session, monkeypatch):
        _login(monkeypatch, "alice")
        account = _account(db_session).id
        assert _send(client, account, UNKNOWN).json()["status"] == "needs_mapping"
        mapping = {"date": "Tag", "counterparty": "Text", "debit": "Raus", "credit": "Rein"}
        assert _send(client, account, UNKNOWN, True, mapping).json()["new"] == 2
        assert _send(client, account, UNKNOWN).json()["new"] == 0
        assert client.delete(f"/api/financial-accounts/{account}/csv-mapping").status_code == 204
        assert _send(client, account, UNKNOWN).json()["status"] == "needs_mapping"

    def test_file_of_another_account_is_refused(self, client, db_session: Session, monkeypatch):
        _login(monkeypatch, "alice")
        answer = _send(client, _account(db_session, iban=SAVINGS).id, CAMT, True)
        assert (answer.status_code, answer.json()["detail"]) == (422, "other_account")

    def test_month_view_and_page(self, client, db_session: Session, monkeypatch):
        _login(monkeypatch, "alice")
        account = _account(db_session).id
        _send(client, account, CAMT, True)
        data = client.get(f"/api/financial-accounts/{account}/lines").json()
        assert (data["months"], data["month"], len(data["lines"])) == (["2026-11"], "2026-11", 2)
        assert GIRO not in json.dumps(data) and PAYEE not in json.dumps(data)
        assert client.get(f"/api/financial-accounts/{account}/lines?month=2026-13").status_code == 422
        assert "financialAccount(" in client.get(f"/account/financial-accounts/{account}").text

    def test_read_statements_queues_only_unread_ones(self, client, db_session: Session, monkeypatch, tmp_path):
        _login(monkeypatch, "alice")
        account = _account(db_session)
        record = _record(db_session, _pdf(tmp_path / "a.pdf", DKB_PDF), account)
        queued: list[int] = []
        monkeypatch.setattr("app.api.bank_lines.read_bank_statement.delay", queued.append)
        url = f"/api/financial-accounts/{account.id}/read-statements"
        assert client.post(url).json() == {"queued": 1} and queued == [record.id]
        read_statement(db_session, record, record.original_file_path)
        db_session.commit()
        assert client.post(url).json() == {"queued": 0}

    @pytest.mark.parametrize("stranger", ["bob", "carol"])  # bob is in alice's Tribe, carol in her own
    def test_nobody_else_reaches_the_lines(self, client, db_session: Session, monkeypatch, stranger):
        tenant, tribe = ensure_document_scope(db_session, "alice")
        db_session.add(TribeMembership(tenant_id=tenant, tribe_id=tribe, user_id="bob", role="member"))
        ensure_document_scope(db_session, "carol")
        db_session.commit()
        _login(monkeypatch, "alice")
        account = _account(db_session).id
        _send(client, account, CAMT, True)
        _login(monkeypatch, stranger)
        base = f"/api/financial-accounts/{account}"
        assert client.get(f"{base}/lines").status_code == 404
        assert _send(client, account, DKB, True).status_code == 404
        assert client.post(f"{base}/read-statements").status_code == 404
        assert client.delete(f"{base}/csv-mapping").status_code == 404
        assert db_session.query(BankLine).count() == 2
