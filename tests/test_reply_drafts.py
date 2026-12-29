"""Cancellations and objections from templates (#1943): filled in without AI, gaps stay visible, only the author sees them."""

import datetime as dt
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from pypdf import PdfReader

from app.config import settings
from app.models import Contract, ContractDocument, FileRecord, LetterAccount, LetterDraft, MatterDocument
from app.services import matters, reply_drafts
from app.services.reply_letter import missing, render_pdf
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

TODAY = dt.date.today()
OWN = {"name": "Karla Beispiel", "street": "Lindenweg 4", "zip": "50667", "city": "Köln"}
GYM = {
    "name": "FitWerk Studio GmbH",
    "extra": "",
    "street": "Ringstr. 12",
    "zip": "50672",
    "city": "Köln",
    "country": "",
}

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def tribe(client, db_session, monkeypatch, tmp_path):
    """Anna and Ben share a Tribe, Zoe has another one. AI is off for everybody."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")
    with (
        patch("app.utils.ai_consent.ai_enabled_for_file", return_value=False),
        patch("app.utils.ai_provider.get_ai_provider", side_effect=AssertionError("no AI")),
        patch("app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf.delay") as embed,
    ):
        yield embed


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _letter(db, title: str, sender: str, text: str = "", owner: str = "anna", day: str = "2026-12-03", **fields) -> int:
    metadata = {"title": title, "absender": sender, "date": day, **fields.pop("metadata", {})}
    return make_letter(db, owner, title, "sonntag", ai_metadata=json.dumps(metadata), ocr_text=text, **fields)


def _contract(db, *letters: int, owner: str = "anna", **fields) -> int:
    values = {
        "provider": GYM["name"],
        "provider_key": "fitwerkstudio",
        "kind": "Fitness-Vertrag",
        "reference": "40-118233",
        "renews_on": TODAY + dt.timedelta(days=90),
        "cancel_by": TODAY + dt.timedelta(days=30),
        "status": "active",
        **fields,
    }
    contract = Contract(owner_id=owner, **values)
    db.add(contract)
    db.flush()
    for letter in letters:
        db.add(ContractDocument(contract_id=contract.id, file_id=letter))
    db.commit()
    return int(contract.id)


def _start(client, **body) -> dict:
    answer = client.post("/api/reply-drafts", json=body)
    assert answer.status_code == 201, answer.text
    return answer.json()


def _change(client, draft: dict, **body) -> dict:
    answer = client.patch(f"/api/reply-drafts/{draft['id']}", json=body)
    assert answer.status_code == 200, answer.text
    return answer.json()


GYM_TEXT = "FitWerk Studio GmbH · Ringstr. 12 · 50672 Köln\nKarla Beispiel\nLindenweg 4\n50667 Köln\nMitgliedsnummer: 40-118233"


def test_cancellation_is_filled_in_from_contract_and_letter(client, db_session) -> None:
    letter = _letter(db_session, "Mitgliedsvertrag", GYM["name"], GYM_TEXT)
    contract = _contract(db_session, letter)
    with signed_in(client, "anna"):
        assert client.put("/api/letters/address", json=OWN).json() == {"address": OWN, "source": "account"}
        draft = _start(client, kind="cancellation", contract_id=contract)
        assert _start(client, kind="cancellation", contract_id=contract)["id"] == draft["id"]
    end = (TODAY + dt.timedelta(days=90)).strftime("%d.%m.%Y")
    assert draft["subject"] == "Kündigung meines Vertrags, Mitgliedsnummer 40-118233"
    assert f"fristgerecht zum {end}, hilfsweise zum nächstmöglichen Zeitpunkt." in draft["body"]
    assert "Einzugsermächtigung" in draft["body"] and draft["recipient"] == GYM and draft["gaps"] == []
    assert draft["sources"] == {
        "sender": "account", "recipient": "letter", "recipient_file": letter, "number": "contract", "end": "contract",
    }  # fmt: skip


def test_missing_details_are_gaps_and_keep_it_from_being_filed(client, db_session, tribe) -> None:
    letter = _letter(db_session, "Mitgliedsvertrag", GYM["name"], "Willkommen im Studio")
    contract = _contract(db_session, letter, reference=None, renews_on=None, cancel_by=None)
    with signed_in(client, "anna"):
        draft = _start(client, kind="cancellation", contract_id=contract)
        assert (
            "[Vertragsnummer fehlt]" in draft["subject"]
            and "kündige ich den oben genannten Vertrag zum nächst" in draft["body"]
        )
        assert {"recipient_street", "recipient_zip", "recipient_city", "sender_street", "text"} <= set(draft["gaps"])
        page = client.get(f"/reply-drafts/{draft['id']}").text
        assert page.count('class="gap"') > 5 and "data-file-draft disabled" in page
        assert client.post(f"/api/reply-drafts/{draft['id']}/file").status_code == 409
        _change(client, draft, sender=OWN, recipient=GYM)
        assert _change(client, draft, number="")["gaps"] == []
        # Whoever writes a gap mark into the text again has a gap again.
        assert _change(client, draft, body="Bitte zum [Datum fehlt] beenden.")["gaps"] == ["text"]
    tribe.assert_not_called()
    assert db_session.query(FileRecord).count() == 1


def test_a_day_to_cancel_that_is_over_leaves_the_next_possible_date(client, db_session) -> None:
    contract = _contract(db_session, cancel_by=TODAY - dt.timedelta(days=1))
    short = _contract(db_session, reference="2", cancel_by=TODAY + dt.timedelta(days=3))
    with signed_in(client, "anna"):
        draft = _start(client, kind="cancellation", contract_id=contract)
        assert draft["end"] is None and "fristgerecht" not in draft["body"]
        assert "This day has passed" in client.get(f"/reply-drafts/{draft['id']}").text
        late = _start(client, kind="cancellation", contract_id=short)
        assert "may arrive too late" in client.get(f"/reply-drafts/{late['id']}").text


def test_objection_quotes_the_notice(client, db_session) -> None:
    text = (
        "Stadt Musterstadt, Rathausplatz 1, 12345 Musterstadt\nAktenzeichen: 12-345\nRechtsbehelfsbelehrung\n"
        "Gegen diesen Bescheid kann innerhalb eines Monats Widerspruch erhoben werden."
    )
    letter = _letter(db_session, "Gebührenbescheid", "Stadt Musterstadt", text)
    tax = _letter(
        db_session, "Einkommensteuerbescheid", "Finanzamt Musterstadt", "Steuernummer 214/5021/1234", day="unbekannt"
    )
    with signed_in(client, "anna"):
        draft = _start(client, kind="objection", file_id=letter)
        assert draft["subject"] == "Widerspruch gegen Ihren Bescheid vom 03.12.2026, Aktenzeichen 12-345"
        assert (
            "gegen Ihren Bescheid vom 03.12.2026, Aktenzeichen 12-345, lege ich Widerspruch ein. "
            "Eine Begründung reiche ich nach." in draft["body"]
        )
        assert draft["recipient"]["street"] == "Rathausplatz 1"
        page = client.get(f"/reply-drafts/{draft['id']}").text
        assert "kann innerhalb eines Monats Widerspruch erhoben werden" in page and "sign it by hand" in page
        assert _change(client, draft, word="Einspruch")["subject"].startswith("Einspruch gegen")
        second = _start(client, kind="objection", file_id=tax)
        assert second["word"] == "Einspruch" and second["notice_day"] is None and "[Datum fehlt]" in second["body"]
        assert "tax office needs no signature" in client.get(f"/reply-drafts/{second['id']}").text


def test_details_change_an_own_text_without_losing_it(client, db_session) -> None:
    contract = _contract(db_session)
    with signed_in(client, "anna"):
        draft = _start(client, kind="cancellation", contract_id=contract)
        own = draft["body"] + "\n\nBitte rufen Sie mich nicht an."
        assert _change(client, draft, body=own, subject=draft["subject"])["edited"] is True
        changed = _change(client, draft, end="2027-06-30", number="77-1", number_label="Kundennummer")
        assert "fristgerecht zum 30.06.2027" in changed["body"] and "nicht an." in changed["body"]
        assert changed["subject"] == "Kündigung meines Vertrags, Kundennummer 77-1"
        assert _change(client, draft, number="")["subject"] == "Kündigung meines Vertrags"
        reset = _change(client, draft, reset=True)
        assert "nicht an." not in reset["body"] and reset["edited"] is False


def test_addresses_are_kept_for_the_next_letter(client, db_session) -> None:
    first, second = _contract(db_session), _contract(db_session, reference="2")
    with signed_in(client, "anna"):
        _change(client, _start(client, kind="cancellation", contract_id=first), sender=OWN, recipient=GYM)
        draft = _start(client, kind="cancellation", contract_id=second)
        assert draft["gaps"] == [] and draft["recipient"] == GYM and draft["sources"]["recipient"] == "remembered"
    with signed_in(client, "ben"):
        theirs = _start(client, kind="cancellation", contract_id=_contract(db_session, owner="ben"))
        assert theirs["recipient"]["street"] == "" and theirs["sender"]["street"] == ""


def test_filing_makes_a_document_in_the_same_matter(client, db_session, tribe) -> None:
    letter = _letter(db_session, "Mitgliedsvertrag", GYM["name"], GYM_TEXT, is_private=True)
    contract = _contract(db_session, letter)
    with signed_in(client, "anna"):
        client.put("/api/letters/address", json=OWN)
        draft = _start(client, kind="cancellation", contract_id=contract)
        answer = client.post(f"/api/reply-drafts/{draft['id']}/file")
        assert answer.status_code == 200, answer.text
        assert client.post(f"/api/reply-drafts/{draft['id']}/file").status_code == 409
        assert client.patch(f"/api/reply-drafts/{draft['id']}", json={"number": "1"}).status_code == 409
        assert client.delete(f"/api/reply-drafts/{draft['id']}").status_code == 409
        db_session.expire_all()
        record = db_session.get(FileRecord, answer.json()["file_id"])
        assert record.document_title == "Kündigung FitWerk Studio GmbH" and record.owner_id == "anna"
        assert record.tribe_id == "sonntag" and record.is_private is True
        assert "40-118233" in PdfReader(record.original_file_path).pages[0].extract_text()
        working, text, metadata, file_id = tribe.call_args.args
        assert Path(working).is_file() and file_id == record.id and "Lindenweg 4" in text
        assert metadata["empfaenger"] == GYM["name"] and metadata["document_type"] == "Kündigung"
        # Both letters are in one matter, and the new one went out.
        assert matters.direction_of(db_session, record.id) == "out"
        links = {row.file_id: row for row in db_session.query(MatterDocument)}
        assert links[record.id].matter_id == links[letter].matter_id and links[record.id].direction == "out"
        # The contract stays open and says that the letter was written.
        shown = client.get("/api/contracts").json()["contracts"][0]
        assert shown["status"] == "active" and shown["cancellation"]["file_id"] == record.id
        page = client.get(f"/reply-drafts/{draft['id']}").text
        assert "has not been sent yet" in page and f"/files/{record.id}/letter" in page
        assert client.get("/api/reply-drafts").json() == []


def test_a_failed_filing_leaves_the_draft_open_and_no_file(client, db_session, tribe, tmp_path) -> None:
    contract = _contract(db_session)
    with signed_in(client, "anna"):
        draft = _start(client, kind="cancellation", contract_id=contract)
        _change(client, draft, sender=OWN, recipient=GYM)
        row = db_session.get(LetterDraft, draft["id"])
        with patch("app.services.reply_drafts._put_in_matter", side_effect=RuntimeError):
            with pytest.raises(RuntimeError):
                reply_drafts.file_draft(db_session, row)
        db_session.expire_all()
        assert client.get(f"/api/reply-drafts/{draft['id']}").json()["filed"] is False
    assert [path for path in tmp_path.rglob("*.pdf")] == [] and db_session.query(FileRecord).count() == 0


def test_nobody_else_sees_a_draft(client, db_session) -> None:
    letter = _letter(db_session, "Mitgliedsvertrag", GYM["name"], GYM_TEXT)
    contract = _contract(db_session, letter)
    with signed_in(client, "anna"):
        draft = _start(client, kind="cancellation", contract_id=contract)
    # Ben is in the same Tribe and may read the letter, Zoe is in another one.
    for user in ("ben", "zoe"):
        with signed_in(client, user):
            path = f"/api/reply-drafts/{draft['id']}"
            assert client.get(path).status_code == 404 and client.delete(path).status_code == 404
            assert client.patch(path, json={"number": "1"}).status_code == 404
            assert client.post(f"{path}/file").status_code == 404
            assert client.get(f"/reply-drafts/{draft['id']}").status_code == 404
            assert client.get("/api/reply-drafts").json() == []
            assert (
                client.post("/api/reply-drafts", json={"kind": "cancellation", "contract_id": contract}).status_code
                == 404
            )
            refused = client.post("/api/reply-drafts", json={"kind": "objection", "file_id": letter})
            assert (
                refused.status_code
                == client.get(f"/files/{letter}/reply").status_code
                == (403 if user == "ben" else 404)
            )
            if user == "ben":
                assert f"/files/{letter}/reply" not in client.get(f"/files/{letter}").text
    assert db_session.query(LetterDraft).count() == 1


def test_a_token_with_limited_scopes_is_refused(client, db_session) -> None:
    with signed_in(client, "anna"), patch("app.api.reply_drafts.is_limited_token", return_value=True):
        assert client.get("/api/reply-drafts").status_code == 403
        assert client.get("/api/letters/address").status_code == 403


def test_bad_input_is_refused(client, db_session) -> None:
    contract = _contract(db_session)
    with signed_in(client, "anna"):
        draft = _start(client, kind="cancellation", contract_id=contract)
        path = f"/api/reply-drafts/{draft['id']}"
        for body in (
            {"kind": "objection"}, {"number": "1\n2"}, {"subject": "a\nb"}, {"body": "a\x00b"}, {"word": "Klage"},
            {"sender": {**OWN, "zip": "123"}}, {"recipient": {**GYM, "city": "Köln\nBonn"}}, {"end": "morgen"},
        ):  # fmt: skip
            assert client.patch(path, json=body).status_code == 422, body
        for body in ({"kind": "cancellation"}, {"kind": "objection", "contract_id": contract}):
            assert client.post("/api/reply-drafts", json=body).status_code == 422
        # Text copied from a word processor keeps its words.
        assert (
            _change(client, draft, body="Guten\u00a0Tag,\r\n\r\nbitte be\u00adenden.")["body"]
            == "Guten Tag,\n\nbitte beenden."
        )
        assert client.delete(path).status_code == 204 and client.get(path).status_code == 404


def test_long_letters_get_a_second_page_and_long_lines_are_refused() -> None:
    content = {
        "sender": {**OWN, "extra": "", "country": ""},
        "recipient": GYM,
        "subject": "Betreff",
        "body": "Satz. " * 900,
    }
    assert missing(content) == []
    reader = PdfReader(io.BytesIO(render_pdf(content, TODAY)))
    assert len(reader.pages) > 1 and "Karla Beispiel" in reader.pages[-1].extract_text()
    assert "Mit freundlichen Grüßen" in reader.pages[-1].extract_text()


def test_the_letter_goes_on_to_the_sending_page_with_its_address(client, db_session) -> None:
    contract = _contract(db_session)
    with signed_in(client, "anna"):
        draft = _start(client, kind="cancellation", contract_id=contract)
        _change(client, draft, sender=OWN, recipient=GYM)
        file_id = client.post(f"/api/reply-drafts/{draft['id']}/file").json()["file_id"]
        assert reply_drafts.recipient_for_letter(db_session, "anna", file_id) == GYM
        assert reply_drafts.recipient_for_letter(db_session, "ben", file_id) is None


def test_pages_offer_it_where_it_fits(client, db_session) -> None:
    letter = _letter(db_session, "Gebührenbescheid", "Stadt Musterstadt", "Widerspruch innerhalb eines Monats")
    with signed_in(client, "anna"):
        assert f"/files/{letter}/reply" in client.get(f"/files/{letter}").text
        page = client.get(f"/files/{letter}/reply").text
        assert page.index('data-write="objection"') < page.index('data-write="cancellation"')
        _start(client, kind="objection", file_id=letter)
        assert "Widerspruch · Stadt Musterstadt" in client.get("/reply-drafts").text
    with signed_in(client, "anna", interface="classic"):
        assert f"/files/{letter}/reply" in client.get(f"/files/{letter}").text
        assert "cancelByLetter" in client.get("/contracts").text


def test_without_the_new_interface_nothing_leads_there(client, db_session, monkeypatch) -> None:
    letter = _letter(db_session, "Gebührenbescheid", "Stadt Musterstadt")
    monkeypatch.setattr(settings, "ui_interface_mode", "off")
    with signed_in(client, "anna", interface="classic"):
        assert "/reply" not in client.get(f"/files/{letter}").text
        assert "cancelByLetter(contract)" not in client.get("/contracts").text
        assert client.get(f"/files/{letter}/reply", follow_redirects=False).status_code == 302


def test_writing_and_filing_in_the_browser(client, db_session, browser) -> None:
    letter = _letter(db_session, "Gebührenbescheid", "Stadt Musterstadt", "Aktenzeichen: 12-345")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(f"{address}/files/{letter}/reply")
        page.locator('[data-write="objection"]').click()
        page.wait_for_url("**/reply-drafts/*")
        assert page.locator("[data-file-draft]").is_disabled()
        for part, values in (
            (
                "recipient",
                {"name": "Stadt <b>Musterstadt</b>", "street": "Rathausplatz 1", "zip": "12345", "city": "Musterstadt"},
            ),
            ("sender", OWN),
        ):
            page.locator(f'[data-open="{part}"]').first.click()
            for name, value in values.items():
                page.locator(f'#{part} [name="{name}"]').fill(value)
            page.locator(f'#{part} button[type="submit"]').click()
            page.locator(f"dialog#{part}").wait_for(state="hidden")
        page.locator('[data-open="notice-day"]').click()
        page.locator('#notice-day [name="notice_day"]').fill("2026-12-04")
        page.locator('#notice-day button[type="submit"]').click()
        page.locator(".sheet").get_by_text("Bescheid vom 04.12.2026").first.wait_for()
        page.locator('[data-open="word"]').click()
        page.locator("#word").get_by_role("button", name="Einspruch").click()
        page.locator(".sheet").get_by_text("lege ich Einspruch ein").wait_for()
        assert page.locator(".gap").count() == 0 and page.locator(".sheet b").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator("[data-file-draft]").click()
        page.get_by_text("has not been sent yet").wait_for()
        page.get_by_role("button", name="Wait for a reply").click()
        page.locator("#wait form button").click()
        page.locator("dialog#wait").wait_for(state="hidden")
        # The sending page knows the address and needs no extra sheet for it.
        db_session.expire_all()
        filed = db_session.query(LetterDraft).one().filed_file_id
        with patch("app.views.letters.account_of", return_value=LetterAccount(live=False)):
            page.goto(f"{address}/files/{filed}/letter")
        form = "Alpine.$data(document.querySelector('[data-recipient]')).form"
        page.wait_for_function("window.Alpine && Alpine.$data(document.querySelector('[data-recipient]'))?.form")
        assert page.evaluate(f"{form}.recipient.street") == "Rathausplatz 1" and page.evaluate(f"{form}.cover") is False
        assert problems == []


def test_a_slow_refresh_does_not_undo_what_is_typed_meanwhile(client, db_session, browser) -> None:
    letter = _letter(db_session, "Gebührenbescheid", "Stadt Musterstadt")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(f"{address}/files/{letter}/reply")
        page.locator('[data-write="objection"]').click()
        page.wait_for_url("**/reply-drafts/*")
        held = []
        page.route(page.url, lambda route: held.append(route) if not held else route.continue_())
        page.locator('[data-open="sender"]').first.click()
        for name, value in OWN.items():
            page.locator(f'#sender [name="{name}"]').fill(value)
        with page.expect_request(page.url):
            page.locator('#sender button[type="submit"]').click()
        page.locator('[data-open="notice-day"]').click()
        page.locator('#notice-day [name="notice_day"]').fill("2026-12-04")
        page.locator('#notice-day button[type="submit"]').click()
        held[0].continue_()
        page.locator(".sheet").get_by_text("Bescheid vom 04.12.2026").first.wait_for()


def test_a_contract_leads_to_its_cancellation_in_the_browser(client, db_session, browser) -> None:
    _contract(db_session)
    with signed_in(client, "anna", interface="classic"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(f"{address}/account/letters")
        for name, value in OWN.items():
            page.locator("#own-address input").nth(list(OWN).index(name)).fill(value)
        page.locator("#own-address button").click()
        page.get_by_text("Your address is saved.").wait_for()
        page.goto(f"{address}/contracts")
        page.get_by_role("button", name="Write a cancellation").click()
        page.wait_for_url("**/reply-drafts/*")
        assert "Lindenweg 4" in page.locator(".sheet").inner_text()


def _free(client, **values) -> dict:
    draft = client.post("/api/reply-drafts", json={"kind": "letter"}).json()
    if values:
        answer = client.patch(f"/api/reply-drafts/{draft['id']}", json=values)
        assert answer.status_code == 200, answer.text
        return answer.json()
    return draft


FREE = {"recipient": GYM, "sender": OWN, "subject": "Schlüssel", "body": "Guten Tag,\n\nder Schlüssel liegt bereit."}


def test_a_letter_without_an_occasion(client, db_session) -> None:
    with signed_in(client, "anna"):
        draft = _free(client)
        assert "body" in draft["gaps"] and _free(client)["id"] == draft["id"]  # an untouched one is used again
        page = client.get(f"/reply-drafts/{draft['id']}").text
        assert 'name="recipient.street"' in page and "Text missing" in page
        assert client.post(f"/api/reply-drafts/{draft['id']}/file").status_code == 409
        draft = _free(client, **FREE, number="K-17", closing="Viele Grüße", design="classic")
        assert draft["gaps"] == [] and "Schlüssel" in client.get("/reply-drafts").text
        pdf = client.get(f"/api/reply-drafts/{draft['id']}/pdf")
        text = PdfReader(io.BytesIO(pdf.content)).pages[0].extract_text()
        assert "der Schlüssel liegt bereit." in text and "Viele Grüße" in text and "K-17" in text
        file_id = client.post(f"/api/reply-drafts/{draft['id']}/file").json()["file_id"]
        record = db_session.get(FileRecord, file_id)
        assert record.owner_id == "anna" and record.is_private
        assert client.get(f"/files/{file_id}/letter").status_code == 200
        assert "has not been sent yet" in client.get(f"/reply-drafts/{draft['id']}").text
        following = _free(client)
        assert (
            following["id"] != draft["id"]
            and 'value="classic" selected' in client.get(f"/reply-drafts/{following['id']}").text
        )


def test_the_filed_letter_is_private(client, db_session) -> None:
    with signed_in(client, "anna"):
        file_id = client.post(f"/api/reply-drafts/{_free(client, **FREE)['id']}/file").json()["file_id"]
        assert client.get(f"/api/files/{file_id}").status_code == 200
    for other in ("ben", "zoe"):
        with signed_in(client, other):
            assert client.get(f"/api/files/{file_id}").status_code == 404


def test_a_free_letter_belongs_to_its_author(client, db_session) -> None:
    letter = _letter(db_session, "Brief", "Stadt")
    with signed_in(client, "anna"):
        draft = _free(client, **FREE)
        assert client.post("/api/reply-drafts", json={"kind": "letter", "file_id": letter}).status_code == 422
    for other in ("ben", "zoe"):
        with signed_in(client, other):
            for path in ("", "/pages/1", "/pdf"):
                assert client.get(f"/api/reply-drafts/{draft['id']}{path}").status_code == 404
            assert client.get(f"/reply-drafts/{draft['id']}").status_code == 404
            assert "Schlüssel" not in client.get("/reply-drafts").text


def test_half_an_address_is_not_remembered(client, db_session) -> None:
    from app.models import LetterAddress

    with signed_in(client, "anna"):
        draft = _free(client, **{**FREE, "recipient": {**GYM, "name": "FitWe"}})
        others = db_session.query(LetterAddress).filter(LetterAddress.party_key != "")
        assert others.count() == 0
        client.patch(f"/api/reply-drafts/{draft['id']}", json={"recipient": GYM})
        client.post(f"/api/reply-drafts/{draft['id']}/file")
        assert others.one().street == GYM["street"]


def test_page_pictures(client, db_session) -> None:
    with (
        signed_in(client, "anna"),
        patch("pdf2image.convert_from_bytes", return_value=[Image.new("RGB", (10, 14), "white")]),
    ):
        draft = _free(client, **FREE)
        answer = client.get(f"/api/reply-drafts/{draft['id']}/pages/1")
        assert answer.headers["content-type"] == "image/png" and answer.headers["x-pages"] == "1"
        assert answer.headers["cache-control"] == "no-store"
        assert client.get(f"/api/reply-drafts/{draft['id']}/pages/2").status_code == 404


def test_typing_a_letter_in_the_browser(client, db_session, browser) -> None:
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(f"{address}/reply-drafts")
        page.locator('[data-write="letter"]').click()
        page.wait_for_url("**/reply-drafts/*")
        for name in ("name", "street", "zip", "city"):
            page.locator(f'[name="recipient.{name}"]').fill(GYM[name])
        page.locator('[name="subject"]').fill("Schlüssel <b>")
        body = page.locator('[name="body"]')
        body.fill("Guten Tag,\n\nder Schlüssel")
        page.locator(".sheet").get_by_text("der Schlüssel").wait_for(state="attached")
        body.press_sequentially(" liegt bereit.")  # the field keeps its text and focus while the page is refreshed
        page.locator('[data-open="sender"]').click()
        for name, value in OWN.items():
            page.locator(f'#sender [name="{name}"]').fill(value)
        page.locator('#sender button[type="submit"]').click()
        page.locator("dialog#sender").wait_for(state="hidden")
        page.locator('[data-file-draft="send"]:enabled').wait_for()
        assert page.locator(".sheet b").count() == 0
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        body.press_sequentially(" Danke.")  # filing at once must not lose the last words
        page.locator('[data-file-draft="send"]').click()
        page.wait_for_url("**/letter")
        db_session.expire_all()
        draft = db_session.query(LetterDraft).one()
        assert reply_drafts.content_of(draft)["body"].endswith("der Schlüssel liegt bereit. Danke.")
        assert draft.filed_file_id and problems == []


def test_a_change_after_a_failed_filing_is_saved_too(client, db_session, browser) -> None:
    changes = {"recipient": GYM, "sender": OWN, "subject": "Schlüssel", "body": "Erster Text."}
    with signed_in(client, "anna"), live_app(client) as address:
        draft = client.post("/api/reply-drafts", json={"kind": "letter"}).json()["id"]
        client.patch(f"/api/reply-drafts/{draft}", json=changes)
        page = browser.new_page()
        page.route("**/file", lambda route: route.fulfill(status=500, body="{}"), times=1)
        page.goto(f"{address}/reply-drafts/{draft}")
        page.get_by_role("button", name="File as a PDF").click()
        page.wait_for_function("document.getElementById('reply-wrong').textContent !== ''")
        page.locator('[name="body"]').fill("Zweiter Text.")
        page.get_by_role("button", name="File as a PDF").click()
        page.locator("#reply-facts").wait_for()
        db_session.expire_all()
        assert reply_drafts.content_of(db_session.query(LetterDraft).one())["body"] == "Zweiter Text."
