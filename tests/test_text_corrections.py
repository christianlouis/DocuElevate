"""Correct the recognized text of a scan line by line (#2088)."""

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pikepdf
import pytest
from fpdf import FPDF
from fpdf.enums import TextMode
from PIL import Image, ImageDraw, ImageFont
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import DocumentVersion, FileProcessingStep, FileRecord, FileShare
from app.tasks import correct_text as task
from app.utils import text_corrections, text_doubts
from app.utils.page_turns import PageEdit, PageEdits
from app.utils.scan_archive_writer import Word
from app.utils.text_corrections import (
    Correction,
    TextCorrectionError,
    TextPage,
    add_corrections,
    apply_corrections,
    check_text,
    correct_page,
    correct_text,
    line_text,
    read_page,
    settle,
    stored_corrections,
    to_json,
)
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in
from tests.pdf_reading import HAS_POPPLER, bbox_layout, picture_of, text_of


@pytest.fixture(autouse=True)
def _reads_pdfs(monkeypatch):
    if not HAS_POPPLER:
        stand_in = SimpleNamespace(run=bbox_layout, SubprocessError=subprocess.SubprocessError)
        monkeypatch.setattr(text_corrections, "subprocess", stand_in)


ROWS = ["Stadtwerke Beispiel GmbH", "Rechnung Nr. 4711", "Betrag 8.40 EUR", "faellig am 3. Mai 2026"]
WRONG, RIGHT = "Betrag 8.40 EUR", "Betrag 3.40 EUR"
BOX = (0.1, 0.2, 0.4, 0.22)


def scan(path: Path, turned: int = 0, moved: int = 0, visible: bool = False) -> str:
    """Write an invented scan: a picture of text with the text the OCR read as an invisible layer on it."""
    image = Image.new("RGB", (1240, 1754), "white")
    draw = ImageDraw.Draw(image)
    for row, text in enumerate(ROWS):
        draw.text((120, 200 + row * 90), text.replace("8.40", "3.40"), font=ImageFont.load_default(32), fill="black")
    picture = path.with_suffix(".png")
    image.save(picture)
    pdf = FPDF(unit="pt", format=(595.2, 841.92))
    pdf.add_page()
    pdf.image(picture, 0, 0, 595.2, 841.92)
    pdf.text_mode = TextMode.FILL if visible else TextMode.INVISIBLE
    pdf.set_font("Helvetica", size=16)
    for row, text in enumerate(ROWS):
        pdf.text(57.6, (230 + row * 90) * 0.48, text)
    pdf.output(str(path))
    if turned or moved:
        # Lie on the side in the file, and look upright through /Rotate and a shifted page, as scanners write it.
        w, h = 595.2, 841.92
        matrix = {0: (1, 0, 0, 1, 0, 0), 90: (0, 1, -1, 0, h, 0), 180: (-1, 0, 0, -1, w, h), 270: (0, -1, 1, 0, 0, w)}
        a, b, c, d, e, f = matrix[turned]
        width, height = (h, w) if turned in (90, 270) else (w, h)
        with pikepdf.open(path, allow_overwriting_input=True) as done:
            page = done.pages[0]
            page.contents_add(f"q {a} {b} {c} {d} {e + moved} {f + moved} cm".encode(), prepend=True)
            page.contents_add(b"Q")
            page.mediabox = [moved, moved, width + moved, height + moved]
            page.rotate(turned, relative=False)
            done.save()
    return str(path)


def word_at(page: TextPage, text: str) -> Word:
    return next(word for line in page.lines for word in line if word.text == text)


def correction_of(path: str, old: str = WRONG, new: str = RIGHT) -> Correction:
    page = read_page(path, 1)
    return Correction(1, page.box(next(line for line in page.lines if line_text(line) == old)), old, new)


@pytest.mark.parametrize(("turned", "moved"), [(0, 0), (0, 30), (90, 0), (180, 0), (270, 20)])
def test_the_number_stands_at_the_same_place_and_the_picture_stays(tmp_path, turned, moved):
    path = scan(tmp_path / "a.pdf", turned, moved)
    before, picture = read_page(path, 1), picture_of(path)
    text, lost = apply_corrections(path, "\n".join(ROWS), [correction_of(path)], None)
    assert (text, lost) == ("\n".join(ROWS).replace("8.40", "3.40"), [])
    after = read_page(path, 1)
    assert [line_text(line) for line in after.lines] == [ROWS[0], ROWS[1], RIGHT, ROWS[3]]
    old, new = word_at(before, "8.40"), word_at(after, "3.40")
    for side in ("left", "top", "right", "bottom"):
        assert (
            abs(getattr(old, side) - getattr(new, side)) <= 18
        )  # a millimetre and a half at 300 dpi; PDFium measures a little wider than Poppler
    assert "3.40" in text_of(path) and "8.40" not in text_of(path)
    assert picture_of(path) == picture


