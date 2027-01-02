"""The hint whether paper has to be kept (#1950). Letters are invented."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.config import settings
from app.models import ArrivalStamp, FileRecord, TaxItem
from app.utils.i18n import translate
from app.utils.paper_keep import FILE_ENOUGH, FILE_ORIGINAL, KEEP, NOT_KNOWN, RULES, UNTIL, advise
from tests.next_pages import make_letter, signed_in

TODAY = date(2027, 1, 1)
WRITTEN = date(2026, 5, 4)
GUIDE = Path(__file__).resolve().parent.parent / "docs" / "howto" / "PaperOriginals.md"


def test_every_rule_has_a_source_a_reason_and_a_line_in_the_guide():
    """The guide is the table that people check, so it must not differ from the code."""
    guide = GUIDE.read_text(encoding="utf-8")
    rows = [line for line in guide.splitlines() if line.startswith("| `")]
    assert len(rows) == len(RULES) == len({rule.key for rule in RULES})
    for rule, row in zip(RULES, rows, strict=True):
        assert rule.source and rule.url.startswith("https://")
        length = "for good" if rule.years is None else f"{rule.years} years"
        assert f"| `{rule.key}` |" in row and f"| {length} |" in row and f"[{rule.source}]({rule.url})" in row
        assert (f"]({rule.scan[1]}))" in row.split("|")[-2]) if rule.scan else "Yes" not in row
        for locale in ("en", "de"):
            for key in [f"paper.rule_{rule.key}", *([f"paper.scan_{rule.key}"] if rule.scan else [])]:
                assert translate(key, locale) != key


@pytest.mark.parametrize(
    ("kind", "title", "rule"),
    [
        ("Geburtsurkunde", "", "civil_status"),
        ("Birth certificate", "", "civil_status"),
        ("Sonstiges", "Testament von Opa", "will"),
        ("Notarielle Urkunde", "", "deed"),
        ("Vollstreckungsbescheid", "", "court"),
        ("Information", "Zulassungsbescheinigung Teil II", "vehicle"),
        ("Arbeitszeugnis", "", "certificate"),
        ("Certificate", "", "certificate"),
        ("Lohnsteuerbescheinigung", "", "pension"),
        ("Einkommensteuerbescheid", "", "tax_assessment"),
        ("Contract", "", "contract"),
        ("Mietvertrag", "", "contract"),
    ],
)
def test_always_keep(kind, title, rule):
    """Certificates, contracts, deeds and wills, with or without a date and whatever else fits."""
    for written in (None, date(1985, 1, 1)):
        hint = advise(kind, title, written, [("business_expense", "business")], TODAY)
        assert (hint.answer, hint.rule.key) == (KEEP, rule)


@pytest.mark.parametrize(
    ("kind", "tax", "rule", "year"),
    [
        ("Kontoauszug", [], "bank", 2029),
        ("Receipt", [], "purchase", 2028),
        ("Invoice", [("household_services", "private")], "tax", 2030),
        ("Invoice", [("business_expense", "business")], "business", 2034),
        ("Handwerkerrechnung", [], "craftsman", 2028),
        # The books of a business have to be kept longer than its receipts.
        ("Jahresabschluss", [("business_expense", "business")], "accounts", 2036),
    ],
)
def test_keep_until_the_end_of_a_year(kind, tax, rule, year):
    hint = advise(kind, "", WRITTEN, tax, TODAY)
    assert (hint.answer, hint.rule.key, hint.until) == (UNTIL, rule, date(year, 12, 31))


@pytest.mark.parametrize(
    "args",
    [
        ("",),
        ("Newsletter", "Spring offers", WRITTEN),
        ("Rechnung", "Dipl.-Ing. Muster, Erzeugnisse", WRITTEN),
        ("Kontoauszug", "", None),
        # A day that is over would read like a permission to throw the paper away.
        ("Kontoauszug", "", date(2019, 1, 1)),
    ],
)
def test_everything_else_is_not_known(args):
    assert advise(*args, today=TODAY).answer == NOT_KNOWN


@pytest.mark.parametrize(
    ("kind", "tax", "rule"),
    [
        ("Quittung", [], "purchase"),
        ("Kontoauszug", [], "bank"),
        ("Invoice", [("health", "private")], "tax"),
        ("Handwerkerrechnung", [], "craftsman"),
    ],
)
def test_a_stamped_file_is_enough_for_everyday_papers(kind, tax, rule):
    for written in (WRITTEN, None, date(2019, 1, 1)):
        hint = advise(kind, "", written, tax, TODAY, stamped=True)
        assert (hint.answer, hint.rule.key, hint.until) == (FILE_ENOUGH, rule, None)
    assert advise(kind, "", WRITTEN, tax, TODAY).answer == UNTIL


@pytest.mark.parametrize(
    ("kind", "tax", "answer", "rule"),
    [
        ("Mietvertrag", [], KEEP, "contract"),
        ("Geburtsurkunde", [], KEEP, "civil_status"),
        ("Quittung über Notarvertrag", [], KEEP, "deed"),
        ("Quittung", [("business_expense", "business")], UNTIL, "business"),
        ("Spendenquittung", [("donations", "private")], UNTIL, "tax_proof"),
        ("Jahressteuerbescheinigung", [], UNTIL, "tax_proof"),
        ("Quittung mit Garantiekarte", [], UNTIL, "warranty"),
        ("Invoice", [("rental", "rental")], UNTIL, "rental"),
    ],
)
def test_a_time_stamp_does_not_replace_these_papers(kind, tax, answer, rule):
    hint = advise(kind, "", WRITTEN, tax, TODAY, stamped=True)
    assert (hint.answer, hint.rule.key) == (answer, rule)
    assert hint.note_key == ("paper.scan_business" if rule == "business" else None)


def test_a_time_stamp_does_not_make_an_unknown_paper_known():
    assert advise("Newsletter", "", WRITTEN, today=TODAY, stamped=True).answer == NOT_KNOWN


def test_a_qualified_signature_makes_the_file_the_original():
    """But an official electronic copy of a deed does not stand in for its paper."""
    for kind in ("Mietvertrag", "Kontoauszug", "Newsletter"):
        assert advise(kind, "", WRITTEN, today=TODAY, signed=True).answer == FILE_ORIGINAL
    for kind in ("Notarielle Urkunde", "Urteil", "Kaufvertrag, notariell beurkundet: Notarvertrag"):
        assert advise(kind, "", WRITTEN, today=TODAY, signed=True).answer == KEEP


def test_no_text_says_that_paper_may_go():
    for locale, words in (("en", ("throw", "discard", "shred", "dispose")), ("de", ("weg", "entsorg", "schredder"))):
        catalog = json.loads(Path(f"frontend/translations/{locale}.json").read_text(encoding="utf-8"))
        texts = " ".join(text.lower() for key, text in catalog.items() if key.startswith("paper."))
        assert not [word for word in words if word in texts]


@pytest.fixture
def letter(db_session, monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    return make_letter(db_session, "anna", "Mietvertrag", ai_metadata=json.dumps({"document_type": "Mietvertrag"}))


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_off_until_the_operator_switches_it_on(client, db_session, monkeypatch, letter, interface):
    assert settings.paper_keep_hint_enabled is False
    with signed_in(client, "anna", interface=interface):
        assert client.get(f"/api/files/{letter}/paper").json()["keep"] is None
        assert "data-paper-keep" not in client.get(f"/files/{letter}").text
        monkeypatch.setattr(settings, "paper_keep_hint_enabled", True)
        page = client.get(f"/files/{letter}").text
        assert 'data-paper-keep="keep"' in page and "Keep the paper." in page and "§ 416 ZPO" in page


def test_the_hint_never_changes_the_document(client, db_session, monkeypatch, letter):
    monkeypatch.setattr(settings, "paper_keep_hint_enabled", True)
    db_session.add(
        TaxItem(file_id=letter, owner_id="anna", tax_year=2026, category="work_expenses", status="confirmed")
    )
    db_session.commit()

    def state():
        db_session.expire_all()
        row = db_session.query(FileRecord).filter_by(id=letter).one()
        return {column.name: getattr(row, column.name) for column in FileRecord.__table__.columns}

    before = state()
    with signed_in(client, "anna"):
        assert client.get(f"/api/files/{letter}/paper").json()["keep"]["answer"] == "keep"
        assert client.get(f"/files/{letter}").status_code == 200
    assert state() == before


def _stamp(db, file_id, state="qualified"):
    db.add(
        ArrivalStamp(
            file_id=file_id,
            source_path="/work/original/a.pdf",
            sha256="0" * 64,
            token=b"x",
            stamped_at=datetime(2026, 12, 30, 9, 0, tzinfo=UTC),
            authority="Test",
            issuer_state=state,
        )
    )
    db.commit()


@pytest.mark.parametrize(
    ("state", "fields", "answer"),
    [
        ("qualified", {}, "file_enough"),
        ("qualified", {"ocr_quality_score": 95, "page_completeness": "complete"}, "file_enough"),
        ("qualified", {"ocr_quality_score": 40}, "until"),
        ("qualified", {"page_completeness": "incomplete"}, "until"),
        ("pending", {}, "until"),
        ("other", {}, "until"),
        (None, {}, "until"),
    ],
)
def test_only_a_good_scan_with_a_qualified_stamp_is_enough(client, db_session, monkeypatch, state, fields, answer):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "paper_keep_hint_enabled", True)
    metadata = {"document_type": "Kassenbon", "filename": f"{date.today().year}-01-01_Beleg"}
    file_id = make_letter(
        db_session,
        "anna",
        "Bon",
        ai_metadata=json.dumps(metadata),
        original_file_path="/work/original/a.pdf",
        **fields,
    )
    if state:
        _stamp(db_session, file_id, state)
    with signed_in(client, "anna"):
        assert client.get(f"/api/files/{file_id}/paper").json()["keep"]["answer"] == answer
        page = client.get(f"/files/{file_id}").text
        assert f'data-paper-keep="{answer}"' in page
        assert ("The file is enough." in page) is (answer == "file_enough")


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_signed_file_and_business_note_on_the_page(client, db_session, monkeypatch, letter, interface):
    monkeypatch.setattr(settings, "paper_keep_hint_enabled", True)
    metadata = {"document_type": "Invoice", "filename": f"{date.today().year}-01-01_Beleg"}
    receipt = make_letter(db_session, "anna", "Beleg", ai_metadata=json.dumps(metadata))
    db_session.add(
        TaxItem(file_id=receipt, owner_id="anna", tax_year=2026, category="business_expense", status="confirmed")
    )
    db_session.query(FileRecord).filter_by(id=letter).update(
        {"signature_level": "qualified", "signature_report": '{"signers": []}'}
    )
    db_session.commit()
    with signed_in(client, "anna", interface=interface):
        page = client.get(f"/files/{letter}").text
        assert 'data-paper-keep="file_original"' in page and "§ 371a ZPO" in page
        assert "Verfahrensdokumentation" in client.get(f"/files/{receipt}").text
        assert "Verfahrensdokumentation" in client.get(f"/api/files/{receipt}/paper").json()["keep"]["reason"]
