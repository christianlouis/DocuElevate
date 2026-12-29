"""A letter about anything from a few notes, and own texts to write it again (#2064)."""

import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.config import settings
from app.models import LetterText, UserProfile
from app.services.reply_letter import GREETING
from app.utils import reply_ai
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in

NOTES = "Umzug am 01.03.2027, Schlussrechnung an neue Adresse"
ANSWER = "Subject: Umzug zum 01.03.2027\n\nich ziehe am 01.03.2027 um und zahle 80 Euro an [IBAN fehlt].\n\nMit freundlichen Grüßen\nKarla"


@pytest.fixture
def people(client, db_session, monkeypatch, tmp_path):
    """Anna and Ben share a Tribe. The switch is on."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "workdir": str(tmp_path),
        "reply_ai_enabled": True,
    }.items():
        monkeypatch.setattr(settings, name, value)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")


def _letter(client, **values) -> tuple[int, str]:
    draft = client.post("/api/reply-drafts", json={"kind": "letter"}).json()["id"]
    path = f"/api/reply-drafts/{draft}"
    client.patch(path, json={"recipient": {"name": "Stadtwerke Muster", "street": "Weg 1", "zip": "50667", "city": "Köln"}, **values})  # fmt: skip
    return draft, path


@pytest.mark.integration
class TestNotes:
    def test_notes_become_a_letter(self, client, people) -> None:
        with signed_in(client, "anna"), patch("app.utils.reply_ai.ask_model", return_value=(ANSWER, "m")) as ask:
            _, path = _letter(client)
            letter = client.post(f"{path}/write", json={"notes": NOTES, "tone": "firm"}).json()
            about, messages, _ = ask.call_args.args
            sent = json.dumps(messages, ensure_ascii=False)
            assert NOTES in sent and "firm and clear" in sent and "Stadtwerke" not in sent and about.owner_id == "anna"
            assert letter["subject"] == "Umzug zum 01.03.2027"
            assert (
                letter["body"]
                == f"{GREETING}\n\nich ziehe am 01.03.2027 um und zahle 80 Euro an [IBAN fehlt].\n".strip()
            )
            # What the notes do not say is marked, what is missing keeps the letter from being filed.
            assert letter["check"] == ["80"] and "text" in letter["gaps"]
            assert "not in your notes" in client.get(path.removeprefix("/api")).text
            assert client.post(f"{path}/file").status_code == 409
            back = client.patch(path, json={"undo": True}).json()
            assert (back["subject"], back["body"]) == ("", GREETING)
            assert client.patch(path, json={"undo": True}).json()["subject"] == "Umzug zum 01.03.2027"

    def test_what_the_person_wrote_stays(self, client, people) -> None:
        with signed_in(client, "anna"), patch("app.utils.reply_ai.ask_model", return_value=(ANSWER, "m")):
            _, path = _letter(client, subject="Mein Umzug", body="Liebe Frau Muster,\n\nalt", closing="Viele Grüße")
            letter = client.post(f"{path}/write", json={"notes": NOTES}).json()
            assert letter["subject"] == "Mein Umzug" and letter["closing"] == "Viele Grüße"
            assert letter["body"].startswith("Liebe Frau Muster,\n\nich ziehe")

    def test_in_english_and_back(self, client, people) -> None:
        english = "Subject: Move\n\nDear Sir or Madam,\n\nI am moving.\n\nYours faithfully\nKarla"
        with signed_in(client, "anna"), patch("app.utils.reply_ai.ask_model", return_value=(english, "m")) as ask:
            _, path = _letter(client)
            letter = client.post(f"{path}/write", json={"notes": "moving", "language": "en"}).json()
            assert letter["body"] == "Dear Sir or Madam,\n\nI am moving." and letter["closing"] == "Yours faithfully"
            ask.return_value = (ANSWER, "m")
            letter = client.post(f"{path}/write", json={"notes": NOTES}).json()
            assert letter["body"].startswith(GREETING) and letter["closing"] == "Mit freundlichen Grüßen"

    def test_ai_off(self, client, db_session, people, monkeypatch) -> None:
        with signed_in(client, "anna"), patch("app.utils.reply_ai.ask_model") as ask:
            _, path = _letter(client)
            page = path.removeprefix("/api")
            assert 'data-open="write"' in client.get(page).text
            db_session.query(UserProfile).filter_by(user_id="anna").delete()
            db_session.add(UserProfile(user_id="anna", ai_processing_enabled=False))
            db_session.commit()
            assert 'data-open="write"' not in client.get(page).text
            assert client.post(f"{path}/write", json={"notes": NOTES}).status_code == 409
            db_session.query(UserProfile).filter_by(user_id="anna").update({"ai_processing_enabled": True})
            db_session.commit()
            monkeypatch.setattr(settings, "reply_ai_enabled", False)
            assert 'data-open="write"' not in client.get(page).text
            assert client.post(f"{path}/write", json={"notes": NOTES}).status_code == 409
            ask.assert_not_called()

    def test_an_unusable_answer_changes_nothing(self, client, people) -> None:
        with signed_in(client, "anna"):
            _, path = _letter(client)
            before = client.get(path).json()
            for answer in ("", "Subject: Nur ein Betreff"):
                with patch("app.utils.reply_ai.ask_model", return_value=(answer, "m")):
                    assert client.post(f"{path}/write", json={"notes": NOTES}).status_code == 409
            assert client.get(path).json() == before

    @pytest.mark.parametrize(
        ("body", "greeting"),
        [("Liebe Oma,\n\nx", "Liebe Oma,"), ("Hallo!\nx", "Hallo!"), ("Hiermit kündige ich,\nx", ""), ("", "")],
    )
    def test_greeting(self, body: str, greeting: str) -> None:
        assert reply_ai.greeting_in(body) == greeting


@pytest.mark.integration
class TestTexts:
    def test_keep_and_use(self, client, people) -> None:
        with signed_in(client, "anna"):
            first, _ = _letter(client, subject="Zählerstand", body="Hallo,\n\nStand: **[Wert fehlt]**", closing="Gruß")
            kept = client.post("/api/letters/texts", json={"draft_id": first, "name": " Zähler "}).json()
            assert kept["name"] == "Zähler" and "recipient" not in kept
            again = client.post("/api/letters/texts", json={"draft_id": first, "name": "ZÄHLER"})
            assert again.status_code == 409 and "Choose another" in again.text
            _, path = _letter(client, subject="Alt", body="Alt")
            second = int(path.rsplit("/", 1)[1])
            used = client.post(f"/api/letters/texts/{kept['id']}/use", json={"draft_id": second}).json()
            assert (used["subject"], used["closing"], used["recipient"]["name"]) == ("Zählerstand", "Gruß", "Stadtwerke Muster")  # fmt: skip
            # Its gap has to be filled before it can be filed.
            assert "text" in used["gaps"] and client.post(f"{path}/file").status_code == 409
            assert client.patch(path, json={"body": "Hallo,\n\nStand: 4711"}).json()["gaps"].count("text") == 0
            assert client.delete(f"/api/letters/texts/{kept['id']}").status_code == 204
            assert client.get("/api/letters/texts").json() == []

    def test_only_the_own_ones(self, client, db_session, people) -> None:
        with signed_in(client, "anna"):
            draft, _ = _letter(client, body="Hallo,\n\ngeheim")
            text = client.post("/api/letters/texts", json={"draft_id": draft, "name": "A"}).json()["id"]
        with signed_in(client, "ben"):
            mine, path = _letter(client)
            assert client.get("/api/letters/texts").json() == []
            assert client.post("/api/letters/texts", json={"draft_id": draft, "name": "B"}).status_code == 404
            assert client.post(f"/api/letters/texts/{text}/use", json={"draft_id": mine}).status_code == 404
            assert client.delete(f"/api/letters/texts/{text}").status_code == 404
            assert "geheim" not in client.get(path).text
        assert db_session.query(LetterText).count() == 1

    def test_too_many(self, client, people) -> None:
        with signed_in(client, "anna"), patch("app.services.letter_texts.MOST", 1):
            draft, _ = _letter(client)
            answers = [client.post("/api/letters/texts", json={"draft_id": draft, "name": name}) for name in "AB"]
            assert [one.status_code for one in answers] == [201, 409]

    def test_in_the_browser(self, client, people) -> None:
        with signed_in(client, "anna"), live_app(client) as address, launch_browser() as browser:
            _, path = _letter(client)
            page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
            problems: list[str] = []
            page.on("pageerror", lambda error: problems.append(str(error)))
            page.goto(address + path.removeprefix("/api"))
            with patch("app.utils.reply_ai.ask_model", return_value=(ANSWER, "m")):
                page.locator('[data-open="write"]').click()
                page.locator('#write [name="notes"]').fill(NOTES)
                page.locator('#write button[type="submit"]').click()
                page.get_by_text("not in your notes").wait_for()
            subject, body = page.locator('[name="subject"]'), page.locator('[name="body"]')
            assert subject.input_value() == "Umzug zum 01.03.2027" and "[IBAN fehlt]" in body.input_value()
            page.screenshot(path="/tmp/letter-notes.png", full_page=True)
            body.fill("Hallo,\n\nStand Wert")
            body.evaluate("area => area.setSelectionRange(14, 18)")
            page.locator('[data-text-do="gap"]').click()
            assert body.input_value() == "Hallo,\n\nStand [Wert fehlt]"
            page.locator('[data-open="texts"]').click()
            page.screenshot(path="/tmp/letter-texts.png")
            page.locator('#texts [name="name"]').fill("Zähler")
            with page.expect_navigation():
                page.locator("#texts form button").click()
            body.fill("anders")
            page.locator('[data-open="texts"]').click()
            with page.expect_navigation():
                page.locator("[data-text-use]").click()
            assert body.input_value() == "Hallo,\n\nStand [Wert fehlt]"
            with page.expect_navigation():
                page.get_by_role("button", name="Bring back").click()
            assert body.input_value() == "anders"
            page.locator('[data-open="texts"]').click()
            page.locator("[data-text-remove]").click()
            page.get_by_text("Really remove?").click()
            page.locator(".own-text").wait_for(state="detached")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth") and problems == []


def test_migration_up_and_down() -> None:
    path = Path(__file__).parents[1] / "migrations" / "versions" / "191_letter_texts.py"
    spec = importlib.util.spec_from_file_location("migration_191", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        module.upgrade()
        module.upgrade()
        columns = {column["name"] for column in sa.inspect(connection).get_columns("letter_texts")}
        assert columns == {column.name for column in LetterText.__table__.columns}
        module.downgrade()
        module.downgrade()
        assert sa.inspect(connection).get_table_names() == []
    engine.dispose()
