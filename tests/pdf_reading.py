"""Read PDFs in tests with or without Poppler. CI has none, so PDFium (it comes with OCRmyPDF) takes its place there."""

import shutil
import subprocess
from typing import Any
from xml.sax.saxutils import escape

import pypdfium2

HAS_POPPLER = shutil.which("pdftotext") is not None and shutil.which("pdftoppm") is not None


def picture_of(path: str) -> bytes:
    """The first page as a picture, 100 dpi."""
    if HAS_POPPLER:
        return subprocess.run(["pdftoppm", "-r", "100", path, "-"], capture_output=True, check=True).stdout  # noqa: S603, S607
    with pypdfium2.PdfDocument(path) as pdf:
        return pdf[0].render(scale=100 / 72).to_pil().tobytes()


def text_of(path: str) -> str:
    """The text of all pages."""
    if HAS_POPPLER:
        return subprocess.run(["pdftotext", path, "-"], capture_output=True, check=True, text=True).stdout  # noqa: S603, S607
    with pypdfium2.PdfDocument(path) as pdf:
        return "\n".join(page.get_textpage().get_text_bounded() for page in pdf)


def _shown(page: Any, box: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    """A box of the file as left, top, right, bottom on the page as it is shown."""
    x0, y0, x1, y1 = page.get_mediabox()
    left, bottom, right, top = box[0] - x0, box[1] - y0, box[2] - x0, box[3] - y0
    wide, high = x1 - x0, y1 - y0
    return {
        0: (left, high - top, right, high - bottom),
        90: (bottom, left, top, right),
        180: (wide - right, bottom, wide - left, top),
        270: (high - top, wide - right, high - bottom, wide - left),
    }[page.get_rotation()]


def _words(page: Any) -> list[list[tuple[str, list[tuple[float, float, float, float]]]]]:
    text = page.get_textpage()
    lines: list[list[tuple[str, list[Any]]]] = [[("", [])]]
    for index in range(text.count_chars()):
        char = text.get_text_range(index, 1)
        if char in "\r\n":
            lines.append([("", [])])
        elif char.isspace():
            lines[-1].append(("", []))
        else:
            word, boxes = lines[-1][-1]
            lines[-1][-1] = (word + char, [*boxes, _shown(page, text.get_charbox(index, loose=True))])
    return [found for line in lines if (found := [word for word in line if word[0]])]


def bbox_layout(command: list[str], **_options: Any) -> subprocess.CompletedProcess:
    """Answer ``pdftotext -bbox-layout -f N -l N PATH -`` as far as the application reads it."""
    assert command[:2] == ["pdftotext", "-bbox-layout"]
    with pypdfium2.PdfDocument(command[-2]) as pdf:
        lines = _words(pdf[int(command[3]) - 1])
    out = ["<doc>"]
    for line in lines:
        out.append("<line>")
        for word, boxes in line:
            left, top = min(one[0] for one in boxes), min(one[1] for one in boxes)
            right, bottom = max(one[2] for one in boxes), max(one[3] for one in boxes)
            out.append(f'<word xMin="{left}" yMin="{top}" xMax="{right}" yMax="{bottom}">{escape(word)}</word>')
        out.append("</line>")
    return subprocess.CompletedProcess(command, 0, "".join([*out, "</doc>"]).encode())