@pytest.mark.parametrize("way", [1, -1])
def test_text_that_stands_on_its_side_keeps_its_place(tmp_path, way):
    """A note in the margin, or a page that nobody has turned yet."""
    path = scan(tmp_path / "a.pdf")
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].rotate(90 * way, relative=False)
        pdf.save()
    before = read_page(path, 1)
    assert apply_corrections(path, WRONG, [correction_of(path)], None) == (RIGHT, [])
    after = read_page(path, 1)
    assert {line_text(line) for line in after.lines} == {ROWS[0], ROWS[1], RIGHT, ROWS[3]}
    for old, new in (("8.40", "3.40"), ("Rechnung", "Rechnung"), ("2026", "2026")):
        for side in ("left", "top", "right", "bottom"):
            assert abs(getattr(word_at(before, old), side) - getattr(word_at(after, new), side)) <= 25


def test_text_of_the_document_itself_is_left_alone(tmp_path):
    path = scan(tmp_path / "a.pdf", visible=True)
    assert read_page(path, 1).can_correct is False
    before = Path(path).read_bytes()
    correction = Correction(1, BOX, WRONG, RIGHT)
    assert apply_corrections(path, WRONG, [correction], None) == (WRONG, [correction])
    assert Path(path).read_bytes() == before


def test_a_line_that_is_not_found_is_lost_and_never_guessed(tmp_path):
    path = scan(tmp_path / "a.pdf")
    correction = Correction(1, correction_of(path).box, "Betrag 9.99 EUR", RIGHT)
    assert apply_corrections(path, "x", [correction], None) == ("x", [correction])
    assert "8.40" in text_of(path)


def test_words_are_found_when_the_line_is_broken_elsewhere():
    """Readers may split a line once its page was written again; the next run brings the whole line back."""

    def line(text: str, left: int, top: int = 1000):
        words = []
        for word in text.split():
            words.append(Word(word, left, top, left + 20 * len(word), top + 40))
            left = words[-1].right + 15
        return tuple(words)

    whole = line("Miete Mai 8.40 EUR netto", 300)
    other = line("Miete Juni 8.40 EUR netto", 300, 2500)
    joined = TextPage(2480, 3508, (whole, other), True)
    pieces = TextPage(2480, 3508, (whole[:2], other, whole[2:]), True)
    # A correction made on a piece, put into the whole line of the next run.
    piece = Correction(1, pieces.box(whole[2:]), "8.40 EUR netto", "3.40 EUR netto")
    page, made, lost = correct_page(joined, [piece])
    assert ([line_text(row) for row in page.lines], made, lost) == (
        ["Miete Mai 3.40 EUR netto", "Miete Juni 8.40 EUR netto"],
        [piece],
        [],
    )
    # A correction made on the whole line, put into its pieces.
    both = Correction(1, joined.box(whole), "Miete Mai 8.40 EUR netto", "Miete Mai 3.40 EUR brutto")
    page, made, lost = correct_page(pieces, [both])
    assert [line_text(row) for row in page.lines] == ["Miete Mai 3.40 EUR brutto", "Miete Juni 8.40 EUR netto"]
    assert (made, lost) == ([both], [])
    # Done already: nothing to do and nothing lost. Elsewhere on the page: lost, never guessed.
    assert correct_page(page, [both])[1:] == ([], [])
    away = Correction(1, (0.6, 0.05, 0.8, 0.06), "8.40 EUR", "3.40 EUR")
    assert correct_page(joined, [away])[1:] == ([], [away])


def test_a_correction_waits_while_its_page_is_left_out(tmp_path):
    path = scan(tmp_path / "a.pdf")
    edits = PageEdits(2, (PageEdit(2),))
    assert apply_corrections(path, WRONG, [correction_of(path)], edits) == (WRONG, [])


