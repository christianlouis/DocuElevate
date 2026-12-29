"""Bold, slanted, lists and tables in own letters (#2062): in the PDF, on the page and in the filed text."""

import io
import json

import pytest
from pypdf import PdfReader

from app.config import settings
from app.models import FileRecord, LetterDraft
from app.services.letter_text import blocks, plain, runs
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in
from tests.test_letter_enclosures import HOME, TO, _words

BODY = """Guten Tag,

bitte **beachten** Sie *diese* Punkte:
- der **Schlüssel**
- die [Anzahl fehlt] Zähler

1. ablesen
2. melden

| Zähler | Stand |
|---|---|
| Wasser | 12 |
| Strom | **340** |

Danke."""


def _kinds(body: str) -> list[str]:
    return [one["kind"] for one in blocks(body)]


class TestText:
    def test_every_block_is_found(self) -> None:
        found = blocks(BODY)
        assert [one["kind"] for one in found] == ["text", "text", "bullets", "numbers", "table", "text"]
        assert found[1]["lines"][0][1:4] == [("beachten", False, "b"), (" Sie ", False, ""), ("diese", False, "i")]
        assert found[2]["items"][1] == [("die ", False, ""), ("Anzahl fehlt", True, ""), (" Zähler", False, "")]
        assert found[3]["start"] == 1 and len(found[3]["items"]) == 2
        assert [cell[0][0] for cell in found[4]["head"]] == ["Zähler", "Stand"] and len(found[4]["rows"]) == 2

    @pytest.mark.parametrize(
        "line", ["5 * 3 * 2 = 30", "a*b*c", "** leer **", "Tel. 0221 - 123", "**", "Preis 3,00*", "2**3**4", "-5 Grad"]
    )
    def test_signs_without_a_meaning_stay(self, line: str) -> None:
        assert blocks(line) == [{"kind": "text", "lines": [[(line, False, "")]]}] and plain(line) == line

    def test_a_date_starts_no_list(self) -> None:
        assert _kinds("1. Januar 2027 ist der letzte Tag.") == ["text"]
        assert _kinds("3. Mai\n7. Juni") == ["text"]
        assert [one["start"] for one in blocks("1. a\n2. b\n\n4. c\n5. d")] == [1, 4]

    def test_one_line_with_bars_is_no_table(self) -> None:
        assert _kinds("| so |") == ["text"]
        assert blocks("| a | b |\n| c |")[0]["rows"] == [[[("c", False, "")], []]]

    def test_bold_and_slanted_together(self) -> None:
        assert runs("**ganz *sehr* wichtig**") == [
            ("ganz ", False, "b"),
            ("sehr", False, "bi"),
            (" wichtig", False, "b"),
        ]

    def test_plain_text_has_no_signs(self) -> None:
        text = plain(BODY)
        assert "*" not in text and "|" not in text and "---" not in text
        assert "- der Schlüssel" in text and "1. ablesen" in text and "Strom, 340" in text

    def test_texts_from_before_stay_as_they_were(self) -> None:
        assert {one["kind"] for one in blocks(BODY, marks=False)} == {"text"} and plain(BODY, marks=False) == BODY


@pytest.fixture
def person(client, db_session, monkeypatch, tmp_path):
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "workdir": str(tmp_path),
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr("app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf.delay", lambda *_, **__: None)
    make_tribe(db_session, "sonntag", {"anna": "Anna"}, admin="anna")


def _letter(client, body: str = BODY) -> str:
    path = f"/api/reply-drafts/{client.post('/api/reply-drafts', json={'kind': 'letter'}).json()['id']}"
    values = {"sender": HOME, "recipient": TO, "subject": "Zähler", "body": body}
    assert client.patch(path, json=values).status_code == 200
    return path


@pytest.mark.integration
def test_blocks_in_the_pdf_and_in_the_filed_text(client, db_session, person) -> None:
    with signed_in(client, "anna"):
        path = _letter(client)
        assert client.get(path).json()["gaps"] == ["text"]
        client.patch(path, json={"body": BODY.replace("[Anzahl fehlt]", "zwei") + "\n\n<b>x</b> #let y = 1"})
        text = _words(PdfReader(io.BytesIO(client.get(f"{path}/pdf").content)).pages[0])
        for part in ("beachtenSiediesePunkte", "derSchlüssel", "1.ablesen2.melden", "Wasser", "340", "<b>x</b>#lety=1"):
            assert part in text
        assert "**" not in text and "|" not in text
        page = client.get(path.removeprefix("/api")).text
        assert "&lt;b&gt;x&lt;/b&gt;" in page
        record = db_session.get(FileRecord, client.post(f"{path}/file").json()["file_id"])
    assert "Strom, 340" in record.ocr_text and "**" not in record.ocr_text


