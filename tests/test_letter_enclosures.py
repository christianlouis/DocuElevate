"""Documents behind an own letter (#2065): order, list, pages and price; nobody gets at the document of another person."""

import io
import json
from pathlib import Path

import pytest
from pypdf import PdfReader, PdfWriter

from app.config import settings
from app.models import FileRecord, LetterAccount, LetterDraft
from app.services.letterxpress import LetterXpress
from app.utils.tribe_scope import DEFAULT_TENANT_ID
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in

pytestmark = pytest.mark.integration

HOME = {"name": "Karla Beispiel", "street": "Lindenweg 4", "zip": "50667", "city": "Köln"}
TO = {"name": "FitWerk Studio GmbH", "street": "Ringstr. 12", "zip": "50672", "city": "Köln"}


@pytest.fixture(autouse=True)
def people(client, db_session, monkeypatch, tmp_path):
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "workdir": str(tmp_path),
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr("app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf.delay", lambda *_, **__: None)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="ben")
    make_tribe(db_session, "montag", {"cleo": "Cleo"}, admin="cleo")


def _document(
    db, folder: Path, title: str, sizes: list[tuple[float, float]], owner: str = "anna", **values
) -> FileRecord:
    """Store a PDF whose pages have the given sizes, so that they can be told apart."""
    writer = PdfWriter()
    for width, height in sizes:
        writer.add_blank_page(width=width, height=height)
    path = folder / f"{title}.pdf"
    with path.open("wb") as target:
        writer.write(target)
    tribe = {"anna": "sonntag", "ben": "sonntag", "cleo": "montag"}[owner]
    record = FileRecord(
        **{
            "owner_id": owner,
            "filehash": title,
            "original_filename": path.name,
            "local_filename": str(path),
            "original_file_path": str(path),
            "file_size": path.stat().st_size,
            "mime_type": "application/pdf",
            "document_title": title,
            "ai_metadata": json.dumps({"title": title}),
            "is_private": False,
            "tenant_id": DEFAULT_TENANT_ID,
            "tribe_id": tribe,
            **values,
        }
    )
    db.add(record)
    db.commit()
    return record


def _letter(client) -> str:
    path = f"/api/reply-drafts/{client.post('/api/reply-drafts', json={'kind': 'letter'}).json()['id']}"
    values = {"sender": HOME, "recipient": TO, "subject": "Unterlagen", "body": "Guten Tag,\n\nanbei die Unterlagen."}
    assert client.patch(path, json=values).status_code == 200
    return path


def _enclose(client, path: str, *documents, **titles):
    chosen = [
        {"file_id": one.id, **({"title": titles[key]} if (key := f"t{one.id}") in titles else {})} for one in documents
    ]
    return client.patch(path, json={"enclosures": chosen})


def _words(page) -> str:
    return "".join(page.extract_text().split())


def test_letter_and_two_enclosures_become_one_pdf_in_the_chosen_order(client, db_session, tmp_path) -> None:
    receipt = _document(db_session, tmp_path, "Quittung", [(300, 400)])
    contract = _document(db_session, tmp_path, "Vertrag", [(842, 595), (595, 842)])
    before = {one.id: Path(one.original_file_path).read_bytes() for one in (receipt, contract)}
    with signed_in(client, "anna"):
        path = _letter(client)
        kept = _enclose(client, path, contract, receipt, **{f"t{receipt.id}": "Quittung vom Mai"}).json()["enclosures"]
        assert [(one["title"], one["pages"]) for one in kept] == [("Vertrag", 2), ("Quittung vom Mai", 1)]
        pages = PdfReader(io.BytesIO(client.get(f"{path}/pdf").content)).pages
        assert len(pages) == 4
        assert all(float(one.mediabox.height) > float(one.mediabox.width) > 590 for one in pages)
        text = _words(pages[0])
        assert "Anlagen" in text and text.index("Vertrag") < text.index("QuittungvomMai")
        # The other way round, and one alone is called by the singular.
        assert [one["title"] for one in _enclose(client, path, receipt, contract).json()["enclosures"]] == [
            "Quittung",
            "Vertrag",
        ]
        assert _enclose(client, path, receipt).status_code == 200
        text = _words(PdfReader(io.BytesIO(client.get(f"{path}/pdf").content)).pages[0])
        assert "AnlageQuittung" in text and "Anlagen" not in text
        _enclose(client, path, contract, receipt)
        filed = client.post(f"{path}/file").json()["file_id"]
    record = db_session.get(FileRecord, filed)
    assert len(PdfReader(record.original_file_path).pages) == 4
    assert "Anlagen:\nVertrag\nQuittung" in record.ocr_text
    assert {one.id: Path(one.original_file_path).read_bytes() for one in (receipt, contract)} == before