def test_the_same_number_elsewhere_stays_right():
    text = "Abschlag 8.40 EUR im Januar\nBetrag 8.40 EUR"
    assert correct_text(text, [Correction(1, BOX, WRONG, RIGHT)]) == "Abschlag 8.40 EUR im Januar\nBetrag 3.40 EUR"


def test_correcting_twice_keeps_one_entry_and_what_the_pdf_says():
    first = add_corrections([], [Correction(1, BOX, "8.40", "5.40")])
    again = add_corrections(first, [Correction(1, BOX, "5.40", "3.40")])
    assert again == [Correction(1, BOX, "8.40", "3.40", present="8.40")]
    assert again[0].waiting.old == "8.40"
    written = settle(again, [])
    assert written == [Correction(1, BOX, "8.40", "3.40")]
    # Taking it back has to reach the PDF, too; after that nothing is left.
    back = add_corrections(written, [Correction(1, BOX, "3.40", "8.40")])
    assert (back[0].waiting.old, back[0].waiting.new) == ("3.40", "8.40")
    assert settle(back, []) == []
    assert settle(written, written)[0].lost is True


def test_stored_corrections_come_back_and_broken_ones_are_ignored():
    rows = [Correction(2, BOX, "a", "b", lost=True), Correction(1, BOX, "c", "d", present="c")]
    assert stored_corrections(FileRecord(text_corrections=to_json(rows))) == rows
    for raw in (None, "broken", "{}", '[{"page": 1}]'):
        assert stored_corrections(FileRecord(text_corrections=raw)) == []


def test_unusable_letters_are_refused():
    with pytest.raises(TextCorrectionError):
        check_text("a\x00b")


# --- the API ---------------------------------------------------------------------------------------------------------


def lines_page(*texts: str, can_correct: bool = True) -> TextPage:
    """A page as read_page returns it, without Poppler."""
    lines = []
    for row, text in enumerate(texts):
        top, left, words = 400 + row * 100, 200, []
        for word in text.split():
            words.append(Word(word, left, top, left + 20 * len(word), top + 40))
            left += 20 * len(word) + 15
        lines.append(tuple(words))
    return TextPage(2480, 3508, tuple(lines), can_correct)


@pytest.fixture
def people(client, db_session, tmp_path, monkeypatch):
    """Two Tribes, and a scan of anna."""
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe Sommer"}, admin="zoe")
    folder = tmp_path / "processed"
    folder.mkdir()
    path = scan(folder / "letter.pdf")
    original = tmp_path / "original.pdf"
    shutil.copy(path, original)
    file_id = make_letter(
        db_session,
        "anna",
        "Strom",
        "sonntag",
        original_file_path=str(original),
        processed_file_path=path,
        mime_type="application/pdf",
        ocr_text="\n".join(ROWS),
        ai_metadata=json.dumps({"title": "Strom"}),
    )
    read = MagicMock(return_value=lines_page(*ROWS))
    with (
        patch("app.api.document_text.read_page", read),
        patch("app.api.document_text.write_corrected_text.delay") as queue,
    ):
        yield SimpleNamespace(id=file_id, url=f"/api/files/{file_id}/text", queue=queue, read=read, path=path)


def change(client, people, text: str = RIGHT, old: str = WRONG, line: int = 2, **more) -> dict:
    state = client.get(people.url).json()["state"]
    return {"page": 1, "state": state, "lines": [{"line": line, "old": old, "text": text}], **more}


def test_lines_are_shown_and_saved(client, db_session, people):
    with signed_in(client, "anna"):
        overview = client.get(people.url).json()
        assert (overview["pages"], overview["lost"]) == (1, [])
        lines = client.get(f"{people.url}/pages/1").json()["lines"]
        assert [line["text"] for line in lines] == ROWS
        assert all(0 <= edge <= 1 for line in lines for edge in line["box"])
        # The place of the line may have moved by one; its text decides.
        answer = client.post(people.url, json=change(client, people, "  Betrag   3.40 EUR ", line=1))
        assert answer.status_code == 202
        # Shown at once, although the PDF is not written yet.
        assert client.get(f"{people.url}/pages/1").json()["lines"][2]["text"] == RIGHT
    people.queue.assert_called_once_with(people.id)
    db_session.expire_all()
    record = db_session.get(FileRecord, people.id)
    (stored,) = stored_corrections(record)
    assert (stored.page, stored.old, stored.new, stored.present) == (1, WRONG, RIGHT, WRONG)
    assert record.text_corrections_by == "anna"


