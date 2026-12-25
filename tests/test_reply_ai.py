"""The AI writes the text of a free reply (#1943): only after a click, only where it may, and nothing invented unmarked."""

import json
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import FileRecord, LetterDraft
from app.services.letter_pdf import Address
from app.utils import reply_ai
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

OWN = Address(name="Karla Beispiel", street="Lindenweg 4", zip="50667", city="Köln")
LETTER = (
    "Autohaus Nord GmbH, Hafenstr. 3, 24103 Kiel\nKarla  Beispiel\nLindenweg 4\n50667 Köln\nKundennummer: 88123\n"
    "Kiel, 03.12.2026\nBitte zahlen Sie die Rechnung über 1.240,50 EUR bis zum 15.01.2027."
)
ANSWER = "Sehr geehrte Damen und Herren,\n\nden Betrag von 1.240,50 EUR zahle ich ab dem 01.02.2027 in Raten zu 50 Euro.\n\nMit freundlichen Grüßen\nKarla"
NOTES = "Rate, 50 Euro im Monat"


@pytest.mark.unit
class TestRules:
    def test_own_address_is_not_sent(self) -> None:
        text = reply_ai.without_own_address(LETTER, OWN)
        assert "Hafenstr. 3" in text and not any(part in text for part in ("Beispiel", "Lindenweg", "50667"))
        assert reply_ai.without_own_address(LETTER, Address(name="", street="", zip="", city="")) == LETTER

    def test_only_paragraphs_are_taken(self) -> None:
        assert reply_ai.clean(ANSWER) == "den Betrag von 1.240,50 EUR zahle ich ab dem 01.02.2027 in Raten zu 50 Euro."
        assert reply_ai.clean("```\n**Eins**\n\n\nZwei\x00\n```") == "Eins\n\nZwei"
        assert reply_ai.clean("Sehr geehrte Frau Muster,\ndanke für Ihr Schreiben.") == "danke für Ihr Schreiben."
        assert reply_ai.clean(None) == "" == reply_ai.clean("x" * 7000)

    @pytest.mark.parametrize(
        ("text", "marked"),
        [
            ("Die 1.240,50 EUR zahle ich bis 15. Januar 2027 in Raten zu 50,00 Euro.", []),
            ("Ihre Frist am 15.01. und die 1240,50 Euro, Kundennummer 88123", []),
            ("Ich zahle ab dem 01.02.2027.", ["01.02.2027"]),
            ("Ich zahle am 15.01.2028.", ["15.01.2028"]),
            ("Ich zahle 1.240,00 Euro in 7 Raten.", ["1.240,00", "7"]),
            ("Ich zahle bald, [Datum fehlt].", []),
        ],
    )
    def test_values_without_a_basis_are_found(self, text: str, marked: list[str]) -> None:
        assert reply_ai.without_basis(text, (LETTER, NOTES)) == marked


