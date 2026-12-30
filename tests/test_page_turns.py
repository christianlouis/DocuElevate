"""Turn pages of a scan by hand and process the document again."""

import json
import shutil
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

import pikepdf
import pytest
from PIL import Image, ImageDraw
from pypdf import PdfReader
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import FileProcessingStep, FileRecord, FileShare
from app.tasks.process_document import process_document
from app.utils.page_turns import PageEdits, PageTurnError, apply_edits, edits_after, stored_edits
from app.utils.scan_cleanup import clean_scan
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in

needs_poppler = pytest.mark.skipif(shutil.which("pdftoppm") is None, reason="needs pdftoppm")


def sheet(turned: int = 0, blank: bool = False) -> Image.Image:
    """Return a page with its letterhead at the top left, turned clockwise by *turned* degrees."""
    image = Image.new("RGB", (420, 594), "white")
    if not blank:
        draw = ImageDraw.Draw(image)
        draw.rectangle((30, 30, 250, 110), fill="black")
        for line in range(200, 420, 30):
            draw.rectangle((30, line, 380, line + 8), fill="gray")
    return image.rotate(-turned, expand=True)


def scan(path: Path, *pages: Image.Image) -> str:
    pages[0].save(path, save_all=True, append_images=pages[1:], resolution=50)
    return str(path)


def apply_turns(path: str, turns: list[int], groups=()) -> bool:
    return apply_edits(path, PageEdits.turned(turns), groups)


def turns_after(source: str, shown: str, clicks: dict[int, int], stored: list[int] | None) -> list[int]:
    return edits_after(source, shown, clicks, None if stored is None else PageEdits.turned(stored)).turns


def stored_turns(record) -> list[int] | None:
    edits = stored_edits(record)
    return edits and edits.turns


def rotations(path: str | Path) -> list[int]:
    with pikepdf.open(path) as pdf:
        return [int(page.get("/Rotate", 0)) for page in pdf.pages]


def test_stored_turns_ignores_unusable_values():
    assert stored_turns(None) is None
    for raw in (None, "broken", "{}", "[45]"):
        assert stored_turns(FileRecord(page_turns=raw)) is None
    assert stored_turns(FileRecord(page_turns="[0, 90]")) == [0, 90]


def test_apply_turns_adds_to_the_angle_of_the_page(tmp_path):
    path = scan(tmp_path / "a.pdf", sheet(), sheet())
    apply_turns(path, [90, 0])
    apply_turns(path, [270, 180])
    assert rotations(path) == [0, 180]
    with pytest.raises(PageTurnError):
        apply_turns(path, [90])
    assert rotations(path) == [0, 180]
    assert [item.name for item in tmp_path.iterdir()] == ["a.pdf"]


@pytest.mark.parametrize("in_form", [False, True])
def test_a_turned_page_loses_the_text_the_scanner_read(tmp_path, in_form):
    """The layer was read from a page on its side. Visible text and pages that stay as they are keep theirs."""
    path = tmp_path / "scanned.pdf"
    layer = b"BT /F1 12 Tf 3 Tr 50 50 Td (hidden) Tj (more) ' 0 Tr (visible) Tj ET"
    with pikepdf.new() as pdf:
        font = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)
        for _ in range(2):
            page = pdf.add_blank_page(page_size=(400, 600))
            resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
            page.obj.Resources = resources
            page.obj.Contents = pdf.make_stream(layer)
            if in_form:
                form = pdf.make_stream(layer, Type=pikepdf.Name.XObject, Subtype=pikepdf.Name.Form)
                form.BBox, form.Resources = [0, 0, 400, 600], resources
                page.obj.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Fx=form))
                page.obj.Contents = pdf.make_stream(b"q /Fx Do Q")
        pdf.save(path)

    assert apply_turns(str(path), [0, 0]) is False
    assert apply_turns(str(path), [90, 0]) is True
    first, second = (page.extract_text() for page in PdfReader(path).pages)
    assert "visible" in first and "hidden" not in first and "more" not in first
    assert "hidden" in second


@needs_poppler
@pytest.mark.parametrize("lies", [90, 180, 270])
def test_clicks_count_from_the_page_as_it_is_shown(tmp_path, lies):
    """The automatic orientation may have turned the shown page, so the clicks alone do not say how it must stand."""
    source = scan(tmp_path / "original.pdf", sheet(lies), sheet())
    shown = scan(tmp_path / "shown.pdf", sheet(), sheet(lies))
    turns = turns_after(source, shown, {2: 360 - lies}, None)
    assert turns == [360 - lies, 0]
    apply_turns(source, turns)
    assert turns_after(source, shown, {}, None) == [0, lies]