def test_nobody_encloses_the_document_of_somebody_else(client, db_session, tmp_path) -> None:
    mine = _document(db_session, tmp_path, "Meins", [(595, 842)])
    shared = _document(db_session, tmp_path, "Annas", [(595, 842)])
    private = _document(db_session, tmp_path, "Geheim", [(595, 842)], is_private=True)
    for person, answers in (("ben", (403, 403, 404)), ("cleo", (404, 404, 404))):
        with signed_in(client, person):
            path = _letter(client)
            assert tuple(_enclose(client, path, one).status_code for one in (mine, shared, private)) == answers
            assert "enclosures" not in client.get(path).json()
    with signed_in(client, "anna"):
        path = _letter(client)
        assert _enclose(client, path, mine).status_code == 200
    with signed_in(client, "ben"):
        assert client.get(f"{path}/pdf").status_code == client.get(f"{path}/price").status_code == 404


def test_a_document_that_is_gone_or_changed_hands_stops_the_letter(client, db_session, tmp_path) -> None:
    receipt = _document(db_session, tmp_path, "Quittung", [(595, 842)])
    with signed_in(client, "anna"):
        path = _letter(client)
        _enclose(client, path, receipt)
        receipt.owner_id = "ben"
        db_session.commit()
        assert client.get(path).json()["gaps"] == ["enclosure"]
        assert client.get(f"{path}/pdf").status_code == client.post(f"{path}/file").status_code == 409
        page = client.get(path.removeprefix("/api"))
        assert page.status_code == 200 and "Document missing" in page.text
        assert client.patch(path, json={"enclosures": []}).json()["gaps"] == []
        assert client.post(f"{path}/file").status_code == 200


def test_what_cannot_be_printed_is_refused(client, db_session, tmp_path) -> None:
    level_e = _document(db_session, tmp_path, "Stufe E", [(595, 842)], protection_level="E")
    long = _document(db_session, tmp_path, "Lang", [(595, 842)] * 190)
    broken = _document(db_session, tmp_path, "Kaputt", [(595, 842)])
    Path(broken.original_file_path).write_bytes(b"%PDF-1.4 nothing")
    fine = _document(db_session, tmp_path, "Gut", [(595, 842)])
    with signed_in(client, "anna"):
        path = _letter(client)
        for one in (level_e, long, broken):
            assert _enclose(client, path, one).status_code == 409
        assert "94" in _enclose(client, path, long).json()["detail"]
        assert _enclose(client, path, fine, fine).status_code == 422
        assert client.patch(path, json={"enclosures": [{"file_id": fine.id, "title": "a\nb"}]}).status_code == 422


def test_the_letter_is_as_private_as_what_it_encloses(client, db_session, tmp_path) -> None:
    letter = _document(db_session, tmp_path, "Brief der Versicherung", [(595, 842)])
    open_one = _document(db_session, tmp_path, "Offen", [(595, 842)])
    secret = _document(db_session, tmp_path, "Befund", [(595, 842)], is_private=True, protection_level="D2")
    with signed_in(client, "anna"):
        for enclosed, private, level in ((open_one, False, None), (secret, True, "D2")):
            draft = client.post("/api/reply-drafts", json={"kind": "reply", "file_id": letter.id}).json()
            path = f"/api/reply-drafts/{draft['id']}"
            client.patch(path, json={"sender": HOME, "recipient": TO, "number": "", "notice_day": "2026-05-04"})
            client.patch(path, json={"subject": "Antwort", "body": "Guten Tag, anbei."})
            assert _enclose(client, path, enclosed).status_code == 200
            record = db_session.get(FileRecord, client.post(f"{path}/file").json()["file_id"])
            assert (bool(record.is_private), record.protection_level) == (private, level)


