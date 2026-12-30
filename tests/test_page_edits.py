"""Mirror, crop, move and leave out pages by hand."""

import json
from unittest.mock import MagicMock, patch

import pikepdf
import pytest
from PIL import Image, ImageChops, ImageOps
from pypdf import PdfReader

from app.api.document_splits import _render_thumbnail
from app.models import AttentionItem, DocumentSplitProposal, FileRecord, FileShare
from app.services.document_history import _step_text
from app.tasks.process_document import process_document
from app.utils import document_versions as versions
from app.utils.attention_items import produce_split
from app.utils.file_operations import hash_file
from app.utils.page_turns import PageEdits, PageTurnError, apply_edits, pages_now, stored_edits
from app.utils.received_pages import file_to_cut, with_edits
from app.utils.scan_cleanup import clean_scan
from tests.next_pages import open_page, signed_in
from tests.test_page_turns import (  # noqa: F401 - fixtures
    browser,
    needs_poppler,
    people,
    scan,
    sheet,
    stored_scan,
    worker,
)

GRAYS = (40, 80, 120, 160, 200)


def marked(gray: int) -> Image.Image:
    """A page that is told apart from the others by the gray of its letterhead."""
    image = sheet()
    image.paste((gray, gray, gray), (30, 30, 250, 110))
    return image


def five(path) -> str:
    return scan(path, *(marked(gray) for gray in GRAYS))


def edits(*pages, total: int = 5, **more) -> PageEdits:
    return PageEdits.from_data({"total": total, "pages": list(pages), **more})


def picture(path, page: int = 1, width: int = 420) -> Image.Image:
    import io

    return Image.open(io.BytesIO(_render_thumbnail(str(path), page, width))).convert("L")


def order(path) -> list[int]:
    """Which of the five pages stand in *path*, from 1."""
    pages = len(pikepdf.open(path).pages)
    grays = [picture(path, page).getpixel((60, 60)) for page in range(1, pages + 1)]
    return [min(range(5), key=lambda index: abs(GRAYS[index] - gray)) + 1 for gray in grays]


def alike(one: Image.Image, other: Image.Image) -> bool:
    other = other.convert("L").resize(one.size)
    # The edges of the shapes may move by a pixel.
    difference = ImageChops.difference(one, other).point(lambda value: 255 if value > 60 else 0)
    return sum(difference.histogram()[1:]) < one.width * one.height * 0.02


@needs_poppler
def test_order_and_leaving_out(tmp_path):
    path = five(tmp_path / "scan.pdf")
    assert not apply_edits(path, edits({"page": 4}, {"page": 1}, {"page": 2}))
    assert order(path) == [4, 1, 2]


@needs_poppler
@pytest.mark.parametrize("lies", [0, 90, 180, 270])
@pytest.mark.parametrize("turn", [0, 90])
def test_crop_mirror_and_turn_follow_the_page_as_it_is_shown(tmp_path, lies, turn):
    path = scan(tmp_path / "scan.pdf", sheet())
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pdf.pages[0].rotate(lies, relative=False)
        pdf.save()
    before = picture(path)
    page = {"page": 1, "turn": turn, "mirror": True, "crop": [0.0, 0.0, 0.6, 0.5]}
    apply_edits(path, edits(page, total=1))
    width, height = before.size
    expected = ImageOps.mirror(before.crop((0, 0, round(width * 0.6), round(height * 0.5))))
    expected = expected.rotate(-turn, expand=True)
    after = picture(path)
    assert after.width / after.height == pytest.approx(expected.width / expected.height, rel=0.02)
    assert alike(after, expected)


def test_a_mirrored_page_keeps_its_picture(tmp_path):
    path = scan(tmp_path / "scan.pdf", sheet())

    def raw() -> list[bytes]:
        with pikepdf.open(path) as pdf:
            return [image.read_raw_bytes() for image in pdf.pages[0].images.values()]

    before = raw()
    apply_edits(path, edits({"page": 1, "mirror": True}, total=1))
    assert raw() == before and before


@needs_poppler
def test_all_together_and_undone_again(tmp_path):
    source = five(tmp_path / "source.pdf")
    digest = hash_file(source)
    chosen = edits({"page": 5, "turn": 180}, {"page": 2, "mirror": True}, {"page": 1, "crop": [0, 0, 1, 0.5]})
    working = tmp_path / "working.pdf"
    working.write_bytes(open(source, "rb").read())
    apply_edits(str(working), chosen)
    assert len(PdfReader(working).pages) == 3
    assert alike(picture(working, 1), marked(GRAYS[4]).rotate(180))
    assert alike(picture(working, 2), ImageOps.mirror(marked(GRAYS[1])))
    assert alike(picture(working, 3), marked(GRAYS[0]).crop((0, 0, 420, 297)))
    # Every run starts from the original, so without changes its pages are back.
    again = tmp_path / "again.pdf"
    again.write_bytes(open(source, "rb").read())
    apply_edits(str(again), PageEdits.turned([0] * 5))
    assert order(again) == [1, 2, 3, 4, 5]
    assert hash_file(source) == digest