@needs_poppler
def test_empty_pages_keep_their_known_angle(tmp_path):
    source = scan(tmp_path / "original.pdf", sheet(blank=True), sheet())
    shown = scan(tmp_path / "shown.pdf", sheet(blank=True), sheet(180))
    assert turns_after(source, shown, {1: 180}, [180, 180]) == [0, 180]


@needs_poppler
def test_picture_as_original(tmp_path):
    sheet(90).save(tmp_path / "photo.png")
    shown = scan(tmp_path / "shown.pdf", sheet())
    assert turns_after(str(tmp_path / "photo.png"), shown, {1: 180}, None) == [90]


def test_same_file_and_refusals(tmp_path, monkeypatch):
    path = scan(tmp_path / "a.pdf", sheet(), sheet())
    assert turns_after(path, path, {1: 90}, [180, 180]) == [90, 0]
    other = scan(tmp_path / "b.pdf", sheet())
    for arguments, reason in (((path, path, {3: 90}), "pages_changed"), ((other, path, {1: 90}), "pages_changed")):
        with pytest.raises(PageTurnError) as error:
            turns_after(*arguments, None)
        assert error.value.reason == reason
    monkeypatch.setattr("app.utils.page_turns.MAX_PAGES", 1)
    with pytest.raises(PageTurnError) as error:
        turns_after(path, path, {1: 90}, None)
    assert error.value.reason == "too_many_pages"
    (tmp_path / "broken.pdf").write_bytes(b"%PDF-broken")
    with pytest.raises(PageTurnError) as error:
        turns_after(path, str(tmp_path / "broken.pdf"), {1: 90}, None)
    assert error.value.reason == "unreadable"


@pytest.fixture
def worker(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "scan_cleanup_enabled", False)
    calls = MagicMock()
    with (
        patch("app.tasks.process_document.SessionLocal", sessionmaker(bind=db_session.get_bind())),
        patch("app.tasks.process_document.log_task_progress", calls.progress),
        patch("app.tasks.process_document.process_with_ocr.delay", calls.ocr),
        patch("app.tasks.process_document.extract_metadata_with_gpt.delay", calls.extract),
    ):
        yield calls


def stored_scan(db, tmp_path: Path, turns: str | None) -> tuple[FileRecord, Path]:
    (tmp_path / "original").mkdir(exist_ok=True)
    original = tmp_path / "original" / "scan.pdf"
    scan(original, sheet(90))
    record = FileRecord(
        filehash="scan",
        original_filename="scan.pdf",
        original_file_path=str(original),
        local_filename=str(original),
        file_size=1,
        mime_type="application/pdf",
        page_turns=turns,
    )
    db.add(record)
    db.commit()
    return record, original


@pytest.mark.parametrize(("turns", "expected"), [("[270]", 270), ("[0]", 0), (None, 0), ("[90, 90]", 0)])
def test_processing_turns_the_working_copy_only(worker, db_session, tmp_path, turns, expected):
    record, original = stored_scan(db_session, tmp_path, turns)
    before = original.read_bytes()
    process_document.run(str(original), file_id=record.id)
    db_session.refresh(record)
    worker.ocr.assert_called_once()
    assert record.local_filename != str(original)
    assert rotations(record.local_filename) == [expected]
    assert original.read_bytes() == before
    steps = [call.args[1:3] for call in worker.progress.call_args_list if call.args[1] == "turn_pages"]
    assert steps == ([] if turns is None else [("turn_pages", "skipped" if turns == "[90, 90]" else "success")])


def test_clean_up_does_not_turn_pages_again(tmp_path):
    source = scan(tmp_path / "in.pdf", sheet())

    def copy(command, **_):
        shutil.copyfile(command[-2], command[-1])
        return MagicMock(returncode=0, stderr="")

    for options, turns in (({}, True), ({"auto_rotate": False}, False)):
        with (
            patch("app.utils.ocr_provider.shutil", **{"which.return_value": "/usr/bin/ocrmypdf"}),
            patch("app.utils.ocr_provider.subprocess.run", side_effect=copy) as run,
            patch("app.utils.scan_deskew.straighten_pages", return_value=[]) as straighten,
            patch("app.utils.scan_cleanup.convert_from_path", return_value=[sheet()]),
        ):
            clean_scan(source, str(tmp_path / "out.pdf"), language="deu", **options)
        assert ("--rotate-pages" in run.call_args.args[0]) is turns
        straighten.assert_called_once()