def test_only_owner_and_editors_may_read_or_change_the_text(client, db_session, people):
    """A viewer of the same Tribe and a person of another Tribe learn nothing."""

    def calls():
        body = {"page": 1, "state": "x", "lines": []}
        yield client.get(people.url)
        yield client.get(f"{people.url}/pages/1")
        yield client.get(f"{people.url}/pages/1/doubts")
        yield client.post(f"{people.url}/pages/1/suggestions", json={})
        yield client.post(people.url, json=body)

    for person in ("ben", "zoe"):
        with signed_in(client, person):
            assert [answer.status_code for answer in calls()] == [404] * 5
    people.queue.assert_not_called()
    db_session.add(FileShare(file_id=people.id, owner_id="anna", shared_with_user_id="ben", role="editor"))
    db_session.commit()
    with signed_in(client, "ben"):
        assert client.post(people.url, json=change(client, people)).status_code == 202


def test_refusals(client, db_session, people):
    with signed_in(client, "anna", language="de"):
        body = change(client, people)
        assert client.post(people.url, json={**body, "state": "old"}).status_code == 409
        assert client.post(people.url, json=change(client, people, old="Betrag 1.00 EUR")).status_code == 409
        assert client.post(people.url, json=change(client, people, "a\x00b")).status_code == 422
        people.read.return_value = lines_page(*ROWS, can_correct=False)
        assert client.get(f"{people.url}/pages/1").json()["can_correct"] is False
        assert client.post(people.url, json=body).status_code == 409
        people.read.side_effect = TextCorrectionError("no_page")
        assert client.get(f"{people.url}/pages/9").status_code == 404
        db_session.add(FileProcessingStep(file_id=people.id, step_name="extract_text", status="in_progress"))
        db_session.commit()
        busy = client.get(people.url)
    assert busy.status_code == 409 and busy.json()["detail"].startswith("Das Dokument wird gerade verarbeitet")
    people.queue.assert_not_called()


def test_a_signed_pdf_is_never_changed(client, people):
    with patch("app.api.document_text.is_signed", return_value=True), signed_in(client, "anna"):
        assert client.get(people.url).status_code == 409


def test_nothing_is_stored_when_the_queue_is_down(client, db_session, people):
    people.queue.side_effect = ConnectionError
    with signed_in(client, "anna"):
        assert client.post(people.url, json=change(client, people)).status_code == 503
    db_session.expire_all()
    assert db_session.get(FileRecord, people.id).text_corrections is None


def test_a_lost_correction_is_shown_and_can_be_dropped(client, db_session, people):
    rows = [Correction(1, BOX, "alt", "neu", lost=True), Correction(1, (0.1, 0.8, 0.4, 0.82), "x", "y")]
    db_session.get(FileRecord, people.id).text_corrections = to_json(rows)
    db_session.commit()
    with signed_in(client, "anna"):
        overview = client.get(people.url).json()
        (lost,) = overview["lost"]
        assert (lost["page"], lost["old"], lost["new"]) == (1, "alt", "neu")
        body = {"page": 1, "state": overview["state"], "lines": [], "forget": [lost["id"]]}
        assert client.post(people.url, json=body).json()["status"] == "done"
    db_session.expire_all()
    assert stored_corrections(db_session.get(FileRecord, people.id)) == rows[1:]
    people.queue.assert_not_called()


# --- the AI and doubtful words ---------------------------------------------------------------------------------------


def test_no_text_goes_to_the_ai_when_it_is_off(client, people):
    with (
        patch("app.utils.text_doubts.is_ai_provider_configured", return_value=True),
        patch("app.utils.text_doubts.ai_enabled_for_file", return_value=False),
        patch("app.utils.text_doubts.ask_model") as ask,
        signed_in(client, "anna"),
    ):
        assert client.get(people.url).json()["ai"] is False
        assert client.post(f"{people.url}/pages/1/suggestions", json={}).status_code == 409
    ask.assert_not_called()


