"""The document of a decision card, large and over the card: zoom, turn the pages, close, and nothing typed is lost."""

import io

import pytest
from PIL import Image, ImageDraw

from app.models import FileRecord
from tests.live_app import live_app
from tests.next_pages import signed_in
from tests.test_decision_cards import CARDS, _review, browser  # noqa: F401 - the browser is a fixture
from tests.test_decision_yardstick import _scan, accounts  # noqa: F401 - the accounts are a fixture

PAGES = 2


def _picture(_path: str, page: int, width: int) -> bytes | None:
    if page > PAGES:
        return None
    image = Image.new("RGB", (width, round(width * 1.414)), "white")
    ImageDraw.Draw(image).text((width // 8, width // 8), f"Page {page}", fill="black", font_size=width // 12)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


@pytest.fixture
def visit(client, db_session, browser, monkeypatch, tmp_path):  # noqa: F811 - the fixture from above
    paper = tmp_path / "letter.pdf"
    paper.write_bytes(b"%PDF-")
    monkeypatch.setattr("app.api.document_splits._render_thumbnail", _picture)
    monkeypatch.setattr("app.api.document_splits.source_pdf_path", lambda record: str(paper))
    contexts = []
    with signed_in(client, "anna"), live_app(client) as address:

        def go(**options):
            context = browser.new_context(**{"viewport": {"width": 1200, "height": 900}, **options})
            contexts.append(context)
            page = context.new_page()
            page.problems = []
            page.on("pageerror", lambda error: page.problems.append(str(error)))
            page.goto(address + CARDS)
            return page

        yield go
        for context in contexts:
            assert [page.problems for page in context.pages] == [[]]
            context.close()


def _sensitive(db, **details):
    item = _review(db, "Lab report", details=details)
    db.get(FileRecord, item.file_id).protection_level = "D1"
    db.commit()
    return item


def _width(page) -> float:
    return page.locator(".decision-stage img").bounding_box()["width"]


def _open_large(page, opener=".decision-page"):
    page.locator(opener).first.click()
    page.locator(".decision-stage:not(.is-loading)").wait_for()
    page.wait_for_function("document.querySelector('.decision-stage img').style.width")


def test_look_zoom_close_and_go_on_typing(visit, db_session):
    _sensitive(db_session, absender="Lab")
    page = visit()
    field = page.locator('.decision-field input[name="date"]')
    field.fill("2026-07-03")
    assert (
        page.locator(".decision-day").first.inner_text() == "Friday, July 3, 2026"
    )  # day and month cannot be mixed up
    _open_large(page)
    assert page.locator("#decision-viewer-title").inner_text() == "Lab report"
    stage, whole = page.locator(".decision-stage").bounding_box(), _width(page)
    assert page.locator(".decision-stage img").bounding_box()["height"] <= stage["height"] + 1
    page.locator('[data-zoom="in"]').click()
    assert _width(page) == pytest.approx(whole * 1.5, rel=0.01)
    page.wait_for_function("document.querySelector('.decision-stage img').src.endsWith('2400')")  # sharp again
    page.locator('[data-zoom="out"]').click()
    assert _width(page) == pytest.approx(whole, rel=0.01)
    page.mouse.dblclick(stage["x"] + stage["width"] / 2, stage["y"] + 60)
    assert _width(page) == pytest.approx(whole * 2.5, rel=0.01)
    before = page.locator(".decision-stage").evaluate("stage => stage.scrollTop")
    page.mouse.move(600, 500)
    page.mouse.down()
    page.mouse.move(600, 300)
    page.mouse.up()
    assert page.locator(".decision-stage").evaluate("stage => stage.scrollTop") == pytest.approx(before + 200, abs=2)
    page.locator('[data-viewer="close"]').click()
    assert not page.locator("#decision-viewer").is_visible()
    assert field.input_value() == "2026-07-03" and page.locator(".decision-fields .decision-send").is_visible()


def test_pages_turn_up_to_the_last_one(visit, db_session):
    _sensitive(db_session)
    page = visit()
    _open_large(page, "a.decision-link[data-view]")
    page.locator('[data-viewer="next"]:enabled').click()
    page.locator(".decision-stage:not(.is-loading)").wait_for()
    assert page.locator('[data-viewer="page"]').inner_text() == "Page 2"
    page.wait_for_load_state("networkidle")
    assert page.locator('[data-viewer="next"]').is_disabled()
    page.keyboard.press("ArrowLeft")
    assert page.locator('[data-viewer="page"]').inner_text() == "Page 1"


def test_back_closes_the_document_and_stays_on_the_cards(visit, db_session):
    _sensitive(db_session)
    page = visit(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    page.locator('.decision-field input[name="absender"]').fill("Lab")
    _open_large(page)
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.go_back()
    page.locator("#decision-viewer").wait_for(state="hidden")
    assert CARDS in page.url and page.locator('.decision-field input[name="absender"]').input_value() == "Lab"


def test_a_part_of_a_stack_opens_at_its_first_page(visit, db_session):
    _scan(db_session, {"start_page": 0, "end_page": 0}, {"start_page": 1, "end_page": 1})
    page = visit()
    _open_large(page, ".decision-parts li:nth-child(2) .decision-page")
    assert page.locator('[data-viewer="page"]').inner_text() == "Page 2"


def test_without_a_picture_the_page_of_the_document_opens(visit, db_session, monkeypatch):
    item = _sensitive(db_session)
    monkeypatch.setattr("app.api.document_splits._render_thumbnail", lambda *_: None)
    page = visit()
    page.locator("a.decision-link[data-view]").click()
    page.wait_for_url(f"**/files/{item.file_id}")
