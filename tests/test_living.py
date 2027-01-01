"""Contract terms from letters, new prices, utility statements, receipts and important papers (#2147)."""

import datetime as dt
import json
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import Contract, ContractDocument, DocumentFact, FileRecord, LetterDraft
from app.services import contract_reading, papers, price_increase, purchases, utility_statement
from app.utils import letter_details
from app.utils.protection import LEVEL_E
from tests.next_pages import make_letter, make_tribe, signed_in

CONTRACT = (
    "Musterstrom GmbH\nVertragsbestätigung\nIhre Lieferung beginnt am 01.03.2026.\n"
    "Der Vertrag hat eine Laufzeit von 24 Monaten.\n"
    "Sie können ihn mit einer Frist von einem Monat zum Ende der Laufzeit kündigen.\n"
    "Danach läuft er auf unbestimmte Zeit weiter.\n"
)
TERMS = {
    "start_date": {"value": "2026-03-01", "quote": "Ihre Lieferung beginnt am 01.03.2026."},
    "term_months": {"value": 24, "quote": "Der Vertrag hat eine Laufzeit von 24 Monaten."},
    "notice": {"count": 1, "unit": "month", "quote": "Sie können ihn mit einer Frist von einem Monat zum Ende"},
    "renewal": {"months": 0, "quote": "Danach läuft er auf unbestimmte Zeit weiter."},
}
STATEMENT = (
    "Hausverwaltung Beispiel\nNebenkostenabrechnung\nAbrechnungszeitraum 01.01.{year} bis 31.12.{year}\n"
    "Grundsteuer 120,00 EUR\nMüllabfuhr {waste} EUR\nVerwaltungskosten 80,00 EUR\n"
    "Ihr Anteil 1.300,00 EUR\nIhre Vorauszahlung 1.200,00 EUR\nNachzahlung 100,00 EUR\n"
)
ASK = "app.utils.letter_details.ask_model"


@pytest.fixture
def people(client, db_session, monkeypatch):
    """Two people of one Tribe, with the AI for single letters on."""
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "letter_details_ai_enabled", True)
    client.tribe = make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="ben")
    return client


def _letter(db, title, text="", owner="anna", sender="Musterstrom GmbH", **more):
    metadata = {"absender": sender, **more.pop("metadata", {})}
    return make_letter(db, owner, title, ocr_text=text, ai_metadata=json.dumps(metadata), **more)


def _contract(db, file_id=None, **more):
    fields = {"provider": "Musterstrom", "provider_key": "musterstrom", "category": "energy", "status": "active"}
    contract = Contract(owner_id="anna", **{**fields, **more})
    db.add(contract)
    db.flush()
    if file_id:
        db.add(ContractDocument(contract_id=contract.id, file_id=file_id))
    db.commit()
    return int(contract.id)


# ── Terms of a contract (#2144) ──


@pytest.mark.unit
def test_only_what_the_letter_says_is_suggested():
    found = contract_reading.checked(TERMS, CONTRACT)
    assert found["start"]["date"] == "2026-03-01" and found["term"]["months"] == 24
    assert (found["notice"]["count"], found["notice"]["unit"], found["renewal"]["months"]) == (1, "month", 0)
    wrong = {
        "start_date": {"value": "2026-04-01", "quote": TERMS["start_date"]["quote"]},
        "term_months": {"value": 12, "quote": TERMS["term_months"]["quote"]},
        "notice": {"count": 3, "unit": "month", "quote": "Mit einer Frist von drei Monaten."},
        "renewal": {"months": 12, "quote": TERMS["renewal"]["quote"]},
    }
    assert contract_reading.checked(wrong, CONTRACT) == {}
    assert contract_reading.checked({"notice": "x", "term_months": [1]}, CONTRACT) == {}


@pytest.mark.integration
def test_reading_terms_stores_nothing_and_needs_the_own_contract(people, db_session, monkeypatch):
    file_id = _letter(db_session, "Vertragsbestätigung", CONTRACT)
    number = _contract(db_session, file_id)
    url = f"/api/contracts/{number}/read-terms"
    with signed_in(people, "anna", language="de") as c:
        assert 'id="read"' in c.get(f"/contracts/{number}/terms").text
        with patch(ASK, return_value=(json.dumps(TERMS), "m")) as ask:
            answer = c.post(url).json()
        assert ask.call_count == 1 and answer["file_id"] == file_id and answer["found"]["notice"]["count"] == 1
        contract = db_session.get(Contract, number)
        assert contract.start_date is None and contract.notice_count is None
        with patch(ASK, side_effect=RuntimeError("secret detail")):
            failed = c.post(url)
        assert failed.status_code == 409 and "secret" not in failed.text
        with patch(ASK, side_effect=AssertionError("no AI")):
            monkeypatch.setattr(settings, "letter_details_ai_enabled", False)
            assert c.post(url).status_code == 409
            assert 'id="read"' not in c.get(f"/contracts/{number}/terms").text
            monkeypatch.setattr(settings, "letter_details_ai_enabled", True)
            db_session.get(FileRecord, file_id).protection_level = LEVEL_E
            db_session.commit()
            assert c.post(url).status_code == 409
    with signed_in(people, "ben") as c, patch(ASK, side_effect=AssertionError("no AI")):
        assert c.post(url).status_code == 404


