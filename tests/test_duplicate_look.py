"""How pages look, measured on drawn pages without any real letter; no poppler is needed for pictures."""

import random

import pytest
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from app.utils import duplicate_look as look
from app.utils.duplicate_look import BETTER_NEW, BETTER_OLD, EQUAL, Look, Page, Quality


def page(seed: int, size=(1240, 1754)) -> Image.Image:
    """Draw a page with lines of words, as a letter has them."""
    rng = random.Random(seed)  # noqa: S311 - a drawing
    image = Image.new("L", size, 255)
    draw = ImageDraw.Draw(image)
    y = 120
    while y < size[1] - 150:
        x = 120 + 40 * rng.randint(0, 3)
        end = rng.choice([500, 800, 1100])
        while x < end:
            width = rng.randint(30, 110)
            for stroke in range(x, x + width, 7):
                draw.line((stroke, y, stroke, y + 18), fill=10, width=3)
            x += width + 18
        y += rng.choice([32, 32, 32, 90, 140])
    return image


def photo(image: Image.Image) -> Image.Image:
    """Make a pale and slightly unsharp picture of a page, a little turned and with another margin."""
    turned = image.rotate(0.6, fillcolor=255).resize((800, 1131)).filter(ImageFilter.GaussianBlur(1))
    pale = ImageEnhance.Contrast(turned).enhance(0.5)
    wider = Image.new("L", (840, 1180), pale.getpixel((5, 5)))
    wider.paste(pale, (20, 25))
    return wider


@pytest.fixture
def saved(tmp_path):
    def save(image: Image.Image, name: str) -> Look:
        path = tmp_path / f"{name}.png"
        image.save(path)
        return look.read_look(str(path))

    return save


def test_same_page_looks_the_same_however_it_was_taken(saved):
    original = saved(page(1), "original")
    for name, version in {
        "photo": photo(page(1)),
        "upside-down": page(1).transpose(Image.Transpose.ROTATE_180),
        "lying": page(1).transpose(Image.Transpose.ROTATE_90),
    }.items():
        assert look.alike(saved(version, name), original) >= 0.7, name
    assert look.alike(saved(page(2), "other"), original) < 0.6


def test_scan_is_better_than_a_pale_photo(saved):
    scan, pale = look.quality(saved(page(1), "scan")), look.quality(saved(photo(page(1)), "photo"))
    assert scan.score > pale.score + 15
    verdict = look.better(pale, scan, words=98, words_back=98)
    assert verdict.better == BETTER_OLD
    assert "contrast" in verdict.reasons


def test_empty_page_looks_like_nothing(saved):
    blank = saved(Image.new("L", (1240, 1754), 255), "blank")
    assert look.alike(blank, blank) == 0
    assert look.quality(blank).score >= 0


def test_what_cannot_be_drawn_has_no_look(tmp_path):
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"no picture")
    letter = tmp_path / "letter.docx"
    letter.write_bytes(b"PK")
    for path in (None, str(tmp_path / "missing.pdf"), str(broken), str(letter)):
        assert look.read_look(path) is None


def test_pdf_is_measured_with_its_scan(monkeypatch, tmp_path):
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    listing = (
        "page   num  type   width height color comp bpc  enc interp  object ID x-ppi y-ppi size ratio\n----\n"
        "   1     0 image    2480  3508  gray    1   8  jpeg   no        74  0   300   300  606K 2.4%\n"
        "   1     1 image     200   200  gray    1   8  jpeg   no        75  0   600   600    6K 2.4%\n"
    )

    def run(*command):
        if command[0] == "pdfinfo":
            return "Pages:          3\nPage    1 size: 595.28 x 841.89 pts (A4)\n"
        if command[0] == "pdfimages":
            return listing
        page(1).save(f"{command[-1]}-1.png")
        return ""

    monkeypatch.setattr(look, "_run", run)
    found = look.read_look(str(pdf))
    assert (found.dpi, found.page_count, len(found.pages)) == (300, 3, 1)
    listing = ""
    assert look.read_look(str(pdf)).dpi is None  # text and lines only: a digital document
    monkeypatch.setattr(look, "_run", lambda *command: None)
    assert look.read_look(str(pdf)) is None


def marks(score=90, *, digital=False, dpi=300, pages=1, **more) -> Quality:
    values = {"sharpness": 90, "contrast": 90, "evenness": 90, **more}
    return Quality(score, digital, None if digital else dpi, pages=pages, **values)


@pytest.mark.parametrize(
    ("new", "old", "words", "back", "better", "reason"),
    [
        (marks(95), marks(64, dpi=188), 97, 97, BETTER_NEW, "resolution"),
        (marks(92), marks(95), 97, 97, EQUAL, None),
        (marks(100, digital=True), marks(95), 97, 97, BETTER_NEW, "digital"),
        (marks(95), marks(100, digital=True), 97, 97, BETTER_OLD, "digital"),
        (marks(64, pages=2), marks(95, pages=1), 55, 99, BETTER_NEW, "pages"),
        (marks(95, pages=1), marks(64, pages=2), 99, 55, BETTER_OLD, "pages"),
        (marks(95), marks(64), 99, 70, BETTER_OLD, "text"),
        (None, marks(64), 97, 97, EQUAL, None),
    ],
)
def test_which_version_to_keep(new, old, words, back, better, reason):
    found = look.better(new, old, words=words, words_back=back)
    assert found.better == better
    assert (found.reasons[0] if found.reasons else None) == reason


def test_page_without_spread_has_no_correlation():
    flat = Page(bytes(45 * 64), ink=0.1, sharpness=0, contrast=0, evenness=1)
    assert look.alike(Look((flat,), 300, 1), Look((flat,), 300, 1)) == 0
