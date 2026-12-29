"""The typesetting of own letters (#2056): window, marks, pages, fonts, and text that is never read as markup."""

import datetime as dt
import io

import pytest
from pypdf import PdfReader

from app.services.letter_layout import LOOKS, MODERN, look_of, page_count, typeset
from app.services.letter_pdf import WINDOW_MM, Address, LetterError

pytestmark = pytest.mark.unit

SENDER = Address("Karla Beispiel", "Lindenweg 4", "50667", "Köln")
RECIPIENT = Address("FitWerk Studio GmbH", "Ringstr. 12", "50672", "Köln", extra="Kundenservice")
MM = 72 / 25.4
TEMPLATES = list(LOOKS["templates"])


def _set(
    paragraphs: list[str], design: str | dict = MODERN, recipient: Address = RECIPIENT, subject: str = "Schlüssel"
) -> bytes:
    return typeset(
        sender=SENDER,
        recipient=recipient,
        day=dt.date(2026, 12, 29),
        subject=[(subject, False)],
        blocks=[{"kind": "text", "lines": [[(text, False, "")]]} for text in paragraphs],
        closing="Mit freundlichen Grüßen",
        facts=[("Ihr Zeichen", "K-17")],
        look=design if isinstance(design, dict) else {"template": design},
    )


def _texts(pdf: bytes) -> list[str]:
    return [page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages]


@pytest.mark.parametrize("design", TEMPLATES)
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


@pytest.mark.parametrize("design", TEMPLATES)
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


@pytest.mark.parametrize("design", TEMPLATES)
def test_the_same_letter_gives_the_same_file_with_its_own_fonts(design: str) -> None:
    pdf = _set(["Guten Tag,", "Straße, Ärger, 5 €."], design)
    assert pdf == _set(["Guten Tag,", "Straße, Ärger, 5 €."], design)
    page = PdfReader(io.BytesIO(pdf)).pages[0]
    names = {str(font.get_object()["/BaseFont"]) for font in page["/Resources"]["/Font"].values()}
    font = LOOKS["fonts"][look_of({"template": design})["font"]]
    own = {font["text"].replace(" ", ""), font.get("head", font["text"]).replace(" ", "")}
    assert {part for part in own if any(part in name for name in names)} == own
    assert not any("DejaVu" in name for name in names)
    assert "Straße, Ärger, 5 €." in _texts(pdf)[0]


def test_text_is_never_read_as_markup() -> None:
    evil = '#read("/etc/passwd") *fett* $x$ = Titel @ziel \\ // Ende'
    assert '#read("/etc/passwd") *fett* $x$ = Titel @ziel' in " ".join(
        _texts(_set([evil], subject="#panic()"))[0].split()
    )


@pytest.mark.parametrize("design", TEMPLATES)
@pytest.mark.parametrize("count", [1, 12, 22, 30, 41])
def test_the_closing_never_stands_alone(design: str, count: int) -> None:
    texts = _texts(_set(["Ein ganz gewöhnlicher Satz, der etwas Platz braucht und dann endet."] * count, design))
    assert "gewöhnlicher" in texts[-1] and "Mit freundlichen Grüßen" in texts[-1]
    assert ("Seite 1 von" in texts[0]) is (len(texts) > 1)


def test_long_words_and_long_letters() -> None:
    assert page_count(_set(["x" * 5000])) >= 1
    assert page_count(_set(["Wort " * 4000], "classic")) > 3


def test_an_address_that_does_not_fit_is_refused() -> None:
    with pytest.raises(LetterError) as problem:
        _set(["Text."], recipient=Address("W" * 80, "Ringstr. 12", "50672", "Köln"))
    assert problem.value.key == "address_long"


def _spots(pdf: bytes) -> list[tuple[str, float, float]]:
    """Return the pieces of text on the first page with their place in mm from the top left corner."""
    page = PdfReader(io.BytesIO(pdf)).pages[0]
    height, found = float(page.mediabox.height), []

    def visit(text, matrix, position, *_font) -> None:
        if text.strip():
            x = position[4] * matrix[0] + position[5] * matrix[2] + matrix[4]
            y = position[4] * matrix[1] + position[5] * matrix[3] + matrix[5]
            found.append((text.strip(), x / MM, (height - y) / MM))

    page.extract_text(visitor_text=visit)
    return found


@pytest.mark.parametrize("layout", LOOKS["layouts"])
@pytest.mark.parametrize("info", ["block", "line"])
@pytest.mark.parametrize("extra", ["", "Verwalterin der Eigentümergemeinschaft Straße des 17. Juni 135"])
def test_nothing_of_the_letterhead_reaches_the_window(layout: str, info: str, extra: str) -> None:
    long = Address("Dr. Maximiliane Hohenstein-Rautenberg", "Straße des 17. Juni 135", "10623", "Berlin", extra=extra)
    pdf = typeset(
        sender=long,
        recipient=RECIPIENT,
        day=dt.date(2026, 12, 29),
        subject=[("Schlüssel", False)],
        blocks=[{"kind": "text", "lines": [[("Text.", False, "")]]}],
        closing="Mit freundlichen Grüßen",
        facts=[("Ihr Zeichen", "K-17"), ("Telefon", "030 1234567"), ("E-Mail", "maximiliane.hohenstein@example.org")],
        under_name="Hausverwaltung" if extra else "",
        look={"layout": layout, "info": info},
    )
    left, top, width, height = WINDOW_MM
    inside = [text for text, x, y in _spots(pdf) if left <= x <= left + width and top <= y <= top + height]
    assert "".join(inside).startswith("Dr. Maximiliane") and "50672" in "".join(inside)
    assert page_count(pdf) == 1
    assert not [y for text, _x, y in _spots(pdf) if 40 < y < top]
    assert ("Hausverwaltung" in _texts(pdf)[0]) is ("Eigentümergemeinschaft" in _texts(pdf)[0]) is bool(extra)


def test_a_look_is_its_template_and_what_differs() -> None:
    assert look_of({}) == look_of({"template": "modern"}) == look_of({"template": "gone", "font": "gone"})
    look = look_of({"template": "study", "colour": "#123456", "justify": False, "name": "Mein Brief"})
    assert (look["layout"], look["colour"], look["justify"], look["name"]) == ("rules", "#123456", False, "Mein Brief")
    assert look_of(look) == look
    assert look_of({"colour": 'red"; #panic()'})["colour"] == "petrol"


def test_every_template_is_different_and_complete() -> None:
    looks = [
        tuple(value for key, value in look_of({"template": name}).items() if key != "template") for name in TEMPLATES
    ]
    assert len(set(looks)) == len(looks) >= 15
    assert {template["mood"] for template in LOOKS["templates"].values()} == {
        "calm",
        "classic",
        "business",
        "colourful",
    }