@pytest.mark.parametrize(("turns", "expected"), [("[0]", {}), (None, {"0": 90})])
def test_ocr_angles_do_not_undo_the_choice(db_session, tmp_path, monkeypatch, turns, expected):
    from app.tasks.process_with_ocr import process_with_ocr
    from app.utils.ocr_provider import OCRResult

    record, _ = stored_scan(db_session, tmp_path, turns)
    (tmp_path / "tmp").mkdir()
    scan(tmp_path / "tmp" / "scan.pdf", sheet())
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    provider = MagicMock()
    provider.name = "azure"
    provider.process.return_value = OCRResult(provider="azure", text="Text", rotation_data={"0": 90})
    with (
        patch("app.tasks.process_with_ocr.SessionLocal", side_effect=lambda: nullcontext(db_session)),
        patch("app.tasks.process_with_ocr.get_ocr_providers", return_value=[provider]),
        patch("app.tasks.process_with_ocr.log_task_progress"),
        patch("app.tasks.process_with_ocr.rotate_pdf_pages.delay") as rotate,
    ):
        process_with_ocr.run("scan.pdf", record.id)
    assert rotate.call_args.args[2] == expected


@pytest.mark.parametrize(
    ("turns", "name", "reused"),
    [("[90]", "Brief", True), (None, "Brief", False), ("[90]", "Anderer Brief", False)],
)
def test_turned_version_takes_the_place_of_the_old_one(db_session, tmp_path, turns, name, reused):
    from app.tasks.embed_metadata_into_pdf import _own_processed_path

    present = tmp_path / "Brief-0001.pdf"
    present.write_bytes(b"old")
    record, _ = stored_scan(db_session, tmp_path, turns)
    record.processed_file_path = str(present)
    db_session.commit()
    with patch("app.tasks.embed_metadata_into_pdf.SessionLocal", side_effect=lambda: nullcontext(db_session)):
        assert _own_processed_path(str(tmp_path), name, record.id) == (str(present) if reused else None)
        make_letter(db_session, None, "Anderes Dokument", processed_file_path=str(present))
        assert _own_processed_path(str(tmp_path), name, record.id) is None
        assert _own_processed_path(str(tmp_path), name, None) is None


def test_split_by_hand_turns_the_pages_of_the_received_file(tmp_path):
    from app.tasks.split_on_ingest import _manual_source

    original, shown = scan(tmp_path / "a.pdf", sheet(90)), scan(tmp_path / "b.pdf", sheet())
    record = FileRecord(original_file_path=original, processed_file_path=shown)
    assert _manual_source(record, 1) == (original, None)
    record.page_turns = "[270]"
    assert _manual_source(record, 1) == (original, PageEdits.turned([270]))
    # Without a received file that has these pages, the shown copy is used. It is turned already.
    record.page_turns = "[270, 0]"
    assert _manual_source(record, 1) == (shown, None)
    record.original_file_path = str(tmp_path / "photo.jpg")
    assert _manual_source(record, 1) == (shown, None)
    assert _manual_source(record, 2) is None and _manual_source(record, None) is None


def test_a_letter_loses_its_hidden_text_on_every_page_or_on_none(tmp_path):
    """Text on some pages only would keep the other pages from being read again."""
    path = tmp_path / "scanned.pdf"
    with pikepdf.new() as pdf:
        font = pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)
        for _ in range(4):
            page = pdf.add_blank_page(page_size=(400, 600))
            page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
            page.obj.Contents = pdf.make_stream(b"BT /F1 12 Tf 3 Tr 50 50 Td (hidden) Tj ET")
        pdf.save(path)
    assert apply_turns(str(path), [90, 0, 0, 0], [{0, 1}, {2, 3}])
    assert ["hidden" in page.extract_text() for page in PdfReader(path).pages] == [False, False, True, True]


@pytest.fixture
def people(client, db_session, tmp_path, monkeypatch):
    """Two Tribes, and a letter of anna that lies on its side."""
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe Sommer"}, admin="zoe")
    path = scan(tmp_path / "letter.pdf", sheet(90), sheet())
    metadata = {"title": "Strom", "filename": "Strom", "text_repair": {"status": "completed"}}
    file_id = make_letter(
        db_session,
        "anna",
        "Strom",
        "sonntag",
        original_file_path=path,
        processed_file_path=path,
        mime_type="application/pdf",
        ai_metadata=json.dumps(metadata),
    )
    with patch("app.api.files.process_document.delay", return_value=MagicMock(id="task-1")) as queue:
        yield file_id, queue


def test_turning_queues_a_full_run(client, db_session, people):
    file_id, queue = people
    url = f"/api/files/{file_id}/page-turns"
    with signed_in(client, "anna"):
        assert client.get(url).json()["pages"] == 2
        answer = client.post(url, json={"turns": {"1": 270}})
    assert answer.status_code == 202
    assert answer.json() == {"status": "queued", "file_id": file_id, "task_id": "task-1"}
    db_session.expire_all()
    record = db_session.get(FileRecord, file_id)
    assert json.loads(record.page_turns) == [270, 0]
    assert json.loads(record.ai_metadata) == {"title": "Strom", "filename": "Strom"}
    assert queue.call_args.args == (record.original_file_path,)
    assert queue.call_args.kwargs["file_id"] == file_id