def test_only_changed_pages_lose_hidden_text(tmp_path):
    path = tmp_path / "scan.pdf"
    with pikepdf.new() as pdf:
        font = pdf.make_indirect(
            pikepdf.Dictionary(Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica)
        )
        for number in range(3):
            page = pdf.add_blank_page(page_size=(400, 600))
            page.obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
            page.obj.Contents = pdf.make_stream(b"BT /F1 12 Tf 3 Tr 50 50 Td (hidden%d) Tj ET" % number)
        pdf.save(path)
    crop = [0, 0, 1, 0.9]
    assert apply_edits(str(path), edits({"page": 3, "crop": crop}, {"page": 1, "mirror": True}, {"page": 2}, total=3))
    assert [page.extract_text().strip() for page in PdfReader(path).pages] == ["hidden2", "", "hidden1"]


@pytest.mark.parametrize(
    "data",
    [
        {"total": 2, "pages": []},
        {"total": 2, "pages": [{"page": 3}]},
        {"total": 2, "pages": [{"page": 1}, {"page": 1}]},
        {"total": 2, "pages": [{"page": 1, "turn": 45}]},
        {"total": 2, "pages": [{"page": 1, "crop": [0, 0, 0.05, 1]}]},
        {"total": 2, "pages": [{"page": 1, "crop": [0, 0, float("nan"), 1]}]},
        {"total": 2, "pages": [{"page": 1, "crop": [-1, 0, 1, 1]}]},
        {"total": 2},
        [45],
        "x",
    ],
)
def test_unusable_values_count_as_no_choice(data):
    assert stored_edits(MagicMock(page_turns=json.dumps(data))) is None


def test_the_same_choice_has_one_form():
    assert edits(*({"page": n} for n in range(1, 6))).to_data() == [0] * 5
    chosen = edits({"page": 2, "turn": 90, "mirror": True, "crop": [0, 0, 0.5, 1]}, as_scanned=True)
    assert PageEdits.from_data(json.loads(json.dumps(chosen.to_data()))) == chosen


@needs_poppler
def test_what_the_window_starts_with(tmp_path):
    source = scan(tmp_path / "a.pdf", sheet(90), sheet(blank=True), sheet())
    shown = scan(tmp_path / "b.pdf", sheet(), sheet(blank=True), sheet())
    now = pages_now(source, shown, None)
    assert now.edits.turns == [270, 0, 0] and now.empty == (2,) and now.full and now.can_crop
    kept = edits({"page": 3}, {"page": 1}, total=3)
    assert pages_now(source, shown, kept).edits == kept
    with pytest.raises(PageTurnError):
        pages_now(source, shown, edits({"page": 3}, total=4))
    office = tmp_path / "c.docx"
    office.write_bytes(b"PK")
    assert not pages_now(str(office), shown, None).full


@needs_poppler
def test_processing_uses_the_choice(worker, db_session, tmp_path):  # noqa: F811
    record, original = stored_scan(db_session, tmp_path, None)
    five(original)
    digest = hash_file(str(original))
    record.page_turns = json.dumps(edits({"page": 3}, {"page": 1}).to_data())
    db_session.commit()
    process_document.run(str(original), file_id=record.id)
    db_session.refresh(record)
    assert order(record.local_filename) == [3, 1]
    assert hash_file(str(original)) == digest


def test_the_automatic_correction_respects_the_choice(tmp_path):
    from app.tasks import clean_scan_pages as task

    (tmp_path / "tmp").mkdir()
    source = scan(tmp_path / "tmp" / "in.pdf", sheet(), sheet())
    with (
        patch(
            "app.utils.scan_cleanup.run_scan_ocrmypdf", side_effect=lambda a, b, **_: open(b, "wb").write(b"") and []
        ),
        patch("app.utils.scan_cleanup._crop_scans", return_value=[]) as crop,
    ):
        clean_scan(source, str(tmp_path / "out.pdf"), language="deu", auto_rotate=False, keep_borders={0})
    assert crop.call_args.args[1] == [1]

    for chosen, skipped in (
        (edits({"page": 1}, as_scanned=True), True),
        (edits({"page": 1, "crop": [0, 0, 1, 0.5]}), False),
    ):
        record = MagicMock(page_turns=json.dumps(chosen.to_data()))
        with (
            patch.object(task, "SessionLocal") as session,
            patch.object(task, "_update_copy", return_value=True),
            patch.object(task, "log_task_progress") as log,
            patch.object(task, "clean_scan", return_value={"deskewed": True, "pages": 1}) as clean,
            patch.object(task.process_with_ocr, "delay") as ocr,
            patch.object(task.settings, "scan_cleanup_enabled", True),
            patch.object(task.settings, "workdir", str(tmp_path)),
        ):
            session.return_value.__enter__.return_value.get.return_value = record
            task.clean_scan_pages.run("in.pdf", 1)
        ocr.assert_called_once()
        assert clean.called is not skipped
        if skipped:
            assert json.loads(log.call_args.kwargs["detail"])["reason"] == "by_hand"
        else:
            assert clean.call_args.kwargs["keep_borders"] == {0}


