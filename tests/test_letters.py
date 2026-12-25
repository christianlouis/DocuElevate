"""Printed letters: the print file, the client of LetterXpress, sending exactly once, access and the pages."""

import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from pdf2image.exceptions import PDFInfoNotInstalledError
from PIL import Image
from pypdf import PdfReader, PdfWriter
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, LetterAccount, Matter, SentLetter
from app.services import letter_pdf, letters, letterxpress
from app.services.letter_pdf import Address, LetterError
from app.tasks.letters import refresh_letters
from app.utils.encryption import decrypt_value
from app.utils.tribe_scope import ensure_document_scope
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import signed_in

pytestmark = pytest.mark.integration

SENDER = {"name": "Alice Beispiel", "street": "Musterweg 1", "zip": "20095", "city": "Hamburg"}
RECIPIENT = {"name": "Stadtwerke", "street": "Hauptstr. 5", "zip": "10115", "city": "Berlin"}
KEY = "very-secret-key"


class Service:
    """A stand-in for LetterXpress that remembers every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.jobs: dict[int, dict] = {}
        self.price = 0.9
        self.address = "Stadtwerke\nHauptstr. 5\n10115 Berlin"
        self.sign_in = True
        self.lose_answer = False
        self.keep_lost = True
        self.refuse = False
        self.cancel_works = True

    def uploads(self) -> list[dict]:
        return [body["letter"] for method, path, body in self.calls if (method, path) == ("POST", "/printjobs")]

    def request(self, method: str, url: str, **options) -> requests.Response:
        assert url.startswith(letterxpress.BASE_URL) and options["timeout"] and options["allow_redirects"] is False
        path, body = url.removeprefix(letterxpress.BASE_URL), options["json"]
        self.calls.append((method, path, body))
        if not self.sign_in:
            return _answer(401, {"status": 401, "message": "Unauthorized"})
        if path == "/balance":
            return _answer(200, {"status": 200, "data": {"balance": 12.5, "currency": "EUR"}})
        if path == "/price":
            return _answer(200, {"status": 200, "data": {"price": self.price}})
        if method == "POST":
            return self._upload(body)
        if path.startswith("/printjobs?page="):
            entries = {"printjobs": list(self.jobs.values()), "pagination": {"last_page": 1}}
            return _answer(200, {"status": 200, "data": entries})
        number = int(path.rsplit("/", 1)[1])
        if method == "DELETE":
            if not self.cancel_works:
                return _answer(400, {"status": 400, "message": "too late"})
            self.jobs[number]["status"] = "canceled"
        return _answer(200, {"status": 200, "data": self.jobs[number]})

    def _upload(self, body: dict) -> requests.Response:
        if self.refuse:
            return _answer(400, {"status": 400, "message": "no credit"})
        job = {
            "id": 100 + len(self.jobs),
            "status": "draft" if body["auth"]["mode"] == "test" else "queue",
            "notice": body["letter"]["notice"],
            "items": [{"address": self.address, "amount": 0.76, "vat": 0.14}],
        }
        if not self.lose_answer or self.keep_lost:
            self.jobs[job["id"]] = job
        if self.lose_answer:
            raise requests.ReadTimeout("no answer")
        return _answer(200, {"status": 200, "data": job})


def _answer(code: int, body: dict) -> requests.Response:
    response = requests.Response()
    response.status_code, response._content = code, json.dumps(body).encode()
    return response


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Service:
    fake = Service()
    monkeypatch.setattr(letterxpress.requests, "request", fake.request)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    # poppler is not installed in CI; test_preview_marks_the_window runs the real one.
    monkeypatch.setattr(
        "pdf2image.convert_from_bytes", lambda *_args, **_options: [Image.new("RGB", (661, 935), "white")]
    )
    return fake


def _pdf(path: Path, pages: int = 1, size: tuple[float, float] = letter_pdf.A4_POINTS) -> Path:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(*size)
    writer.write(path)
    return path


def _document(db: Session, tmp_path: Path, owner: str = "alice", **values) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    path = str(_pdf(tmp_path / f"{owner}-{db.query(FileRecord).count()}.pdf"))
    record = FileRecord(
        filehash=path,
        original_filename="kuendigung.pdf",
        local_filename=path,
        processed_file_path=path,
        document_title="Kündigung Stromvertrag",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        mime_type="application/pdf",
        **values,
    )
    db.add(record)
    db.commit()
    return record


def _connect(client: TestClient, live: bool = True, **changes) -> requests.Response:
    body = {"username": "alice@lx", "apikey": KEY, "sender": SENDER, "live": live, **changes}
    return client.put("/api/letters/account", json=body)


def _prepare(client: TestClient, record: FileRecord, **changes) -> dict:
    answer = client.post(f"/api/files/{record.id}/letters", json={"recipient": RECIPIENT, **changes})
    assert answer.status_code == 201, answer.text
    return answer.json()


@pytest.fixture
def alice(client: TestClient, service: Service):
    with signed_in(client, "alice", interface="classic"):
        yield client


# --- the print file ---------------------------------------------------------------------------------------------


def _build(path: Path, cover: bool = True, duplex: bool = False) -> tuple[bytes, int]:
    return letter_pdf.build_letter(str(path), Address(**SENDER), Address(**RECIPIENT), cover=cover, duplex=duplex)


def test_address_sheet_goes_in_front_and_the_result_is_always_the_same(tmp_path: Path) -> None:
    path = _pdf(tmp_path / "a.pdf", 2)
    pdf, pages = _build(path)
    assert pages == 3 and _build(path)[0] == pdf
    text = PdfReader(io.BytesIO(pdf)).pages[0].extract_text()
    for line in ("Stadtwerke", "Hauptstr. 5", "10115 Berlin", "Alice Beispiel"):
        assert line in text
    # The back of the address sheet stays empty, so page 1 of the document is not printed on it.
    assert _build(path, duplex=True)[1] == 4 and letter_pdf.sheets(4, True) == 2
    assert _build(path, cover=False)[1] == 2


@pytest.mark.parametrize("size", [(841.89, 595.276), (612, 792), (300, 300)])
def test_every_page_becomes_upright_a4(tmp_path: Path, size: tuple[float, float]) -> None:
    pdf, _ = _build(_pdf(tmp_path / "a.pdf", 1, size), cover=False)
    box = PdfReader(io.BytesIO(pdf)).pages[0].mediabox
    assert (float(box.width), float(box.height)) == pytest.approx(letter_pdf.A4_POINTS)


def test_what_cannot_be_printed_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"no pdf")
    locked = tmp_path / "locked.pdf"
    writer = PdfWriter()
    writer.add_blank_page(*letter_pdf.A4_POINTS)
    writer.encrypt("secret")
    writer.write(locked)
    for path, key in ((broken, "pdf"), (locked, "locked"), (_pdf(tmp_path / "long.pdf", 94), "too_long")):
        with pytest.raises(LetterError) as problem:
            _build(path)
        assert problem.value.key == key
    monkeypatch.setattr(letter_pdf, "MAX_BYTES", 10)
    with pytest.raises(LetterError) as problem:
        _build(_pdf(tmp_path / "a.pdf"))
    assert problem.value.key == "too_large"


@pytest.mark.skipif(shutil.which("pdftoppm") is None, reason="poppler is not installed")
def test_preview_marks_the_window(tmp_path: Path) -> None:
    data = letter_pdf.first_page_image(_build(_pdf(tmp_path / "a.pdf"))[0])
    image = Image.open(io.BytesIO(base64.b64decode(data.split(",", 1)[1])))
    left, top, _, _ = (round(value / 25.4 * 80) for value in letter_pdf.WINDOW_MM)
    assert image.size == pytest.approx((661, 935), abs=2) and image.getpixel((left, top)) == (37, 99, 235)


def test_missing_poppler_is_not_blamed_on_the_document(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(*_args, **_options):
        raise PDFInfoNotInstalledError

    monkeypatch.setattr("pdf2image.convert_from_bytes", missing)
    with pytest.raises(LetterError) as problem:
        letter_pdf.first_page_image(b"")
    assert problem.value.key == "preview"


def test_country_is_the_last_line_in_capitals() -> None:
    assert Address(**{**RECIPIENT, "country": "Österreich"}).lines()[-1] == "ÖSTERREICH"


# --- access -----------------------------------------------------------------------------------------------------


def test_key_is_checked_stored_encrypted_and_never_returned(alice, db_session: Session, service: Service) -> None:
    answer = _connect(alice, live=False)
    assert answer.status_code == 200 and answer.json()["balance_cents"] == 1250
    row = db_session.query(LetterAccount).one()
    assert KEY not in row.credentials_encrypted and KEY in (decrypt_value(row.credentials_encrypted) or "")
    page = alice.get("/api/letters/account")
    assert KEY not in answer.text + page.text and page.json()["sender"] == SENDER and page.json()["live"] is False
    # Without a new key the stored one stays, but only for the same user name.
    assert _connect(alice, apikey=None).json()["live"] is True
    assert _connect(alice, apikey=None, username="other").status_code == 409
    assert alice.delete("/api/letters/account").json() == {"connected": False}
    assert db_session.query(LetterAccount).count() == 0


def test_wrong_key_is_not_stored(alice, db_session: Session, service: Service) -> None:
    service.sign_in = False
    assert _connect(alice).status_code == 409 and db_session.query(LetterAccount).count() == 0


def test_without_encryption_nothing_is_stored(alice, db_session: Session, monkeypatch) -> None:
    monkeypatch.setattr(letters, "is_encryption_available", lambda: False)
    assert _connect(alice).status_code == 409 and db_session.query(LetterAccount).count() == 0


# --- sending ----------------------------------------------------------------------------------------------------


def test_preparing_sends_nothing(alice, db_session: Session, tmp_path: Path, service: Service) -> None:
    _connect(alice)
    letter = _prepare(alice, _document(db_session, tmp_path))
    assert letter["price_cents"] == 90 and letter["sheets"] == 2 and letter["status"] == "prepared"
    assert letter["image"].startswith("data:image/png;base64,")
    assert service.uploads() == [] and alice.get("/api/letters").json() == []


def test_confirmed_letter_goes_out_exactly_once(alice, db_session: Session, tmp_path: Path, service: Service) -> None:
    _connect(alice)
    letter = _prepare(alice, _document(db_session, tmp_path), color=True, registered="drop")
    sent = alice.post(f"/api/letters/{letter['id']}/send")
    assert sent.status_code == 200 and sent.json()["status"] == "accepted" and sent.json()["charged_cents"] == 90
    assert alice.post(f"/api/letters/{letter['id']}/send").status_code == 409
    (upload,) = service.uploads()
    assert upload["base64_file_checksum"] == hashlib.md5(upload["base64_file"].encode()).hexdigest()  # noqa: S324 - asked for
    row = db_session.query(SentLetter).one()
    assert hashlib.sha256(base64.b64decode(upload["base64_file"])).hexdigest() == row.sha256
    assert upload["registered"] == "r1" and upload["specification"]["color"] == "4"
    assert "kuendigung" not in upload["filename_original"]
    assert service.calls[-1][2]["auth"]["mode"] == "live"


def test_a_second_click_at_the_same_moment_does_not_send(
    alice, db_session: Session, tmp_path: Path, service: Service, monkeypatch
) -> None:
    _connect(alice)
    record = _document(db_session, tmp_path)
    letter = _prepare(alice, record)
    row = db_session.get(SentLetter, letter["id"])
    price = letterxpress.LetterXpress.price_cents

    def other_tab_first(self, pages, options):
        db_session.query(SentLetter).update({"status": "sending"}, synchronize_session=False)
        return price(self, pages, options)

    monkeypatch.setattr(letterxpress.LetterXpress, "price_cents", other_tab_first)
    with pytest.raises(LetterError) as problem:
        letters.send(db_session, "alice", row, record)
    assert problem.value.key == "already" and service.uploads() == []


def test_test_mode_prints_nothing(alice, db_session: Session, tmp_path: Path, service: Service) -> None:
    _connect(alice, live=False)
    letter = _prepare(alice, _document(db_session, tmp_path))
    sent = alice.post(f"/api/letters/{letter['id']}/send").json()
    assert sent["status"] == "checked" and sent["test"] is True
    assert {body["auth"]["mode"] for _, _, body in service.calls} == {"test"}


@pytest.mark.parametrize("change", ["document", "price", "mode", "sender", "old"])
def test_what_was_not_shown_is_not_sent(alice, db_session: Session, tmp_path: Path, service: Service, change) -> None:
    _connect(alice)
    record = _document(db_session, tmp_path)
    letter = _prepare(alice, record)
    if change == "document":
        _pdf(Path(record.processed_file_path), 3)
    elif change == "price":
        service.price = 1.9
    elif change == "mode":
        _connect(alice, live=False)
    elif change == "sender":
        _connect(alice, sender={**SENDER, "street": "Neue Str. 2"})
    else:
        db_session.get(SentLetter, letter["id"]).created_at = datetime.now(timezone.utc) - timedelta(hours=2)
        db_session.commit()
    assert alice.post(f"/api/letters/{letter['id']}/send").status_code == 409
    assert service.uploads() == []


def test_refused_letter_failed(alice, db_session: Session, tmp_path: Path, service: Service) -> None:
    _connect(alice)
    letter = _prepare(alice, _document(db_session, tmp_path))
    service.refuse = True
    assert alice.post(f"/api/letters/{letter['id']}/send").status_code == 409
    assert alice.get("/api/letters").json()[0]["status"] == "failed"


@pytest.mark.parametrize("arrived", [True, False])
def test_lost_answer_is_cleared_up_and_never_repeated(
    alice, db_session: Session, tmp_path: Path, service: Service, arrived: bool
) -> None:
    _connect(alice)
    letter = _prepare(alice, _document(db_session, tmp_path))
    service.lose_answer, service.keep_lost = True, arrived
    assert alice.post(f"/api/letters/{letter['id']}/send").json()["status"] == "unclear"
    assert alice.post(f"/api/letters/{letter['id']}/send").status_code == 409
    letters.refresh_open(db_session)
    row = db_session.query(SentLetter).one()
    assert row.status == ("accepted" if arrived else "unclear")
    row.confirmed_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db_session.commit()
    letters.refresh_open(db_session)
    assert (row.status, row.error) == (("accepted", None) if arrived else ("failed", "not_arrived"))
    assert len(service.uploads()) == 1


@pytest.mark.parametrize("cancel_works", [True, False])
def test_letter_to_a_different_address_is_stopped(
    alice, db_session: Session, tmp_path: Path, service: Service, cancel_works: bool
) -> None:
    _connect(alice)
    letter = _prepare(alice, _document(db_session, tmp_path), cover=False)
    service.address, service.cancel_works = "Finanzamt\n20095 Hamburg", cancel_works
    sent = alice.post(f"/api/letters/{letter['id']}/send").json()
    expected = ("cancelled", "address") if cancel_works else ("accepted", "address_not_stopped")
    assert (sent["status"], sent["error"]) == expected


def test_taking_a_letter_back(alice, db_session: Session, tmp_path: Path, service: Service) -> None:
    _connect(alice)
    record = _document(db_session, tmp_path)
    first, second = _prepare(alice, record), _prepare(alice, record)
    assert alice.post(f"/api/letters/{first['id']}/cancel").status_code == 409  # never sent
    for letter in (first, second):
        assert alice.post(f"/api/letters/{letter['id']}/send").json()["can_cancel"] is True
    assert alice.post(f"/api/letters/{first['id']}/cancel").json()["status"] == "cancelled"
    row = db_session.get(SentLetter, second["id"])
    row.confirmed_at = datetime.now(timezone.utc) - timedelta(minutes=16)
    db_session.commit()
    assert alice.post(f"/api/letters/{second['id']}/cancel").status_code == 409


def test_state_follows_until_posted(alice, db_session: Session, tmp_path: Path, service: Service, monkeypatch) -> None:
    _connect(alice)
    record = _document(db_session, tmp_path)
    letter = _prepare(alice, record)
    _prepare(alice, record)
    alice.post(f"/api/letters/{letter['id']}/send")
    db_session.query(SentLetter).filter_by(status="prepared").update(
        {"created_at": datetime.now(timezone.utc) - timedelta(hours=2)}
    )
    db_session.commit()
    service.jobs[100]["status"] = "done"

    class Factory:
        __enter__ = staticmethod(lambda: db_session)
        __exit__ = staticmethod(lambda *_: None)

    monkeypatch.setattr("app.tasks.letters.SessionLocal", Factory)
    assert refresh_letters() == {"asked": 1, "failed": 0}
    assert [row.status for row in db_session.query(SentLetter)] == ["sent"]  # and the unconfirmed one is gone
    assert refresh_letters() == {"asked": 0, "failed": 0}


def test_upload_of_a_dead_worker_becomes_unclear(alice, db_session: Session, tmp_path: Path, service: Service) -> None:
    _connect(alice)
    letter = _prepare(alice, _document(db_session, tmp_path))
    row = db_session.get(SentLetter, letter["id"])
    row.status, row.confirmed_at = "sending", datetime.now(timezone.utc) - timedelta(minutes=11)
    db_session.commit()
    letters.refresh_open(db_session)
    assert row.status == "unclear" and service.uploads() == []


# --- what may leave, and who may send -----------------------------------------------------------------------------


def test_level_e_and_wrong_input_are_refused(alice, db_session: Session, tmp_path: Path, service: Service) -> None:
    record = _document(db_session, tmp_path)
    address = f"/api/files/{record.id}/letters"
    assert alice.post(address, json={"recipient": RECIPIENT}).status_code == 409  # no access set up
    _connect(alice)
    assert alice.post(address, json={"recipient": {**RECIPIENT, "zip": "1010"}}).status_code == 409
    assert alice.post(address, json={"recipient": {**RECIPIENT, "name": "A\nB"}}).status_code == 422
    abroad = {**RECIPIENT, "zip": "1010", "city": "Wien", "country": "Österreich"}
    assert alice.post(address, json={"recipient": abroad, "registered": "drop"}).status_code == 409
    assert alice.post(address, json={"recipient": abroad}).status_code == 201
    letter = _prepare(alice, record)
    record.protection_level = "E"
    db_session.commit()
    assert alice.post(address, json={"recipient": RECIPIENT}).status_code == 409
    assert alice.post(f"/api/letters/{letter['id']}/send").status_code == 409
    assert service.uploads() == []


def test_a_second_user_reaches_nothing(client, db_session: Session, tmp_path: Path, service: Service) -> None:
    record = _document(db_session, tmp_path)
    with signed_in(client, "alice", interface="classic"):
        _connect(client)
        letter = _prepare(client, record)
    with signed_in(client, "bob", interface="classic"):
        assert client.get("/api/letters/account").json() == {"connected": False}
        _connect(client)
        assert client.post(f"/api/files/{record.id}/letters", json={"recipient": RECIPIENT}).status_code == 404
        assert client.get(f"/files/{record.id}/letter").status_code == 404
        for action in ("send", "cancel"):
            assert client.post(f"/api/letters/{letter['id']}/{action}").status_code == 404
        assert client.get("/api/letters").json() == []
    assert service.uploads() == []


def test_reader_of_a_document_may_not_send_it(
    alice, db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _document(db_session, tmp_path)
    monkeypatch.setattr("app.api.letters.get_file_role", lambda *_: "editor")
    assert alice.post(f"/api/files/{record.id}/letters", json={"recipient": RECIPIENT}).status_code == 403


def test_limited_token_is_refused(alice, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.api.letters.is_limited_token", lambda _: True)
    assert alice.get("/api/letters").status_code == 403 and _connect(alice).status_code == 403


# --- client -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer,expected",
    [
        (requests.ConnectTimeout(), LetterError),
        (requests.ReadTimeout(), letterxpress.AnswerLost),
        (requests.ConnectionError(), letterxpress.AnswerLost),
        ((500, {}), letterxpress.AnswerLost),
        ((200, {"status": 200, "data": {}}), letterxpress.AnswerLost),
        ((429, {}), LetterError),
        ((200, {"status": 400}), LetterError),
    ],
)
def test_an_upload_is_only_called_failed_when_that_is_certain(monkeypatch, answer, expected) -> None:
    def request(*_args, **_options):
        if isinstance(answer, Exception):
            raise answer
        return _answer(*answer)

    monkeypatch.setattr(letterxpress.requests, "request", request)
    with pytest.raises(expected):
        letterxpress.LetterXpress({}, live=True).submit(b"pdf", letterxpress.Options(), "DE-1")


# --- pages --------------------------------------------------------------------------------------------------------


def test_every_error_has_a_text() -> None:
    texts = json.loads(Path("frontend/translations/en.json").read_text(encoding="utf-8"))
    source = "".join(
        Path(name).read_text(encoding="utf-8")
        for name in (
            "app/services/letters.py",
            "app/services/letter_pdf.py",
            "app/services/letterxpress.py",
            "app/api/letters.py",
        )
    )
    keys = set(re.findall(r'LetterError\("(\w+)"', source)) | {"refused", "sign_in"}
    assert len(keys) > 15 and [key for key in keys if f"letters.error_{key}" not in texts] == []


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


def test_in_a_browser(client, db_session: Session, tmp_path: Path, service: Service, browser, monkeypatch) -> None:
    """Connect, look at letter and price, send, find it in the list and take it back."""
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    record = _document(db_session, tmp_path)
    shots = os.environ.get("LETTER_SHOTS")
    with signed_in(client, "alice", "de", interface="classic"), live_app(client) as address:
        context = browser.new_context(base_url=address, locale="de-DE", device_scale_factor=2)
        page = context.new_page()
        page.set_default_timeout(15_000)
        page.route(lambda url: not url.startswith(address), lambda route: route.abort())
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))

        def shot(name: str) -> None:
            if shots:
                page.screenshot(path=f"{shots}/{name}.png", full_page=True)

        page.goto(f"/files/{record.id}/letter")
        page.get_by_role("link", name="Briefdienst verbinden").click()
        page.get_by_label("Benutzername bei LetterXpress").fill("alice@lx")
        page.get_by_label("API-Schlüssel").fill(KEY)
        labels = ("Name oder Firma", "Straße und Hausnummer", "Postleitzahl", "Ort")
        for label, value in zip(labels, SENDER.values(), strict=True):
            page.locator("form:not(#own-address)").get_by_label(label, exact=True).fill(value)
        page.get_by_label("Briefe wirklich drucken").check()
        page.get_by_role("button", name="Prüfen und speichern").click()
        page.get_by_text("Guthaben bei LetterXpress: 12,50").wait_for()
        assert page.get_by_label("API-Schlüssel").input_value() == ""
        shot("account")

        page.goto(f"/files/{record.id}")
        page.get_by_role("link", name="Als Brief verschicken").click()
        page.get_by_label("Name oder Firma").fill(RECIPIENT["name"])
        page.get_by_label("Straße und Hausnummer oder Postfach").fill(RECIPIENT["street"])
        page.get_by_label("Postleitzahl").fill(RECIPIENT["zip"])
        page.get_by_label("Ort", exact=True).fill(RECIPIENT["city"])
        shot("form")
        page.get_by_role("button", name="Brief und Preis anzeigen").click()
        button = page.get_by_role("button", name="Für 0,90")
        button.wait_for()
        shot("check")
        assert service.uploads() == []
        button.click()
        page.get_by_text("Der Brief ist übergeben").wait_for()
        assert len(service.uploads()) == 1
        shot("done")
        assert db_session.query(Matter).count() == 0  # waiting for a reply is only offered
        page.get_by_role("button", name="Erinnere mich").click()
        page.get_by_text("DocuElevate erinnert dich, wenn").wait_for()
        assert db_session.query(Matter).one().state == "waiting"
        page.get_by_role("link", name="Zu deinen Briefen").click()
        page.get_by_text("Übergeben, wird gedruckt").wait_for()
        shot("list")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        shot("list_phone")
        page.get_by_role("button", name="Zurückholen").click()
        page.get_by_text("Gestoppt, nicht gedruckt").wait_for()
        context.close()
    assert problems == []


def test_migration_up_and_down() -> None:
    path = Path(__file__).parents[1] / "migrations" / "versions" / "170_letters.py"
    spec = importlib.util.spec_from_file_location("letters_migration", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()  # a second run changes nothing
            for model in (LetterAccount, SentLetter):
                columns = {c["name"] for c in sa.inspect(connection).get_columns(model.__tablename__)}
                assert columns == {c.name for c in model.__table__.columns}
            migration.downgrade()
        assert sa.inspect(connection).get_table_names() == ["files"]
    engine.dispose()
