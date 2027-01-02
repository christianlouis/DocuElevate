"""The documents that a letter asks for (#1944): read after a click, searched in the own archive, enclosed by the person."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from pypdf import PdfWriter

from app.config import settings
from app.models import FileRecord, LetterDraft
from app.utils import asked_documents
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

LETTER = (
    "Jobcenter Musterstadt\nKarla Beispiel\nLindenweg 4\n50667 Köln\nBitte reichen Sie die folgenden Unterlagen ein:\n"
    "- Ihre Meldebescheinigung\n- den Steuerbescheid für das\nJahr 2024"
)
ASKED = [
    {"name": "Meldebescheinigung", "quote": "Ihre Meldebescheinigung", "names": ["Anmeldebestätigung"], "year": None},
    {"name": "Steuerbescheid", "quote": "den Steuerbescheid für das Jahr 2024", "names": [], "year": 2024},
]
ANSWER = json.dumps({"documents": ASKED})


@pytest.mark.unit
class TestParse:
    def test_two_requests_give_two_entries(self) -> None:
        first, second = asked_documents.parse(f"```json\n{ANSWER}\n```", LETTER)
        assert first["names"] == ["Meldebescheinigung", "Anmeldebestätigung"] and second["year"] == 2024

    @pytest.mark.parametrize(
        "row",
        [
            {"name": "Reisepass", "quote": "Ihren Reisepass"},  # not in the letter
            {"name": "Reisepass", "quote": ""},
            {"name": "", "quote": "Ihre Meldebescheinigung"},
            {"name": ["x"], "quote": "Ihre Meldebescheinigung"},
            "Reisepass",
        ],
    )
    def test_what_the_letter_does_not_say_is_dropped(self, row) -> None:
        assert asked_documents.parse(json.dumps({"documents": [row]}), LETTER) == []

    def test_an_invented_year_does_not_count(self) -> None:
        (one,) = asked_documents.parse(json.dumps({"documents": [{**ASKED[0], "year": 2023}]}), LETTER)
        assert one["year"] is None

    @pytest.mark.parametrize("answer", [None, "", "no list", "[]", '{"documents": "x"}'])
    def test_an_answer_without_a_list_is_not_usable(self, answer) -> None:
        assert asked_documents.parse(answer, LETTER) is None


@pytest.fixture
def letter(client, db_session, monkeypatch, tmp_path) -> int:
    """Anna and Ben share a Tribe, Zoe has another one. The switch is on."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "workdir": str(tmp_path),
        "reply_ai_enabled": True,
        "enable_search": False,
    }.items():
        monkeypatch.setattr(settings, name, value)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")
    details = {"title": "Aufforderung", "absender": "Jobcenter Musterstadt", "date": "2026-12-03"}
    return make_letter(db_session, "anna", "Aufforderung", "sonntag", ai_metadata=json.dumps(details), ocr_text=LETTER)


def _document(db, folder: Path, title: str, owner: str = "anna", day: str = "2025-05-01", pdf=True, **fields) -> int:
    path = folder / f"{len(list(folder.iterdir()))}.pdf"
    writer = PdfWriter()
    writer.add_blank_page(595, 842)
    if pdf:
        writer.write(path)
    details = json.dumps({"title": title, "absender": "Stadt Köln", "date": day})
    tribe = "other" if owner == "zoe" else "sonntag"
    fields = {"ai_metadata": details, "processed_file_path": str(path), "mime_type": "application/pdf", **fields}
    return make_letter(db, owner, title, tribe, **fields)


def _draft(client, letter: int) -> str:
    return (
        f"/api/reply-drafts/{client.post('/api/reply-drafts', json={'kind': 'reply', 'file_id': letter}).json()['id']}"
    )


def _read(client, path: str, answer: str = ANSWER):
    with patch("app.utils.asked_documents.ask_model", return_value=(answer, "m")) as ask:
        return client.post(f"{path}/asked"), ask


def _found(draft: dict) -> list[list[tuple[int, str]]]:
    return [[(hit["file_id"], hit["match"]) for hit in one["found"]] for one in draft["asked"]]


def _page(client, path: str) -> str:
    html = " ".join(client.get(path.removeprefix("/api")).text.split())
    return html[html.index('class="asked"') : html.index('id="reply-enclosures"')]