@pytest.mark.integration
def test_an_old_draft_opens_unchanged(client, db_session, person) -> None:
    with signed_in(client, "anna"):
        path = _letter(client)
        draft = db_session.query(LetterDraft).one()
        content = json.loads(draft.content)
        del content["marks"]
        draft.content = json.dumps(content)
        db_session.commit()
        assert "**beachten**" in _words(PdfReader(io.BytesIO(client.get(f"{path}/pdf").content)).pages[0])
        client.patch(path, json={"body": BODY, "closing": "Gruß"})  # the page saves all of its fields
        assert "**beachten**" in _words(PdfReader(io.BytesIO(client.get(f"{path}/pdf").content)).pages[0])
        client.patch(path, json={"body": BODY + " Neu."})
        assert "**" not in _words(PdfReader(io.BytesIO(client.get(f"{path}/pdf").content)).pages[0])


@pytest.mark.integration
def test_buttons_keys_and_pasting_in_the_browser(client, db_session, tmp_path, person) -> None:
    paste = """html => {
      const data = new DataTransfer(); data.setData('text/html', html); data.setData('text/plain', 'plain');
      const area = document.querySelector('textarea[name=body]');
      return area.dispatchEvent(new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }));
    }"""
    with signed_in(client, "anna"), live_app(client) as address, launch_browser() as browser:
        path = _letter(client, "Guten Tag,")
        page = browser.new_page(viewport={"width": 390, "height": 900})
        asked: list[str] = []
        page.on("request", lambda request: asked.append(request.url))
        page.goto(f"{address}{path.removeprefix('/api')}")
        area = page.locator("textarea[name=body]")

        def fresh(text: str = "", select: bool = False) -> None:
            area.fill(text)
            area.focus()
            page.keyboard.press("Control+a" if select else "Control+End")

        fresh("wichtig", select=True)
        page.keyboard.press("Control+b")
        assert area.input_value() == "**wichtig**"
        page.keyboard.press("Control+i")
        assert area.input_value() == "***wichtig***"
        page.keyboard.press("Control+i")
        page.keyboard.press("Control+b")
        assert area.input_value() == "wichtig"
        fresh("eins\nzwei", select=True)
        page.click("[data-text-do=numbers]")
        assert area.input_value() == "1. eins\n2. zwei"
        page.keyboard.press("Enter")
        page.keyboard.type("drei")
        page.keyboard.press("Enter")
        page.keyboard.press("Enter")
        page.keyboard.type("Ende")
        assert area.input_value() == "1. eins\n2. zwei\n3. drei\nEnde"
        fresh("1. Januar")
        page.keyboard.press("Enter")
        assert area.input_value() == "1. Januar\n"
        fresh("Hallo")
        page.click("[data-text-do=table]")
        assert area.input_value().startswith("Hallo\n\n| What | Amount |\n|")
        fresh()
        assert not page.evaluate(
            paste,
            "<style>p{}</style><h2>Titel</h2><p onclick='x()'>Ein <b>fettes</b> <a href='http://x'>Wort</a><script>alert(1)</script></p>"
            "<ul><li>a<li>b</ul><ol><li>c</ol><table><tr><th>K</th><th>W</th></tr><tr><td>1</td><td>2</td></tr></table>"
            "<img src='/pasted.png' onerror='window.ran = 1'><svg onload='window.ran = 1'></svg>",
        )
        want = "**Titel**\n\nEin **fettes** Wort\n\n- a\n- b\n\n1. c\n\n| K | W |\n| 1 | 2 |"
        assert area.input_value() == want
        page.wait_for_timeout(200)
        assert page.evaluate("window.ran") is None  # nothing in what was pasted runs or is loaded
        assert not any("/pasted.png" in address for address in asked)
        fresh()
        assert page.evaluate(paste, "<p>nur <span>Text</span></p>")  # left to the browser, which takes the plain text
        area.fill(BODY)
        page.wait_for_timeout(900)
        page.wait_for_load_state("networkidle")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.set_viewport_size({"width": 1280, "height": 900})
        page.screenshot(path=str(tmp_path / "text.png"), full_page=True)
    assert json.loads(db_session.query(LetterDraft).populate_existing().one().content)["body"] == BODY
