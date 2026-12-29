"""Letters in somebody else's name (#2059): wording, the power of attorney behind them, its last day, who may use it."""

import datetime as dt
import io
from zoneinfo import ZoneInfo

import pytest
from pypdf import PdfReader

from app.config import settings
from app.models import FileRecord, LetterSender
from app.services import letter_proxy
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in
from tests.test_letter_enclosures import HOME, TO, _document, _words

pytestmark = pytest.mark.integration

URL = "/api/letters/senders"
TODAY = dt.date.today()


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


def _sender(client, proof: FileRecord | None = None, **values) -> int:
    body = {**HOME, "on_behalf_of": "Erna Muster", "proof_file_id": proof.id if proof else None, **values}
    answer = client.post(URL, json=body)
    assert answer.status_code == 201, answer.text
    return max(one["id"] for one in answer.json())


def _letter(client) -> str:
    path = f"/api/reply-drafts/{client.post('/api/reply-drafts', json={'kind': 'letter'}).json()['id']}"
    body = {"recipient": TO, "subject": "Rechnung", "body": "Guten Tag,\n\nbitte schicken Sie mir die Rechnung."}
    assert client.patch(path, json=body).status_code == 200
    return path


def test_the_letter_says_for_whom_and_carries_the_proof(client, db_session, tmp_path) -> None:
    proof = _document(db_session, tmp_path, "Vollmacht", [(595, 842)])
    receipt = _document(db_session, tmp_path, "Quittung", [(595, 842)])
    with signed_in(client, "anna"):
        own = _sender(client, on_behalf_of="")
        other = _sender(client, proof, proof_until=(TODAY + dt.timedelta(days=90)).isoformat())
        path = _letter(client)
        assert "enclosures" not in client.get(path).json()
        client.patch(path, json={"enclosures": [{"file_id": receipt.id}]})
        changed = client.patch(path, json={"sender_id": other}).json()
        assert [one["title"] for one in changed["enclosures"]] == ["Vollmacht", "Quittung"]
        pages = PdfReader(io.BytesIO(client.get(f"{path}/pdf").content)).pages
        text = _words(pages[0])
        assert len(pages) == 3 and "RechnungInVertretungvonErnaMuster" in text
        assert "KarlaBeispielinVertretungvonErnaMuster" in text and "AnlagenVollmachtQuittung" in text
        assert "The power of attorney goes along" in client.get(path.removeprefix("/api")).text
        # The own name again: nothing of the other person stays, the receipt does.
        back = client.patch(path, json={"sender_id": own}).json()
        assert back["behalf"] is None and [one["title"] for one in back["enclosures"]] == ["Quittung"]
        client.patch(f"{URL}/{other}", json={"manner": "order"})
        client.patch(path, json={"sender_id": other})
        record = db_session.get(FileRecord, client.post(f"{path}/file").json()["file_id"])
    assert "Im Auftrag von Erna Muster" in record.ocr_text and record.is_private and record.owner_id == "anna"


def test_the_templates_speak_for_the_other_person(client, db_session, tmp_path) -> None:
    letter = _document(db_session, tmp_path, "Bescheid", [(595, 842)])
    with signed_in(client, "anna"):
        own, other = _sender(client, on_behalf_of=""), _sender(client)
        for kind, part in (
            ("cancellation", "kündige ich im Namen von Erna Muster den"),
            ("objection", "im Namen von Erna Muster "),
        ):
            draft = client.post("/api/reply-drafts", json={"kind": kind, "file_id": letter.id}).json()
            path = f"/api/reply-drafts/{draft['id']}"
            assert part not in draft["body"]
            changed = client.patch(path, json={"sender_id": other}).json()
            assert part in changed["body"] and not changed["edited"]
            assert ("des Vertrags von Erna Muster" in changed["subject"]) == (kind == "cancellation")
            assert client.patch(path, json={"sender_id": own}).json()["body"] == draft["body"]
            # A text of one's own is never rewritten.
            client.patch(path, json={"body": "Mein Text"})
            assert client.patch(path, json={"sender_id": other}).json()["body"] == "Mein Text"