@pytest.fixture
def tribe(client, db_session, monkeypatch, tmp_path):
    """Anna and Ben share a Tribe, Zoe has another one. The switch is on."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "reply_ai_enabled", True)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")
    details = {"title": "Rechnung", "absender": "Autohaus Nord GmbH", "date": "2026-12-03"}
    return make_letter(db_session, "anna", "Rechnung", "sonntag", ai_metadata=json.dumps(details), ocr_text=LETTER)


def _draft(client, letter: int) -> str:
    draft = client.post("/api/reply-drafts", json={"kind": "reply", "file_id": letter}).json()
    client.patch(f"/api/reply-drafts/{draft['id']}", json={"sender": {"name": OWN.name, "street": OWN.street, "zip": OWN.zip, "city": OWN.city}})  # fmt: skip
    return f"/api/reply-drafts/{draft['id']}"


@pytest.mark.integration
class TestWriting:
    def test_nothing_is_switched_on_by_default(self) -> None:
        assert type(settings).model_fields["reply_ai_enabled"].default is False

    def test_an_empty_reply_works_without_ai(self, client, db_session, tribe, monkeypatch) -> None:
        monkeypatch.setattr(settings, "reply_ai_enabled", False)
        with signed_in(client, "anna"), patch("app.utils.reply_ai.ask_model", side_effect=AssertionError("no AI")):
            path = _draft(client, tribe)
            draft = client.get(path).json()
            assert draft["subject"] == "Ihr Schreiben vom 03.12.2026, Kundennummer 88123" and draft["gaps"] == ["text"]
            assert client.post(f"{path}/write", json={"notes": NOTES}).status_code == 409
            assert "data-ask" not in client.get(path.removeprefix("/api")).text
            filled = client.patch(path, json={"body": "Guten Tag,\n\nich zahle in Raten."}).json()
            assert filled["gaps"] == []
            with patch("app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf.delay"):
                done = client.post(f"{path}/file").json()
            assert done["title"] == "Antwort Autohaus Nord GmbH"
            assert client.post(f"{path}/write", json={"notes": NOTES}).status_code == 409

    def test_the_text_comes_from_letter_and_notes(self, client, db_session, tribe) -> None:
        with signed_in(client, "anna"), patch("app.utils.reply_ai.ask_model", return_value=(ANSWER, "m")) as ask:
            path = _draft(client, tribe)
            ask.assert_not_called()
            draft = client.post(f"{path}/write", json={"notes": NOTES}).json()
            sent = json.dumps(ask.call_args.args[1], ensure_ascii=False)
            assert NOTES in sent and "Hafenstr. 3" in sent and "Lindenweg" not in sent and "Beispiel" not in sent
            assert draft["body"].startswith("Sehr geehrte Damen und Herren,\n\nden Betrag")
            assert draft["check"] == ["01.02.2027"] and draft["gaps"] == []
            page = client.get(path.removeprefix("/api")).text
            assert "please check it" in page and "Written by the AI" in page
            # The text before it comes back, and the mark goes with the value.
            back = client.patch(path, json={"undo": True}).json()
            assert back["gaps"] == ["text"]
            client.patch(path, json={"undo": True})
            client.patch(path, json={"body": "Ich zahle ab März."})
            assert "please check it" not in client.get(path.removeprefix("/api")).text

    def test_a_failing_ai_changes_nothing(self, client, db_session, tribe) -> None:
        with signed_in(client, "anna"):
            path = _draft(client, tribe)
            before = client.get(path).json()
            for answer in ({"side_effect": RuntimeError("secret detail")}, {"return_value": ("", "m")}):
                with patch("app.utils.reply_ai.ask_model", **answer):
                    refused = client.post(f"{path}/write", json={"notes": NOTES})
                assert refused.status_code == 409 and "secret" not in refused.text
            assert client.get(path).json() == before

    def test_level_e_and_an_ai_switch_that_is_off_keep_it_away(self, client, db_session, tribe) -> None:
        with signed_in(client, "anna"), patch("app.utils.reply_ai.ask_model") as ask:
            path = _draft(client, tribe)
            with patch("app.utils.reply_ai.ai_enabled_for_file", return_value=False):
                assert client.post(f"{path}/write", json={"notes": NOTES}).status_code == 409
            db_session.query(FileRecord).filter_by(id=tribe).update({"protection_level": "E"})
            db_session.commit()
            assert client.post(f"{path}/write", json={"notes": NOTES}).status_code == 409
            ask.assert_not_called()

    def test_templates_never_use_it(self, client, db_session, tribe) -> None:
        with signed_in(client, "anna"), patch("app.utils.reply_ai.ask_model") as ask:
            draft = client.post("/api/reply-drafts", json={"kind": "objection", "file_id": tribe}).json()
            path = f"/api/reply-drafts/{draft['id']}/write"
            assert client.post(path, json={"notes": NOTES}).status_code == 409
            ask.assert_not_called()

    def test_nobody_else_can_let_it_write(self, client, db_session, tribe) -> None:
        with signed_in(client, "anna"):
            path = _draft(client, tribe)
        with patch("app.utils.reply_ai.ask_model") as ask:
            for user in ("ben", "zoe"):
                with signed_in(client, user):
                    assert client.post(f"{path}/write", json={"notes": NOTES}).status_code == 404
            ask.assert_not_called()

    def test_in_the_browser(self, client, db_session, tribe) -> None:
        with signed_in(client, "anna"), live_app(client) as address, launch_browser() as browser:
            path = _draft(client, tribe).removeprefix("/api")
            page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
            page.goto(address + path)
            with patch("app.utils.reply_ai.ask_model", side_effect=RuntimeError):
                page.locator('[data-open="write"]').click()
                page.locator('#write [name="notes"]').fill(NOTES)
                page.locator('#write button[type="submit"]').click()
                page.get_by_text("did not return a usable text").wait_for()
            with patch("app.utils.reply_ai.ask_model", return_value=(ANSWER, "m")):
                page.locator('#write button[type="submit"]').click()
                page.locator(".sheet").get_by_text("in Raten zu 50 Euro").wait_for()
            assert page.locator("[data-file-draft]").is_enabled()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path="/tmp/reply-ai.png", full_page=True)
            db_session.expire_all()
            assert json.loads(db_session.query(LetterDraft).one().content)["by_ai"] is True