# ── A new price (#2151) ──


def _price(db, file_id, cents=4500, **more):
    db.add(
        DocumentFact(
            file_id=file_id, kind="price_change", status="open", amount_cents=cents, currency="EUR", label="Preis", **more
        )
    )  # fmt: skip
    db.commit()


@pytest.mark.integration
def test_a_new_price_is_explained_without_inventing_a_day(people, db_session):
    file_id = _letter(db_session, "Preisanpassung", "Ab 01.03. zahlen Sie 45,00 EUR im Monat.")
    number = _contract(db_session, file_id, price_cents=4000, currency="EUR", period="month")
    _price(db_session, file_id, due_date=dt.date(2027, 3, 1))
    change = price_increase.of_letter(db_session, db_session.get(FileRecord, file_id))
    assert (change.old_cents, change.new_cents, change.year_cents, change.last_day) == (4000, 4500, 6000, None)
    with signed_in(people, "anna", language="de") as c:
        assert f'href="/files/{file_id}/price"' in c.get(f"/files/{file_id}").text
        page = c.get(f"/files/{file_id}/price").text
        assert "60,00" in page and "keinen letzten Tag gefunden" in page and "enwg_2005/__41" in page
        assert f'data-cancel="{number}"' in page and 'data-cents="4500"' in page
        db_session.add(
            DocumentFact(
                file_id=file_id, kind="cancel_by", status="open", label="x", due_date=dt.date(2027, 2, 15),
                evidence="Kündigung bis 15.02.2027 möglich",
            )
        )  # fmt: skip
        db_session.commit()
        page = c.get(f"/files/{file_id}/price").text
        assert (
            "15. Februar 2027" in page
            and "bis 15.02.2027 möglich" in page
            and "keinen letzten Tag gefunden" not in page
        )
        # Noted in the contract: the page still knows what it was before.
        assert c.patch(f"/api/contracts/{number}", json={"price_cents": 4500}).status_code == 200
        page = c.get(f"/files/{file_id}/price").text
        assert "40,00" in page and "60,00" in page and "data-price" not in page
        plain = _letter(db_session, "Brief ohne Preis")
        assert c.get(f"/files/{plain}/price").status_code == 404
    with signed_in(people, "ben") as c:
        assert c.get(f"/files/{file_id}/price").status_code == 404


@pytest.mark.integration
def test_a_price_without_a_contract_or_with_an_odd_old_one(people, db_session):
    alone = _letter(db_session, "Neuer Preis", sender="Unbekannt AG")
    _price(db_session, alone)
    change = price_increase.of_letter(db_session, db_session.get(FileRecord, alone))
    assert change.old_cents is None and change.year_cents is None and not change.rises
    with signed_in(people, "anna") as c:
        page = c.get(f"/files/{alone}/price").text
        assert "does not know the old price" in page and "data-cancel" not in page
    yearly = _letter(db_session, "Neuer Beitrag")
    _contract(db_session, yearly, price_cents=500, currency="EUR", period="month")
    _price(db_session, yearly, 6500)
    assert price_increase.of_letter(db_session, db_session.get(FileRecord, yearly)).old_cents is None


# ── The utility statement (#2145) ──


def _read(year, waste):
    return json.dumps(
        {
            "period": {"from": f"{year}-01-01", "to": f"{year}-12-31"},
            "items": [
                {"name": "Grundsteuer", "share": "120,00"},
                {"name": "Müllabfuhr", "share": waste},
                {"name": "Verwaltungskosten", "share": "80,00"},
                {"name": "Aufzug", "share": "55,00"},
            ],
            "total": "1.300,00", "advance": "1.200,00", "extra": "100,00", "credit": None,
        }
    )  # fmt: skip


@pytest.mark.unit
def test_the_days_of_a_statement():
    assert utility_statement.period_in("vom 01.01.2025 - 31.12.2025") == (dt.date(2025, 1, 1), dt.date(2025, 12, 31))
    assert utility_statement.period_in("Termin am 01.01.2025 bis 03.01.2025") is None
    period = (dt.date(2025, 1, 1), dt.date(2025, 12, 31))
    found = utility_statement.days(period, dt.date(2027, 1, 5))
    assert found == {"due": dt.date(2026, 12, 31), "late": True, "object_by": dt.date(2028, 1, 5)}
    assert utility_statement.days(None, None) == {"due": None, "late": False, "object_by": None}