def test_the_price_follows_the_number_of_pages(client, db_session, tmp_path, monkeypatch) -> None:
    asked = []

    def price(_self, pages, options):
        asked.append((pages, options.abroad, options.color))
        return 90 + 10 * pages

    monkeypatch.setattr(LetterXpress, "price_cents", price)
    receipt = _document(db_session, tmp_path, "Quittung", [(595, 842)] * 3)
    with signed_in(client, "anna"):
        path = _letter(client)
        assert client.get(f"{path}/price").status_code == 409  # no access to the service
        assert "data-price" not in client.get(path.removeprefix("/api")).text
        monkeypatch.setattr(
            "app.services.letters._client", lambda *_, **__: LetterXpress({"username": "a", "apikey": "b"}, live=False)
        )
        db_session.add(
            LetterAccount(
                owner_id="anna",
                provider="letterxpress",
                credentials_encrypted="x",
                live=False,
                sender_name="K",
                sender_street="L",
                sender_zip="50667",
                sender_city="Köln",
            )
        )
        db_session.commit()
        assert client.get(f"{path}/price").json() == {"pages": 1, "price_cents": 100}
        _enclose(client, path, receipt)
        assert client.get(f"{path}/price").json() == {"pages": 4, "price_cents": 130}
        client.patch(path, json={"recipient": {**TO, "country": "Österreich", "zip": "1010"}})
        client.get(f"{path}/price")
    assert asked == [(1, False, False), (4, False, False), (4, True, False)]


@pytest.mark.parametrize("kind", ["letter", "reply"])
def test_enclosures_in_the_browser(client, db_session, tmp_path, monkeypatch, kind) -> None:
    monkeypatch.setattr(LetterXpress, "price_cents", lambda _self, pages, _options: 90 + 10 * pages)
    monkeypatch.setattr(
        "app.services.letters._client", lambda *_, **__: LetterXpress({"username": "a", "apikey": "b"}, live=False)
    )
    db_session.add(
        LetterAccount(
            owner_id="anna",
            provider="letterxpress",
            credentials_encrypted="x",
            live=False,
            sender_name="K",
            sender_street="L",
            sender_zip="50667",
            sender_city="Köln",
        )
    )
    _document(db_session, tmp_path, "Quittung", [(595, 842)])
    contract = _document(db_session, tmp_path, "Vertrag", [(595, 842)] * 2)
    with signed_in(client, "anna"), live_app(client) as address, launch_browser() as browser:
        if kind == "letter":
            path = _letter(client)
        else:
            draft = client.post("/api/reply-drafts", json={"kind": "reply", "file_id": contract.id}).json()
            path = f"/api/reply-drafts/{draft['id']}"
        page = browser.new_page(viewport={"width": 390, "height": 900})
        page.goto(f"{address}{path.removeprefix('/api')}")
        for number, title in enumerate(("Quittung", "Vertrag"), 1):
            page.click("#reply-enclosures [data-open=letters]")
            page.click(f"#letters .choice:has-text('{title}')")
            page.wait_for_selector(f"#reply-enclosures li:nth-child({number})")
        page.wait_for_selector("#reply-total span:has-text('1.30')")
        page.wait_for_load_state("networkidle")
        page.click("[data-enclosure-up]")
        page.wait_for_function("document.querySelector('[data-enclosure] input').value === 'Vertrag'")
        page.wait_for_load_state("networkidle")
        page.fill("[data-enclosure] input", "Mietvertrag")
        page.press("[data-enclosure] input", "Tab")
        page.wait_for_function(
            "document.querySelector('[data-enclosure] input').getAttribute('value') === 'Mietvertrag'"
        )
        page.wait_for_load_state("networkidle")
        page.click("li:nth-child(2) [data-enclosure-remove]")
        page.wait_for_selector("li:nth-child(2)[data-enclosure]", state="detached")
        page.wait_for_load_state("networkidle")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(tmp_path / "shot.png"), full_page=True)
    content = json.loads(db_session.query(LetterDraft).populate_existing().one().content)
    assert [one["title"] for one in content["enclosures"]] == ["Mietvertrag"]