def test_suggestions_change_nothing(client, db_session, people):
    given = [
        {"line": 3, "text": RIGHT},
        {"line": 1, "text": ROWS[0]},
        {"line": 99, "text": "x"},
        {"line": "2", "text": "x"},
        {"line": 4, "text": "a\x00"},
        "broken",
    ]
    answer = f"Here: {json.dumps({'corrections': given})}"
    with (
        patch("app.utils.text_doubts.is_ai_provider_configured", return_value=True),
        patch("app.utils.text_doubts.ai_enabled_for_file", return_value=True),
        patch("app.utils.text_doubts.ask_model", return_value=(answer, "model")) as ask,
        signed_in(client, "anna"),
    ):
        url = f"{people.url}/pages/1/suggestions"
        assert client.post(url, json={}).json() == {"lines": [{"line": 2, "text": RIGHT}]}
        ask.return_value = ("no json", "model")
        assert client.post(url, json={}).json() == {"lines": []}
        ask.side_effect = RuntimeError
        assert client.post(url, json={}).status_code == 502
    db_session.expire_all()
    assert db_session.get(FileRecord, people.id).text_corrections is None


def test_doubtful_numbers_come_first():
    page = lines_page("Stadtwerke Beispiel", "Betrag 8.40 EUR")
    again = [(word, 95.0) for line in page.lines for word in line]
    again[1] = (again[1][0], 40.0)  # "Beispiel", not sure
    number = page.lines[1][1]
    again[3] = (Word("3.40", number.left + 2, number.top, number.right, number.bottom), 91.0)
    with patch("app.utils.text_doubts._read_again", return_value=again):
        found = text_doubts.doubts("x.pdf", 1, page)
    assert found == [
        {"line": 1, "word": 1, "read": "3.40", "number": True},
        {"line": 0, "word": 1, "read": None, "number": False},
    ]


def test_doubts_without_tesseract(client, people):
    with patch("app.utils.text_doubts.subprocess.run", side_effect=FileNotFoundError), signed_in(client, "anna"):
        assert client.get(f"{people.url}/pages/1/doubts").status_code == 503


# --- writing the PDF -------------------------------------------------------------------------------------------------


@pytest.fixture
def quiet(db_session):
    """The searches and the copies, without their services."""
    factory = sessionmaker(bind=db_session.get_bind(), autoflush=False)
    with (
        patch.object(task, "SessionLocal", factory),
        patch("app.utils.meilisearch_client.index_document") as index,
        patch("app.tasks.compute_embedding.compute_document_embedding.delay") as embed,
        patch.object(task.copies, "open_destinations", return_value=[7]),
        patch.object(task.replace_signed_copy, "delay") as copy,
        patch.object(task.archive_pdf, "enabled", return_value=False),
    ):
        yield SimpleNamespace(index=index, embed=embed, copy=copy)


def store(db_session, file_id: int, *corrections: Correction) -> None:
    record = db_session.get(FileRecord, file_id)
    record.text_corrections = to_json(add_corrections(stored_corrections(record), corrections))
    record.text_corrections_by = "anna"
    db_session.commit()


def test_the_filed_pdf_the_search_and_the_copies_get_the_right_text(db_session, people, quiet):
    record = db_session.get(FileRecord, people.id)
    original, picture = Path(record.original_file_path).read_bytes(), picture_of(people.path)
    store(db_session, people.id, correction_of(people.path))
    assert task.write_corrected_text(people.id) == "corrected"
    db_session.expire_all()
    record = db_session.get(FileRecord, people.id)
    filed = record.processed_file_path
    assert RIGHT in text_of(filed) and picture_of(filed) == picture
    assert record.ocr_text == "\n".join(ROWS).replace("8.40", "3.40")
    assert Path(record.original_file_path).read_bytes() == original
    assert RIGHT in quiet.index.call_args.args[1]
    quiet.embed.assert_called_once_with(people.id)
    quiet.copy.assert_called_once_with(people.id, 7)
    (stored,) = stored_corrections(record)
    assert stored.present is None and not stored.lost
    newest = db_session.query(DocumentVersion).filter_by(file_id=people.id).order_by(DocumentVersion.number.desc())
    assert '"text"' in newest.first().steps
    # Repeating it changes nothing.
    assert task.write_corrected_text(people.id) == "unchanged"


