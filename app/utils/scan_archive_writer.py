"""Build PDF/A-2u candidates from OCR geometry, without re-reading a source PDF."""

from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import groupby, pairwise
from math import ceil
from pathlib import Path
from statistics import median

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
    """Lossless RGB raster and OCR lines in reading order."""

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


@dataclass(frozen=True)
class _Box:
    """A selection rectangle in the raster's top-left coordinate system."""

    left: float
    top: float
    right: float
    bottom: float
    vertical: bool = False


def _line_boxes(lines: tuple[Line, ...]) -> list[_Box]:
    """Fit the typical word height and separate nearby rows in reading order."""
    boxes: list[_Box] = []
    for line in lines:
        left, right = min(w.left for w in line), max(w.right for w in line)
        top, bottom = min(w.top for w in line), max(w.bottom for w in line)
        if bottom - top > 3 * (right - left) and sum(len(word.text) for word in line) > 5:
            boxes.append(_Box(left, top, right, bottom, vertical=True))
            continue
        height = max(3, median(w.bottom - w.top for w in line))
        # A logo or a large stamp can inflate OCR height well beyond the
        # amount of readable text. Cap its aspect ratio to retain word spaces.
        average_width = (right - left) / len(" ".join(w.text for w in line))
        if height > 4 * average_width:
            height = max(3, 2 * average_width)
        middle = median((w.top + w.bottom) / 2 for w in line)
        boxes.append(_Box(left, middle - height / 2, right, middle + height / 2))

    for i in range(1, len(boxes)):
        previous, current = boxes[i - 1], boxes[i]
        if current.vertical or previous.vertical:
            if current.vertical and previous.vertical:
                overlap = min(previous.right, current.right) - max(previous.left, current.left)
                if overlap > 0.7 * (current.right - current.left):
                    boxes[i - 1] = replace(previous, right=previous.left + 0.55 * (previous.right - previous.left))
                    boxes[i] = replace(current, left=current.right - 0.55 * (current.right - current.left))
            continue
        if current.top >= previous.bottom or current.bottom <= previous.top:
            continue
        # Ascenders, descenders or neighbouring columns may overlap. Readers
        # otherwise combine two rows and silently remove the line break.
        edge = (max(previous.top, current.top) + min(previous.bottom, current.bottom)) / 2
        boxes[i - 1] = replace(previous, top=min(previous.top, edge - 12), bottom=edge - 7)
        boxes[i] = replace(current, top=edge + 7, bottom=max(current.bottom, edge + 12))
    # Tiny print touching a larger line needs enough separation for browser
    # readers to recognize the line break. Revisit after both rows are fitted.
    for i, (previous, current) in enumerate(pairwise(boxes)):
        if not (current.vertical or previous.vertical) and current.top >= previous.bottom:
            if current.bottom - current.top < (previous.bottom - previous.top) / 4:
                gap = (previous.bottom - previous.top) / 2
                boxes[i] = replace(previous, bottom=min(previous.bottom, current.top - gap))
    return boxes


def _literal_break(pdf: FPDF, text: str, x: float, y: float, size: float, stretch: float) -> None:
    """Preserve the visible hyphen instead of letting readers join the next word."""
    from fpdf.fonts import Glyph

    font = pdf.current_font
    if not font or font.ttfont.getGlyphOrder()[1] != ".null":
        raise ValueError("Font has no zero-advance glyph")
    # DejaVu Sans reserves glyph 1 for a zero-advance blank. Mapping it to
    # the explicit newline retains the literal hyphen in PDFium as well.
    line_break = font.subset.pick_glyph(Glyph(1, (10,), ".null", 0))
    codes = "".join(f"{font.subset.pick(ord(c)):04X}" for c in text)
    pdf._out(
        f"q BT /F{font.i} {size:.8f} Tf 3 Tr {stretch:.8f} 0 0 1 "
        f"{x:.7f} {pdf.h - y:.7f} Tm <{codes}{line_break:04X}> Tj ET Q"
    )


