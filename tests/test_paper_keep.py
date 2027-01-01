"""The hint whether paper has to be kept (#1950). Letters are invented."""

import json
from datetime import date
from pathlib import Path

import pytest

from app.config import settings
from app.models import FileRecord, TaxItem
from app.utils.i18n import translate
from app.utils.paper_keep import KEEP, NOT_KNOWN, RULES, UNTIL, advise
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
        for locale in ("en", "de"):
            assert translate(f"paper.rule_{rule.key}", locale) != f"paper.rule_{rule.key}"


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