def test_only_owner_and_editors_may_turn(client, db_session, people):
    """A viewer of the same Tribe and a person of another Tribe learn nothing about the document."""
    file_id, queue = people
    url = f"/api/files/{file_id}/page-turns"
    for person in ("ben", "zoe"):
        with signed_in(client, person):
            assert client.get(url).status_code == 404
            assert client.post(url, json={"turns": {"1": 90}}).status_code == 404
    queue.assert_not_called()
    assert db_session.get(FileRecord, file_id).page_turns is None
    db_session.add(FileShare(file_id=file_id, owner_id="anna", shared_with_user_id="ben", role="editor"))
    db_session.commit()
    with signed_in(client, "ben"):
        assert client.post(url, json={"turns": {"1": 90}}).status_code == 202


@pytest.mark.parametrize("turns", [{}, {"0": 90}, {"1": 45}, {"1": 0}])
def test_unusable_requests(client, people, turns):
    with signed_in(client, "anna"):
        answer = client.post(f"/api/files/{people[0]}/page-turns", json={"turns": turns})
    assert answer.status_code == 422


def test_not_while_the_document_is_processed(client, db_session, people):
    file_id, queue = people
    db_session.add(FileProcessingStep(file_id=file_id, step_name="extract_text", status="in_progress"))
    db_session.commit()
    with signed_in(client, "anna", language="de"):
        answer = client.post(f"/api/files/{file_id}/page-turns", json={"turns": {"1": 90}})
    assert answer.status_code == 409
    assert answer.json()["detail"].startswith("Das Dokument wird gerade verarbeitet")
    queue.assert_not_called()


def test_nothing_changes_when_the_queue_is_down(client, db_session, people):
    file_id, queue = people
    queue.side_effect = ConnectionError
    before = db_session.get(FileRecord, file_id).ai_metadata
    with signed_in(client, "anna"):
        assert client.post(f"/api/files/{file_id}/page-turns", json={"turns": {"1": 90}}).status_code == 503
    db_session.expire_all()
    record = db_session.get(FileRecord, file_id)
    assert (record.page_turns, record.ai_metadata) == (None, before)


@needs_poppler
def test_page_picture_is_asked_for_again(client, db_session, people, tmp_path):
    url = f"/api/files/{people[0]}/pages/1/thumbnail"
    with signed_in(client, "anna"):
        first = client.get(url)
        assert first.headers["cache-control"] == "private, max-age=60"
        same = {"If-None-Match": first.headers["etag"]}
        assert client.get(url, headers=same).status_code == 304
        db_session.get(FileRecord, people[0]).processed_file_path = scan(tmp_path / "turned.pdf", sheet())
        db_session.commit()
        assert client.get(url, headers=same).status_code == 200


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


@needs_poppler
@pytest.mark.parametrize("place", ["next", "classic", "detail"])
def test_dialog_on_every_document_page(browser, client, people, place):
    file_id, queue = people
    path = f"/files/{file_id}" + ("/detail" if place == "detail" else "")

    def answer(route):
        request = route.request
        target = request.url.split("app.test", 1)[-1]
        if f"/api/files/{file_id}" not in target or not target.split("?")[0].endswith(
            ("picture", "thumbnail", "page-turns")
        ):
            return False
        options = {"json": request.post_data_json} if request.method == "POST" else {}
        result = client.request(request.method, target, **options)
        route.fulfill(status=result.status_code, body=result.content, content_type=result.headers["content-type"])
        return True

    with signed_in(client, "anna", interface="next" if place == "next" else "classic"):
        html = client.get(path).text
        page = open_page(browser, html, answer, path)
        page.locator("[data-turn-pages]").click()
        dialog = page.get_by_role("dialog", name="Edit pages")
        first = dialog.get_by_role("button", name="Page 1: turn to the left")
        first.click()
        save = dialog.get_by_role("button", name="Save and process again")
        assert save.is_enabled()
        dialog.get_by_role("button", name="Page 1: turn to the right").click()
        assert save.is_disabled()
        dialog.get_by_role("button", name="Turn all pages to the right").click()
        first.click()
        first.click()
        save.click()
        dialog.get_by_text("is being processed again").wait_for()
        assert not save.is_visible()
    queue.assert_called_once()


def test_viewer_gets_no_button(client, people):
    for interface, end in (("next", ""), ("classic", ""), ("classic", "/detail")):
        with signed_in(client, "ben", interface=interface):
            answer = client.get(f"/files/{people[0]}{end}")
        assert answer.status_code == 200
        assert "data-turn-pages" not in answer.text