@pytest.mark.integration
class TestChecklist:
    def test_two_rows_one_found_and_one_missing(self, client, db_session, tmp_path, letter) -> None:
        proof = _document(db_session, tmp_path, "Meldebescheinigung Köln")
        with signed_in(client, "anna"):
            path = _draft(client, letter)
            assert "Find the documents" in _page(client, path)
            answer, ask = _read(client, path)
            assert answer.status_code == 200, answer.text
            sent = json.dumps(ask.call_args.args[1], ensure_ascii=False)
            assert "den Steuerbescheid" in sent and "Lindenweg" in sent  # no address of hers is known yet
            assert _found(answer.json()) == [[(proof, "strong")], []]
            page = _page(client, path)
            assert page.count("data-asked-row") == 2 and page.count("Not found.") == 1
            assert f'value="{proof}" checked' in page and "Stadt Köln" in page
            # Nothing is enclosed before the person says so.
            assert not answer.json().get("enclosures")
            client.patch(path, json={"enclosures": [{"file_id": proof}]})
            assert "is enclosed" in _page(client, path)

    def test_a_weak_match_and_several_strong_ones_are_not_ticked(self, client, db_session, tmp_path, letter) -> None:
        old = _document(db_session, tmp_path, "Steuerbescheid alt", day="2020-02-01")
        text = _document(db_session, tmp_path, "Brief der Stadt", ocr_text="Ihre Meldebescheinigung kommt bald")
        with signed_in(client, "anna"):
            path = _draft(client, letter)
            assert _found(_read(client, path)[0].json()) == [[(text, "weak")], [(old, "weak")]]
            assert "checked" not in _page(client, path)
            for number in range(4):
                _document(db_session, tmp_path, f"Meldebescheinigung {number}")
            assert len(_found(client.post(f"{path}/asked?again=true").json())[0]) == 3
            assert "checked" not in _page(client, path)

    def test_documents_of_others_never_appear(self, client, db_session, tmp_path, letter) -> None:
        for owner, private in (("ben", True), ("ben", False), ("zoe", True)):
            _document(db_session, tmp_path, f"Meldebescheinigung {owner} {private}", owner, is_private=private)
        with signed_in(client, "anna"):
            path = _draft(client, letter)
            # Not even when the index names them.
            every = [int(row.id) for row in db_session.query(FileRecord.id)]
            settings.enable_search = True  # the fixture puts it back
            with patch("app.utils.asked_documents.fulltext_match_ids", return_value=every):
                found = _found(_read(client, path)[0].json())
            assert found == [[], []] and "ben" not in _page(client, path)
        with signed_in(client, "ben"):
            assert client.post(f"{path}/asked").status_code == 404

    def test_what_is_given_away_or_deleted_later_disappears(self, client, db_session, tmp_path, letter) -> None:
        proof = _document(db_session, tmp_path, "Meldebescheinigung")
        with signed_in(client, "anna"):
            path = _draft(client, letter)
            _read(client, path)
            db_session.query(FileRecord).filter_by(id=proof).update({"owner_id": "ben"})
            db_session.commit()
            assert _page(client, path).count("Not found.") == 2

    def test_a_document_without_a_pdf_cannot_be_ticked(self, client, db_session, tmp_path, letter) -> None:
        _document(db_session, tmp_path, "Meldebescheinigung", pdf=False)
        with signed_in(client, "anna"):
            path = _draft(client, letter)
            _read(client, path)
            page = _page(client, path)
            assert "has no PDF to print" in page and "disabled" in page and "checked" not in page

    def test_ai_runs_only_where_it_may_and_the_second_search_needs_none(self, client, db_session, letter) -> None:
        with signed_in(client, "anna"):
            path = _draft(client, letter)
            with patch("app.utils.asked_documents.ask_model", side_effect=RuntimeError("secret")) as ask:
                failed = client.post(f"{path}/asked")
                assert failed.status_code == 409 and "secret" not in failed.text
                assert "asked" not in client.get(path).json()
                settings.reply_ai_enabled = False
                assert client.post(f"{path}/asked").status_code == 409
                assert ask.call_count == 1
                settings.reply_ai_enabled = True
            _read(client, path)
            settings.reply_ai_enabled = False
            with patch("app.utils.asked_documents.ask_model", side_effect=AssertionError("no AI")):
                assert client.post(f"{path}/asked?again=true").status_code == 200
            objection = client.post("/api/reply-drafts", json={"kind": "objection", "file_id": letter}).json()["id"]
            assert client.post(f"/api/reply-drafts/{objection}/asked").status_code == 409

    def test_a_letter_that_asks_for_nothing(self, client, db_session, letter) -> None:
        with signed_in(client, "anna"):
            path = _draft(client, letter)
            assert _read(client, path, '{"documents": []}')[0].json()["asked"] == []
            assert "found no document" in _page(client, path)

    def test_in_the_browser(self, client, db_session, tmp_path, letter) -> None:
        proof = _document(db_session, tmp_path, "Meldebescheinigung Köln")
        with signed_in(client, "anna"), live_app(client) as address, launch_browser() as browser:
            path = _draft(client, letter)
            page = browser.new_page(viewport={"width": 390, "height": 900})
            page.goto(f"{address}{path.removeprefix('/api')}")
            with patch("app.utils.asked_documents.ask_model", return_value=(ANSWER, "m")):
                page.click("[data-asked-read]")
                page.wait_for_selector("[data-asked-row]")
            if os.environ.get("SHOT"):
                page.locator("[data-asked]").screenshot(path=os.environ["SHOT"])
            page.click("[data-asked-take]")
            page.wait_for_selector(f"[data-enclosure='{proof}']")
            page.get_by_text("is enclosed").wait_for()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            db_session.expire_all()
            assert json.loads(db_session.query(LetterDraft).one().content)["enclosures"][0]["file_id"] == proof