def test_an_expired_proof_does_not_go_along(client, db_session, tmp_path) -> None:
    proof = _document(db_session, tmp_path, "Vollmacht", [(595, 842)])
    yesterday, later = ((TODAY + dt.timedelta(days=days)).isoformat() for days in (-1, 30))
    with signed_in(client, "anna"):
        sender = _sender(client, proof, proof_until=yesterday)
        path = _letter(client)
        page = path.removeprefix("/api")
        assert not client.get(path).json().get("enclosures")
        assert "the power of attorney has expired" in client.get(page).text
        # Valid when it was added, over before the letter is filed.
        client.patch(f"{URL}/{sender}", json={"proof_until": later})
        client.patch(path, json={"sender_id": sender})
        assert client.get(path).json()["gaps"] == []
        client.patch(f"{URL}/{sender}", json={"proof_until": yesterday})
        assert client.get(path).json()["gaps"] == ["proof"]
        assert client.post(f"{path}/file").status_code == 409
        # Whoever takes it away may send the letter without it.
        assert client.patch(path, json={"enclosures": []}).json()["gaps"] == []
        assert client.post(f"{path}/file").status_code == 200


def test_only_an_own_document_can_be_the_proof(client, db_session, tmp_path) -> None:
    proof = _document(db_session, tmp_path, "Vollmacht", [(595, 842)])
    level_e = _document(db_session, tmp_path, "Stufe E", [(595, 842)], protection_level="E")
    for person, status in (("ben", 403), ("cleo", 404)):
        with signed_in(client, person):
            sender = _sender(client)
            assert client.post(URL, json={**HOME, "proof_file_id": proof.id}).status_code == status
            assert client.patch(f"{URL}/{sender}", json={"proof_file_id": proof.id}).status_code == status
            assert "Vollmacht" not in client.get(URL).text
    with signed_in(client, "anna"):
        assert client.post(URL, json={**HOME, "proof_file_id": level_e.id}).status_code == 409
        _sender(client, proof)
        # Given to somebody else later on: it no longer goes along.
        proof.owner_id = "ben"
        db_session.commit()
        assert not client.get(_letter(client)).json().get("enclosures")


def test_one_reminder_before_the_last_day(client, db_session, tmp_path, monkeypatch) -> None:
    proof = _document(db_session, tmp_path, "Vollmacht", [(595, 842)])
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(letter_proxy, "notify_owner", lambda _db, owner, *, detail, **_: sent.append((owner, detail)))
    now = dt.datetime.now(ZoneInfo("Europe/Berlin")).replace(hour=12)
    with signed_in(client, "anna"):
        sender = _sender(client, proof, proof_until=(now.date() + dt.timedelta(days=31)).isoformat())
    assert letter_proxy.send_proof_reminders(db_session, now) == 0
    assert letter_proxy.send_proof_reminders(db_session, now + dt.timedelta(days=1)) == 1
    assert letter_proxy.send_proof_reminders(db_session, now + dt.timedelta(days=2)) == 0
    [(owner, detail)] = sent
    assert owner == "anna" and "Erna Muster" in detail and "/account/letters#senders" in detail
    # A new last day is reminded of again, one that is over is not.
    db_session.get(LetterSender, sender).proof_until = now.date() + dt.timedelta(days=5)
    db_session.commit()
    assert letter_proxy.send_proof_reminders(db_session, now) == 1
    assert letter_proxy.send_proof_reminders(db_session, now + dt.timedelta(days=9)) == 0


@pytest.mark.parametrize("width", [390, 1280])
def test_set_up_and_write_in_the_browser(client, db_session, tmp_path, width) -> None:
    _document(db_session, tmp_path, "Vollmacht", [(595, 842)])
    with signed_in(client, "anna"), live_app(client) as address, launch_browser() as browser:
        page = browser.new_page(viewport={"width": width, "height": 900})
        page.goto(f"{address}/account/letters")
        for name in ("name", "street", "zip", "city"):
            page.fill(f"#senders [name={name}]", HOME[name])
        page.click("[data-proxy] summary")
        page.fill("[name=on_behalf_of]", "Erna Muster")
        page.focus("[name=proof_search]")
        page.click("[data-proxy] li button:has-text('Vollmacht')")
        page.fill("[name=proof_until]", (TODAY + dt.timedelta(days=60)).isoformat())
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=str(tmp_path / f"form-{width}.png"), full_page=True)
        page.click("#senders button[type=submit]")
        page.wait_for_selector("#senders li:has-text('for Erna Muster')")
        page.wait_for_load_state("networkidle")
        # Opening it again shows what is stored.
        page.click("#senders li button >> nth=0")
        assert page.input_value("[name=on_behalf_of]") == "Erna Muster"
        assert page.input_value("[name=proof_until]")
        path = _letter(client).removeprefix("/api")
        page.goto(f"{address}{path}")
        page.wait_for_selector("#reply-proof:has-text('Erna Muster')")
        page.wait_for_load_state("networkidle")
        page.screenshot(path=str(tmp_path / f"letter-{width}.png"), full_page=True)
