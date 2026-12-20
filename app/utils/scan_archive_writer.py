"""Build PDF/A-2u candidates from OCR geometry, without re-reading a source PDF."""

from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import groupby, pairwise
from math import ceil
from pathlib import Path

from defusedxml.ElementTree import fromstring
from fpdf import FPDF
from fpdf.enums import DocumentCompliance, TextMode

FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
DPI = 300


@dataclass(frozen=True)
class Word:
    """An OCR token and its pixel rectangle on the rendered page."""

    text: str
    left: int
    top: int
    right: int
    bottom: int


Line = tuple[Word, ...]


@dataclass(frozen=True)
class Page:
    """Lossless RGB raster and horizontal lines in reading order."""

    image: Path
    width: int
    height: int
    lines: tuple[Line, ...]


def parse_tsv(tsv: str, width: int, height: int) -> tuple[Line, ...]:
    """Collect words by block, paragraph and line. Reject broken or missing geometry."""
    words: list[tuple[tuple[str, ...], Word]] = []
    for row in tsv.splitlines():
        fields = row.split("\t")
        if fields[0] != "5":
            continue
        if len(fields) != 12 or not fields[11].isprintable() or len(fields[11].split()) != 1:
            raise ValueError("Invalid OCR token")
        x, y, w, h = map(int, fields[6:10])
        if not (0 <= x < x + w <= width and 0 <= y < y + h <= height):
            raise ValueError("Invalid OCR bounds")
        words.append((tuple(fields[1:5]), Word(fields[11].strip(), x, y, x + w, y + h)))
    if not words:
        raise ValueError("Missing OCR words")
    return tuple(tuple(word for _, word in group) for _, group in groupby(words, key=lambda item: item[0]))


def embedded_layout(xml: bytes) -> list[tuple[int, int, tuple[Line, ...]]]:
    """Read Poppler's XHTML boxes from a completed OCRmyPDF pass in raster coordinates."""
    scale = DPI / 72
    layouts = []
    for page in fromstring(xml).findall(".//{*}page"):
        # Ignore floating-point noise around integer pixel boundaries.
        width = ceil(round(float(page.attrib["width"]) * scale, 6))
        height = ceil(round(float(page.attrib["height"]) * scale, 6))
        lines: list[Line] = []
        for line in page.findall(".//{*}line"):
            words = []
            for token in line.findall("{*}word"):
                text = token.text or ""
                left, top, right, bottom = (
                    round(float(token.attrib[key]) * scale) for key in ("xMin", "yMin", "xMax", "yMax")
                )
                if (
                    not text.isprintable()
                    or text.split() != [text]
                    or not (0 <= left < right <= width and 0 <= top < bottom <= height)
                ):
                    raise ValueError("Invalid embedded OCR token")
                words.append(Word(text, left, top, right, bottom))
            if words:
                lines.append(tuple(words))
        if not lines:
            raise ValueError("Missing embedded OCR words")
        layouts.append((width, height, tuple(lines)))
    return layouts


def _safe_change(before: str, after: str) -> bool:
    # Only common lowercase words with a single familiar OCR confusion. No
    # punctuation, identifiers, capitalized names, numbers or reordered words.
    if before == after:
        return True
    if after not in {"from", "with", "und", "dem", "mit", "vom", "zum", "wir", "am", "dans", "de", "du"}:
        return False
    return any(before.replace(bad, good, 1) == after for bad, good in (("rn", "m"), ("cl", "d"), ("vv", "w")))


def apply_corrections(pages: list[Page], suggested_text: str) -> list[Page]:
    """Use existing suggestions only when every edit in the line is safe and positions still align."""
    suggestions = [row.split() for row in suggested_text.splitlines() if row.strip()]
    if sum(len(page.lines) for page in pages) != len(suggestions):
        return pages
    rows = iter(suggestions)
    corrected = []
    for page in pages:
        lines: list[Line] = []
        for line in page.lines:
            tokens = next(rows)
            if len(tokens) == len(line) and all(
                _safe_change(word.text, token) for word, token in zip(line, tokens, strict=True)
            ):
                lines.append(tuple(replace(word, text=token) for word, token in zip(line, tokens, strict=True)))
            else:
                lines.append(line)
        corrected.append(replace(page, lines=tuple(lines)))
    return corrected


def page_text(page: Page) -> str:
    """The exact reading order, with actual spaces between words."""
    return "\n".join(" ".join(word.text for word in line) for line in page.lines)


def _draw_line(pdf: FPDF, line: Line) -> None:
    scale = 72 / DPI
    left, right = min(w.left for w in line), max(w.right for w in line)
    top, bottom = min(w.top for w in line), max(w.bottom for w in line)
    height = bottom - top
    text = " ".join(w.text for w in line)
    if any(a.left > b.left for a, b in pairwise(line)) or height > 3 * (right - left):
        raise ValueError("Unsupported reading direction")
    pdf.set_font("Archive", size=height * scale)
    if not pdf.current_font or any(ord(char) not in pdf.current_font.cmap for char in text):
        raise ValueError("Missing Unicode glyph")
    # Fit the font's full selection rectangle to the OCR line. A point size
    # equal to the ink height makes adjacent lines overlap in some viewers.
    metrics = pdf.current_font.desc
    size = height * scale * 1000 / (metrics.ascent - metrics.descent)
    baseline = top * scale + size * metrics.ascent / 1000
    pdf.set_font_size(size)
    # Keep ordinary lines intact for selection. Fit unusually wide column gaps
    # word by word without depending on readers to synthesize whitespace.
    columns = (right - left) > 3 * len(text) * height and any(
        b.left - a.right > (right - left) / 3 for a, b in pairwise(line)
    )
    chunks = [(text, left, right)]
    if columns:
        chunks = [
            (word.text + (" " if i + 1 < len(line) else ""), word.left, word.right) for i, word in enumerate(line)
        ]
    for part, x, end in chunks:
        pdf.set_stretching(100)
        pdf.set_stretching(100 * (end - x) * scale / pdf.get_string_width(part))
        pdf.text(x * scale, baseline, part)


def write_candidate(pages: list[Page], output: Path) -> None:
    """Write an independent image PDF with embedded Unicode text in invisible rendering mode."""
    if not pages:
        raise ValueError("No pages")
    pdf = FPDF(unit="pt", enforce_compliance=DocumentCompliance.PDFA_2U)
    pdf.alias_nb_pages(None)
    pdf.set_auto_page_break(False)
    pdf.add_font("Archive", fname=FONT)
    pdf.text_mode = TextMode.INVISIBLE
    for page in pages:
        if not page.lines:
            raise ValueError("No OCR text")
        width, height = page.width * 72 / DPI, page.height * 72 / DPI
        pdf.add_page(format=(width, height))
        pdf.image(str(page.image), x=0, y=0, w=width, h=height)
        for line in page.lines:
            _draw_line(pdf, line)
    with output.open("xb") as target:
        pdf.output(target)