def _selection_runs(pdf: FPDF, line: Line, box: _Box, text: str) -> list[tuple[str, float, float]]:
    """Align the cursor with word boundaries without asking readers to infer spaces."""
    whole = [(text, box.left, box.right)]
    height = box.bottom - box.top
    if (
        len(line) < 2
        or text.endswith("-")
        # A steep baseline or an outlier can make a reader reorder the runs.
        or max(w.bottom for w in line) - min(w.top for w in line) > 1.5 * height
        or any(a.right > b.left for a, b in pairwise(line))
    ):
        return whole

    runs: list[tuple[str, float, float]] = []
    start, x = 0, box.left
    for index, (word, following) in enumerate(pairwise(line)):
        room = following.left - word.right
        # Keep close neighbours in one run. A separate position here can
        # make a reader drop the literal space or introduce another one.
        if room < max(4, height * 0.25):
            continue
        segment = " ".join(w.text for w in line[start : index + 1])
        advance = pdf.get_string_width(segment)
        if advance <= 0:
            continue
        gap = (word.right - x) * pdf.get_string_width(" ") / advance
        # Start up to two pixels before the ink to catch the leading edge.
        next_x = following.left - min(2, room / 4)
        runs.append((segment + " ", x, min(word.right + gap, next_x)))
        start, x = index + 1, next_x
    last = " ".join(w.text for w in line[start:])
    if pdf.get_string_width(last) <= 0:
        return whole
    runs.append((last, x, line[-1].right))
    return runs


def _draw_line(pdf: FPDF, line: Line, box: _Box, before_word: bool) -> None:
    scale = 72 / DPI
    text = " ".join(w.text for w in line)
    pdf.set_font("Archive", size=12)
    if not pdf.current_font or any(ord(char) not in pdf.current_font.cmap for char in text):
        raise ValueError("Missing Unicode glyph")
    height = box.right - box.left if box.vertical else box.bottom - box.top
    metrics = pdf.current_font.desc
    size = height * scale * 1000 / (metrics.ascent - metrics.descent)
    ascent = size * metrics.ascent / 1000
    pdf.set_font_size(size)
    pdf.set_stretching(100)
    # ActualText expresses the same Unicode sequence as the glyphs. It keeps
    # vertical text and separated columns together as a single logical line.
    if box.vertical:
        # Marginal text usually runs bottom-to-top. Use the actual word
        # sequence to detect the opposite direction when available.
        down = line[0].top < line[-1].top
        x = box.right * scale - ascent if down else box.left * scale + ascent
        y = (box.top if down else box.bottom) * scale
        actual = text.encode("utf-16-be").hex()
        pdf._out(f"/Span << /ActualText <FEFF{actual}> >> BDC")
        with pdf.rotation(-90 if down else 90, x=x, y=y):
            pdf.set_stretching(100 * (box.bottom - box.top) * scale / pdf.get_string_width(text))
            pdf.text(x, y, text)
        pdf._out("EMC")
        return
    baseline = box.top * scale + ascent
    width = box.right - box.left
    # Fit unusually wide column gaps separately to keep the columns together
    # without depending on readers to synthesize whitespace.
    columns = (
        width > 3 * len(text) * height
        and any(b.left - a.right > width / 3 for a, b in pairwise(line))
        and all(a.right <= b.left for a, b in pairwise(line))
    )
    chunks: list[tuple[str, float, float]]
    if columns:
        chunks = []
        for word, following in pairwise(line):
            gap = (word.right - word.left) * pdf.get_string_width(" ") / pdf.get_string_width(word.text)
            chunks.append((word.text + " ", word.left, min(word.right + gap, following.left)))
        chunks.append((line[-1].text, line[-1].left, line[-1].right))
        actual = text.encode("utf-16-be").hex()
        pdf._out(f"/Span << /ActualText <FEFF{actual}> >> BDC")
    else:
        chunks = _selection_runs(pdf, line, box, text)
    for part, x, end in chunks:
        pdf.set_stretching(100)
        stretch = (end - x) * scale / pdf.get_string_width(part)
        if before_word and part.endswith("-"):
            _literal_break(pdf, part, x * scale, baseline, size, stretch)
        else:
            pdf.set_stretching(100 * stretch)
            pdf.text(x * scale, baseline, part)
    if columns:
        pdf._out("EMC")