def test_a_new_run_keeps_the_correction(db_session, people, quiet):
    """A run reads the original again; the working copy gets the corrections before anything uses its text."""
    store(db_session, people.id, correction_of(people.path))
    work = Path(settings.workdir, "tmp")
    work.mkdir()
    shutil.copy(db_session.get(FileRecord, people.id).original_file_path, work / "run.pdf")
    assert RIGHT in task.apply_stored("run.pdf", "\n".join(ROWS), people.id, "task")
    assert RIGHT in text_of(str(work / "run.pdf"))
    # The next OCR reads the line differently: nothing is guessed, a person is asked.
    db_session.expire_all()
    record = db_session.get(FileRecord, people.id)
    (one,) = stored_corrections(record)
    record.text_corrections = to_json([Correction(1, one.box, "Betrog 8.4O EUR", RIGHT)])
    db_session.commit()
    shutil.copy(record.original_file_path, work / "run.pdf")
    assert task.apply_stored("run.pdf", "\n".join(ROWS), people.id, "task") == "\n".join(ROWS)
    db_session.expire_all()
    assert stored_corrections(db_session.get(FileRecord, people.id))[0].lost is True


def test_a_run_never_writes_outside_its_folder(db_session, people, quiet):
    store(db_session, people.id, Correction(1, BOX, WRONG, RIGHT))
    before = Path(people.path).read_bytes()
    assert task.apply_stored(people.path, WRONG, people.id, "task") == WRONG
    assert Path(people.path).read_bytes() == before


def test_a_faster_run_wins(db_session, people, quiet):
    store(db_session, people.id, correction_of(people.path))

    def run_in_between(path, *args):
        Path(people.path).write_bytes(Path(people.path).read_bytes() + b"\n")
        return apply_corrections(path, *args)

    with patch.object(task, "apply_corrections", side_effect=run_in_between):
        assert task.write_corrected_text(people.id) == "processed_again"
    db_session.expire_all()
    assert "8.40" in db_session.get(FileRecord, people.id).ocr_text
    quiet.copy.assert_not_called()


# --- the window ------------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


@pytest.mark.parametrize("place", ["next", "classic", "detail"])
def test_window_on_every_document_page(browser, client, db_session, people, place):
    path = f"/files/{people.id}" + ("/detail" if place == "detail" else "")

    def answer(route):
        request = route.request
        target = request.url.split("app.test", 1)[-1]
        if not target.startswith(people.url):
            return False
        options = {"json": request.post_data_json} if request.method == "POST" else {}
        result = client.request(request.method, target, **options)
        route.fulfill(status=result.status_code, body=result.content, content_type=result.headers["content-type"])
        return True

    doubt = [{"line": 2, "word": 1, "read": "3.40", "number": True}]
    with (
        patch("app.api.document_text.doubts", return_value=doubt),
        patch("app.api.document_text.ai_possible", return_value=True),
        patch("app.api.document_text.suggestions", return_value=[{"line": 3, "text": "fällig am 3. Mai 2026"}]),
        signed_in(client, "anna", interface="next" if place == "next" else "classic"),
    ):
        page = open_page(browser, client.get(path).text, answer, path)
        page.locator("[data-correct-text]").click()
        dialog = page.get_by_role("dialog", name="Correct the recognized text")
        save = dialog.get_by_role("button", name="Save")
        # A click on the line in the picture leads to its field, and the field marks the line.
        line = dialog.get_by_role("textbox", name="Line 3")
        dialog.locator("[data-text-marks] button").nth(2).dispatch_event("click")
        assert line.evaluate("field => field === document.activeElement")
        assert dialog.locator("[data-text-marks] .here").count() == 1
        dialog.get_by_role("button", name="8.40 could also be 3.40").click()
        assert save.is_disabled()
        line.fill(RIGHT)
        assert save.is_enabled()
        line.fill(WRONG)
        assert save.is_disabled()
        line.fill(RIGHT)
        dialog.get_by_role("button", name="Get suggestions from the AI").click()
        dialog.get_by_role("button", name="Suggestion: fällig am 3. Mai 2026 Use it").click()
        save.click()
        dialog.get_by_text("Sender, date and amount stay as they are").wait_for()
        assert dialog.get_by_role("button", name="Read the details again").is_visible()
    db_session.expire_all()
    stored = stored_corrections(db_session.get(FileRecord, people.id))
    assert [one.new for one in stored] == [RIGHT, "fällig am 3. Mai 2026"]


def test_viewer_gets_no_button(client, people):
    for interface, end in (("next", ""), ("classic", ""), ("classic", "/detail")):
        with signed_in(client, "ben", interface=interface):
            answer = client.get(f"/files/{people.id}{end}")
        assert answer.status_code == 200
        assert "data-correct-text" not in answer.text