@pytest.mark.integration
def test_a_statement_is_compared_with_the_year_before(people, db_session):
    def add(year, waste):
        text, day = STATEMENT.format(year=year, waste=waste), f"{year + 1}-10-05"
        sender = "Hausverwaltung Beispiel"
        return _letter(
            db_session, f"Nebenkostenabrechnung {year}", text, sender=sender, metadata={"filename": f"{day}_Brief"}
        )

    old, new = add(2024, "60,00"), add(2025, "95,00")
    with signed_in(people, "anna", language="de") as c:
        assert f'href="/files/{new}/statement"' in c.get(f"/files/{new}").text
        page = c.get(f"/files/{new}/statement").text
        assert "31. Dezember 2026" in page and "5. Oktober 2027" in page and "data-read-statement" in page
        with patch(ASK, side_effect=[(_read(2025, "95,00"), "m"), (_read(2024, "60,00"), "m")]):
            assert c.post(f"/api/files/{new}/statement/read").json() == {"found": True}
        db_session.expire_all()
        kept = utility_statement.stored(db_session.get(FileRecord, new))
        assert [one["name"] for one in kept["items"]] == ["Grundsteuer", "Müllabfuhr", "Verwaltungskosten"]
        assert utility_statement.stored(db_session.get(FileRecord, old))["items"][1]["cents"] == 6000
        page = c.get(f"/files/{new}/statement").text
        assert "35,00" in page and "Frag nach bei: Verwaltungskosten" in page and "data-read-statement" not in page
        other = _letter(db_session, "Stromrechnung")
        assert c.get(f"/files/{other}/statement").status_code == 404
        assert c.post(f"/api/files/{other}/statement/read").status_code == 409
    with signed_in(people, "ben") as c, patch(ASK, side_effect=AssertionError("no AI")):
        assert c.get(f"/files/{new}/statement").status_code == 404
        assert c.post(f"/api/files/{new}/statement/read").status_code == 404
        assert c.post(f"/api/files/{new}/ready-reply", json={"kind": "receipts"}).status_code == 404


@pytest.mark.unit
def test_wrong_sums_are_named():
    items = [{"name": "A", "cents": 5000}]
    assert utility_statement.sums({"items": items, "total": 5000, "advance": 4000, "extra": 1000})["wrong"] == ""
    assert utility_statement.sums({"items": items, "total": 5000, "advance": 4000, "extra": 2000})["wrong"] == "balance"
    assert utility_statement.sums({"items": items, "total": 4000})["wrong"] == "items"
    assert utility_statement.sums({"items": items, "total": 5000, "advance": 6000, "credit": 1000})["balance"] == -1000


@pytest.mark.integration
def test_the_letter_for_the_receipts_keeps_what_was_written(people, db_session):
    text = STATEMENT.format(year=2025, waste="95,00")
    file_id = _letter(db_session, "Nebenkostenabrechnung", text, metadata={"filename": "2026-10-05_Brief"})
    url = f"/api/files/{file_id}/ready-reply"
    with signed_in(people, "anna") as c, patch("app.utils.reply_ai.ask_model", side_effect=AssertionError("no AI")):
        number = c.post(url, json={"kind": "receipts"}).json()["id"]
        body = json.loads(db_session.get(LetterDraft, number).content)["body"]
        assert "Einsicht in die Belege" in body and "01.01.2025 bis 31.12.2025" in body and "fehlt]" not in body
        assert c.patch(f"/api/reply-drafts/{number}", json={"body": "Mein eigener Text."}).status_code == 200
        again = c.post(url, json={"kind": "receipts"}).json()["id"]
        db_session.expire_all()
        assert again == number and "Mein eigener Text." in db_session.get(LetterDraft, number).content
        assert c.post(url, json={"kind": "defect"}).status_code == 422
        assert c.post(url, json={"kind": "other"}).status_code == 422


# ── Something is broken (#2153) ──


@pytest.mark.integration
def test_a_receipt_shows_the_two_years_and_starts_a_letter(people, db_session):
    fields = {"metadata": {"document_type": "Rechnung", "filename": "2026-05-10_Brief"}, "sender": "Elektro Muster"}
    file_id = _letter(db_session, "Rechnung Waschmaschine", "Waschmaschine 499,00 EUR", **fields)
    hidden = _letter(db_session, "Rechnung Waschmaschine von Ben", "Waschmaschine", owner="ben", **fields)
    with signed_in(people, "anna", language="de") as c:
        assert f'href="/purchases?file={file_id}"' in c.get(f"/files/{file_id}").text
        for query in ({"search": "Waschmaschine"}, {"file": file_id}):
            page = c.get("/purchases", params=query).text
            assert "Rechnung Waschmaschine" in page and "10. Mai 2028" in page and "von Ben" not in page
        assert "data-ready-reply" not in c.get("/purchases").text
        number = c.post(f"/api/files/{file_id}/ready-reply", json={"kind": "defect"}).json()["id"]
        content = json.loads(db_session.get(LetterDraft, number).content)
        assert "Mangel an meinem Kauf vom" in content["subject"] and "[Beschreibung fehlt]" in content["body"]
        assert c.get("/purchases", params={"file": hidden}).status_code == 404