def test_letters_and_merged_files_name_the_received_page(tmp_path):
    received = five(tmp_path / "in.pdf")
    chosen = edits({"page": 5, "turn": 90}, {"page": 2, "mirror": True}, {"page": 1})
    record = MagicMock(original_file_path=received, page_turns=json.dumps(chosen.to_data()))
    assert file_to_cut(record, None, 3) == (received, chosen)
    assert file_to_cut(record, None, 5) is None
    facts = with_edits({"sha256": "x", "pages": [1, 2]}, chosen)
    assert facts == {"sha256": "x", "pages": [5, 2], "turns": [90, {"page": 2, "mirror": True}]}
    assert with_edits({"pages": [3]}, chosen) == {"pages": [1]}


def test_the_history_says_what_was_done():
    chosen = edits(
        {"page": 3, "turn": 90}, {"page": 1, "mirror": True}, {"page": 2, "crop": [0, 0, 1, 0.5]}, as_scanned=True
    )
    step = versions._chosen_step(chosen)
    assert _step_text(step, "de") == (
        "Seite 3 gedreht, Seite 1 gespiegelt, Seite 2 zugeschnitten, Seiten 4 bis 5 weggelassen, "
        "Reihenfolge geändert, ohne automatische Korrektur"
    )
    assert versions.chosen_edits([MagicMock(number=1, made_from=0, steps=json.dumps([step]))], 1) == chosen


# --- the way over the API ---------------------------------------------------------------------------------------------


def _save(client, file_id: int, pages: list[dict], **more):
    url = f"/api/files/{file_id}/page-turns"
    return client.post(url, json={"pages": pages, "state": client.get(url).json().get("state", "x"), **more})


@needs_poppler
def test_saving_and_opening_again(client, db_session, people, tmp_path):  # noqa: F811
    file_id, queue = people
    url = f"/api/files/{file_id}/page-turns"
    # What the person sees was made from the original and is a file of its own.
    db_session.get(FileRecord, file_id).processed_file_path = scan(tmp_path / "shown.pdf", sheet(), sheet())
    db_session.commit()
    chosen = [{"page": 2, "crop": [0, 0, 1, 0.5]}, {"page": 1, "turn": 270, "mirror": True}]
    with signed_in(client, "anna"):
        first = client.get(url).json()
        assert [one["page"] for one in first["arrangement"]] == [1, 2]
        assert _save(client, file_id, chosen, as_scanned=True).status_code == 202
        now = client.get(url).json()
        assert (now["as_scanned"], now["arrangement"][0]["crop"]) == (True, [0, 0, 1, 0.5])
        # Somebody who still has the old state open does not overwrite this.
        late = client.post(url, json={"pages": [{"page": 1}], "state": first["state"]})
        assert late.status_code == 409
        assert client.get(f"{url}/pages/1/picture").headers["content-type"] == "image/png"
        assert client.get(f"{url}/pages/3/picture").status_code == 404
    queue.assert_called_once()
    db_session.expire_all()
    stored = json.loads(db_session.get(FileRecord, file_id).page_turns)
    assert stored == {"total": 2, "pages": chosen, "as_scanned": True}


@needs_poppler
def test_only_who_may_edit(client, db_session, people):  # noqa: F811
    file_id, queue = people
    picture_url = f"/api/files/{file_id}/page-turns/pages/1/picture"
    for person in ("ben", "zoe"):
        with signed_in(client, person):
            assert client.get(picture_url).status_code == 404
            assert _save(client, file_id, [{"page": 1}]).status_code == 404
    queue.assert_not_called()
    db_session.add(FileShare(file_id=file_id, owner_id="anna", shared_with_user_id="ben", role="editor"))
    db_session.commit()
    with signed_in(client, "ben"):
        assert _save(client, file_id, [{"page": 1}]).status_code == 202


