"""The typesetting of own letters (#2056): window, marks, pages, fonts, and text that is never read as markup."""

import datetime as dt
import io

import pytest
from pypdf import PdfReader

from app.services.letter_layout import CLASSIC, DESIGNS, MODERN, page_count, typeset
from app.services.letter_pdf import WINDOW_MM, Address, LetterError

pytestmark = pytest.mark.unit

SENDER = Address("Karla Beispiel", "Lindenweg 4", "50667", "Köln")
RECIPIENT = Address("FitWerk Studio GmbH", "Ringstr. 12", "50672", "Köln", extra="Kundenservice")
MM = 72 / 25.4


def _set(
    paragraphs: list[str], design: str = MODERN, recipient: Address = RECIPIENT, subject: str = "Schlüssel"
) -> bytes:
    return typeset(
        sender=SENDER,
        recipient=recipient,
        day=dt.date(2026, 12, 29),
        subject=[(subject, False)],
        paragraphs=[[[(text, False)]] for text in paragraphs],
        closing="Mit freundlichen Grüßen",
        facts=[("Ihr Zeichen", "K-17")],
        design=design,
    )


def _texts(pdf: bytes) -> list[str]:
    return [page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages]


@pytest.mark.parametrize("design", DESIGNS)
def test_the_address_stands_in_the_window(design: str) -> None:
    page = PdfReader(io.BytesIO(_set(["Guten Tag,", "Text."], design))).pages[0]
    height, spots = float(page.mediabox.height), []

    def visit(text, matrix, position, *_font) -> None:
        if "Ringstr. 12" in text or "50672" in text or "FitWerk" in text:
            x = position[4] * matrix[0] + position[5] * matrix[2] + matrix[4]
            y = position[4] * matrix[1] + position[5] * matrix[3] + matrix[5]
            spots.append((x / MM, (height - y) / MM))

    page.extract_text(visitor_text=visit)
    left, top, width, height_mm = WINDOW_MM
    assert len(spots) >= 3
    assert all(left <= x <= left + width and top <= y <= top + height_mm for x, y in spots), spots


@pytest.mark.parametrize("design", DESIGNS)
def test_fold_and_hole_marks(design: str) -> None:
    page = PdfReader(io.BytesIO(_set(["Text."], design))).pages[0]
    height, marks = float(page.mediabox.height), set()

    def look(operator, operands, matrix, _text) -> None:
        if operator == b"m":
            x = float(operands[0]) * matrix[0] + float(operands[1]) * matrix[2] + matrix[4]
            y = float(operands[0]) * matrix[1] + float(operands[1]) * matrix[3] + matrix[5]
            if x / MM < 12:
                marks.add(round((height - y) / MM, 1))

    page.extract_text(visitor_operand_before=look)
    assert marks == {105.0, 148.5, 210.0}


@pytest.mark.parametrize("design", DESIGNS)
def test_the_same_letter_gives_the_same_file_with_its_own_fonts(design: str) -> None:
    pdf = _set(["Guten Tag,", "Straße, Ärger, 5 €."], design)
    assert pdf == _set(["Guten Tag,", "Straße, Ärger, 5 €."], design)
    page = PdfReader(io.BytesIO(pdf)).pages[0]
    names = {str(font.get_object()["/BaseFont"]) for font in page["/Resources"]["/Font"].values()}
    assert names and all("Source" in name for name in names)
    assert "Straße, Ärger, 5 €." in _texts(pdf)[0]


def test_text_is_never_read_as_markup() -> None:
    evil = '#read("/etc/passwd") *fett* $x$ = Titel @ziel \\ // Ende'
    assert '#read("/etc/passwd") *fett* $x$ = Titel @ziel' in " ".join(
        _texts(_set([evil], subject="#panic()"))[0].split()
    )


@pytest.mark.parametrize("design", DESIGNS)
@pytest.mark.parametrize("count", [1, 12, 22, 30, 41])
def test_the_closing_never_stands_alone(design: str, count: int) -> None:
    texts = _texts(_set(["Ein ganz gewöhnlicher Satz, der etwas Platz braucht und dann endet."] * count, design))
    assert "gewöhnlicher" in texts[-1] and "Mit freundlichen Grüßen" in texts[-1]
    assert ("Seite 1 von" in texts[0]) is (len(texts) > 1)


def test_long_words_and_long_letters() -> None:
    assert page_count(_set(["x" * 5000])) >= 1
    assert page_count(_set(["Wort " * 4000], CLASSIC)) > 3


def test_an_address_that_does_not_fit_is_refused() -> None:
    with pytest.raises(LetterError) as problem:
        _set(["Text."], recipient=Address("W" * 80, "Ringstr. 12", "50672", "Köln"))
    assert problem.value.key == "address_long"