def _document() -> FPDF:
    pdf = FPDF(unit="pt", enforce_compliance=DocumentCompliance.PDFA_2U)
    pdf.alias_nb_pages(None)
    pdf.set_auto_page_break(False)
    pdf.add_font("Archive", fname=FONT)
    pdf.text_mode = TextMode.INVISIBLE
    return pdf


def _draw_lines(pdf: FPDF, lines: tuple[Line, ...]) -> None:
    for i, (line, box) in enumerate(zip(lines, _line_boxes(lines), strict=True)):
        before_word = i + 1 < len(lines) and lines[i + 1][0].text[0].isalpha()
        _draw_line(pdf, line, box, before_word)


def supported_text(text: str) -> bool:
    """Tell whether the font of the hidden text has every letter of *text*."""
    pdf = _document()
    pdf.set_font("Archive", size=12)
    return pdf.current_font is not None and all(ord(char) in pdf.current_font.cmap for char in text)


def direction(line: Line) -> int:
    """Tell whether a line reads to the right (0), down the page (1) or up the page (-1), as a note in the margin."""
    first, last = line[0], line[-1]
    if len(line) > 1:
        across = abs(first.left + first.right - last.left - last.right)
        down = last.top + last.bottom - first.top - first.bottom
        return 0 if abs(down) <= across else (1 if down > 0 else -1)
    return -1 if len(first.text) > 3 and first.bottom - first.top > 2 * (first.right - first.left) else 0


def turned_line(line: Line, way: int, width: int, height: int) -> Line:
    """Return *line*, which reads down (1) or up (-1) a page of this size, as it stands when the page is turned."""
    if way > 0:
        return tuple(Word(w.text, w.top, width - w.right, w.bottom, width - w.left) for w in line)
    return tuple(Word(w.text, height - w.bottom, w.left, height - w.top, w.right) for w in line)


def write_layer(pages: list[tuple[int, int, tuple[Line, ...]]], output: Path) -> None:
    """Write only the invisible text of pages, given as width, height and lines, to lay it over their pictures."""
    pdf = _document()
    for width, height, lines in pages:
        across, up = width * 72 / DPI, height * 72 / DPI
        pdf.add_page(format=(across, up))
        ways = [direction(line) for line in lines]
        _draw_lines(pdf, tuple(line for line, way in zip(lines, ways, strict=True) if not way))
        for way, matrix in ((1, f"0 -1 1 0 {across - up:.4f} {up:.4f} cm"), (-1, f"0 1 -1 0 {up:.4f} 0 cm")):
            turned = tuple(
                turned_line(line, way, width, height) for line, here in zip(lines, ways, strict=True) if here == way
            )
            if turned:
                with pdf.local_context():
                    pdf._out(matrix)
                    _draw_lines(pdf, turned)
    with output.open("xb") as target:
        pdf.output(target)


def write_candidate(pages: list[Page], output: Path) -> None:
    """Write an independent image PDF with embedded Unicode text in invisible rendering mode."""
    if not pages:
        raise ValueError("No pages")
    pdf = _document()
    for page in pages:
        if not page.lines:
            raise ValueError("No OCR text")
        width, height = page.width * 72 / DPI, page.height * 72 / DPI
        pdf.add_page(format=(width, height))
        pdf.image(str(page.image), x=0, y=0, w=width, h=height)
        _draw_lines(pdf, page.lines)
    with output.open("xb") as target:
        pdf.output(target)