@pytest.mark.unit
@pytest.mark.parametrize(
    ("kind", "title", "expected"),
    [("Rechnung", "Rechnung Fahrrad", True), ("Rechnung", "Stromrechnung", False), ("Brief", "Fahrrad", False)],
)
def test_what_counts_as_a_receipt(kind, title, expected):
    record = FileRecord(document_title=title, ai_metadata=json.dumps({"document_type": kind}))
    assert purchases.is_receipt(record) is expected


# ── Important papers (#2152) ──


@pytest.mark.unit
def test_numbers_need_a_right_check_digit():
    assert papers.tax_id("IdNr. 86 095 742 719") == "86 095 742 719"
    assert papers.tax_id("IdNr. 86 095 742 718") == ""
    assert papers.insurance_number("Nr. 15 070649 C 103") == "15 070649 C 103"
    assert papers.insurance_number("Nr. 15 070649 C 104") == ""


@pytest.mark.integration
def test_papers_show_the_own_ones_only(people, db_session):
    to_anna, to_ben = ({"metadata": {"empfaenger": f"{name} Sonntag"}} for name in ("Anna", "Ben"))
    _letter(db_session, "Mietvertrag Wohnung", **to_anna)
    _letter(db_session, "Mitteilung Identifikationsnummer", "IdNr. 86 095 742 719", **to_anna)
    _letter(db_session, "Reisepass von Ben", owner="ben", tribe_id=people.tribe, **to_ben)
    _letter(db_session, "Geburtsurkunde von Ben", **to_ben)
    with signed_in(people, "anna", language="de") as c:
        page = c.get("/papers").text
        assert "Mietvertrag Wohnung" in page and "86 095 742 719" in page and "von Ben" not in page
        assert "Was könnte noch fehlen?" in page and "Geburtsurkunde gibt es beim Standesamt" in page
        assert 'href="/papers"' in c.get("/").text
    with signed_in(people, "ben", language="de") as c:
        page = c.get("/papers").text
        assert "Reisepass von Ben" in page and "Mietvertrag Wohnung" not in page and "86 095 742 719" not in page


@pytest.mark.unit
def test_a_quote_has_to_stand_in_the_letter():
    assert letter_details.quote_in(CONTRACT, "eine Laufzeit von  24 Monaten") and not letter_details.quote_in(
        CONTRACT, "eine Laufzeit von 36 Monaten"
    )


# ── The iPhone app (#2146) ──


@pytest.mark.integration
def test_the_app_shows_and_ticks_off_what_is_coming_up(people, db_session, monkeypatch):
    soon = (dt.date.today() + dt.timedelta(days=3)).isoformat()
    file_id = _letter(db_session, "Rechnung")
    db_session.add(
        DocumentFact(
            file_id=file_id, owner_id="anna", kind="payment_due", status="open", label="Rechnung zahlen",
            amount_cents=4500, currency="EUR", due_date=dt.date.fromisoformat(soon),
        )
    )  # fmt: skip
    db_session.commit()
    with signed_in(people, "anna", language="de") as c:
        own = c.post("/api/own-dates", json={"title": "Termin beim Amt", "due_date": soon}).json()["id"]
        assert c.get("/api/mobile/start").json()["upcoming"] is True
        page = c.get("/api/mobile/upcoming").json()
        items = {one["label"]: one for group in page["groups"] for one in group["items"]}
        assert items["Termin beim Amt"]["own"] == own and items["Termin beim Amt"]["id"] is None
        bill = items["Rechnung zahlen"]
        assert (bill["file_id"], bill["payment"], bill["day"]) == (file_id, True, soon) and "45,00" in bill["amount"]
        assert c.patch(f"/api/facts/{bill['id']}", json={"status": "done"}).status_code == 200
        assert c.patch(f"/api/own-dates/{own}", json={"status": "done"}).status_code == 200
        assert c.get("/api/mobile/upcoming").json()["groups"] == []
    with signed_in(people, "ben") as c:
        assert c.get("/api/mobile/upcoming").json()["groups"] == []
        assert c.patch(f"/api/own-dates/{own}", json={"status": "open"}).status_code == 404
    monkeypatch.setattr(settings, "feature_tax_and_deadlines", False)
    with signed_in(people, "anna") as c:
        assert c.get("/api/mobile/upcoming").status_code == 404
        assert c.get("/api/mobile/start").json()["upcoming"] is False