@pytest.mark.parametrize(
    "body",
    [
        {"pages": []},
        {"pages": [{"page": 1}, {"page": 1}]},
        {"pages": [{"page": 1, "crop": [0.5, 0, 0.5, 1]}]},
        {"pages": [{"page": 1}], "turns": {"1": 90}},
        {"turns": {"1": 90}, "as_scanned": True},
        {"pages": [{"page": 1}], "state": None},
    ],
)
def test_unusable_requests(client, people, body):  # noqa: F811
    with signed_in(client, "anna"):
        answer = client.post(f"/api/files/{people[0]}/page-turns", json={"state": "x", **body})
    assert answer.status_code == 422


@needs_poppler
def test_a_division_into_letters_counts_the_old_pages(client, db_session, people):  # noqa: F811
    file_id, _ = people
    row = DocumentSplitProposal(
        file_id=file_id, status="applied", page_count=2, part_count=2, detector_version=2, parts="{}"
    )
    db_session.add(row)
    db_session.commit()
    with signed_in(client, "anna"):
        refused = _save(client, file_id, [{"page": 2}, {"page": 1}])
        assert refused.status_code == 409 and "split into letters" in refused.json()["detail"]
        assert _save(client, file_id, [{"page": 1, "mirror": True}, {"page": 2}]).status_code == 202
        row.status = "proposed"
        produce_split(db_session, file_id)
        db_session.commit()
        assert _save(client, file_id, [{"page": 2}, {"page": 1}]).status_code == 202
    db_session.expire_all()
    assert db_session.query(DocumentSplitProposal).filter_by(file_id=file_id).first() is None
    assert [item.state for item in db_session.query(AttentionItem).filter_by(file_id=file_id)] == ["obsolete"]


@needs_poppler
@pytest.mark.parametrize("phone", [False, True])
def test_the_window(browser, client, db_session, people, tmp_path, phone):  # noqa: F811
    file_id, queue = people
    path = scan(tmp_path / "three.pdf", marked(40), sheet(blank=True), marked(120))
    record = db_session.get(FileRecord, file_id)
    record.original_file_path = record.processed_file_path = path
    db_session.commit()

    def answer(route):
        request = route.request
        target = request.url.split("app.test", 1)[-1]
        if f"/api/files/{file_id}/page-turns" not in target:
            return False
        options = {"json": request.post_data_json} if request.method == "POST" else {}
        result = client.request(request.method, target, **options)
        route.fulfill(status=result.status_code, body=result.content, content_type=result.headers["content-type"])
        return True

    size = {"width": 390, "height": 844} if phone else {"width": 1280, "height": 900}
    with signed_in(client, "anna", interface="next"):
        html = client.get(f"/files/{file_id}").text
        page = open_page(browser, html, answer, f"/files/{file_id}", viewport=size)
        page.locator("[data-turn-pages]").click()
        dialog = page.get_by_role("dialog", name="Edit pages")
        save = dialog.get_by_role("button", name="Save and process again")
        dialog.get_by_text("These pages look empty: 2.").wait_for()
        assert save.is_disabled()

        def press(name: str) -> None:  # with the keyboard alone
            button = dialog.get_by_role("button", name=name, exact=True)
            button.focus()
            page.keyboard.press("Enter")

        press("Leave them out")
        press("Page 2: Bring back")
        press("Page 2: Leave out")
        press("Page 3: move forward")
        assert "Page 3 is now number 2 of 3" in dialog.locator("[data-turn-said]").inner_text()
        press("Page 3: move forward")
        press("Page 3: turn to the right")
        press("Page 3: mirror")
        press("Page 1: crop")
        dialog.get_by_role("slider", name="Bottom").focus()
        for _ in range(20):
            page.keyboard.press("ArrowRight")
        corner = dialog.locator('[data-corner="0 1"]')
        corner.scroll_into_view_if_needed()
        box = corner.bounding_box()
        page.mouse.move(box["x"] + 22, box["y"] + 22)
        page.mouse.down()
        stage = dialog.locator("canvas").bounding_box()
        page.mouse.move(stage["x"] + stage["width"] / 2, stage["y"] + 1)
        page.mouse.up()
        press("Apply")
        dialog.get_by_label("Without automatic correction").check()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        save.click()
        dialog.get_by_text("is being processed again").wait_for()
    queue.assert_called_once()
    db_session.expire_all()
    stored = json.loads(db_session.get(FileRecord, file_id).page_turns)
    assert stored["as_scanned"] is True and stored["total"] == 3
    first, second = stored["pages"]
    assert first == {"page": 3, "turn": 270, "mirror": True}
    assert second["page"] == 1 and second["crop"] == pytest.approx([0.5, 0, 1, 0.8], abs=0.02)
