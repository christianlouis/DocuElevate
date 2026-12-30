"""Correct what the OCR read wrongly, in the hidden text of a scan and everywhere the text is used.

``FileRecord.text_corrections`` lists the lines a person corrected, with the page of the original they stand on. The
picture never changes: only the invisible text over it is written anew, with the same writer as the scan archive. Every
processing run reads the original again, so it applies the list again. A line that can no longer be found is marked
instead of guessed.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import pikepdf
from defusedxml.ElementTree import fromstring

from app.utils.page_turns import PageEdits, _drop_hidden_text
from app.utils.scan_archive_writer import DPI, Line, Word, direction, supported_text, turned_line, write_layer

logger = logging.getLogger(__name__)

MAX_LINE = 1000
#: Corrected lines of one document. Whoever needs more has a bad scan, not a bad word.
MAX_CORRECTIONS = 2000
_SECONDS = 40
_SCALE = DPI / 72
#: How far a line may have moved, as a part of the page, when the same text stands on the page more than once.
_NEAR = 0.05

Box = tuple[float, float, float, float]


class TextCorrectionError(ValueError):
    """The text cannot be corrected. ``reason`` is the last part of the translation key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Correction:
    """One line, as the OCR read it and as it is right.

    Attributes:
        page: Its page in the original, from 1.
        box: Left, top, right and bottom as parts of the page, where the line stood when it was corrected.
        lost: The last run did not find the line, so a person has to look at it.
        present: What the filed PDF still says there, until the correction is written into it.
    """

    page: int
    box: Box
    old: str
    new: str
    lost: bool = False
    present: str | None = None

    @property
    def plain(self) -> Correction:
        """The correction alone, for the history."""
        return replace(self, lost=False, present=None)

    @property
    def waiting(self) -> Correction:
        """What has to be done to the filed PDF."""
        return replace(self, old=self.old if self.present is None else self.present)

    def to_data(self) -> dict[str, Any]:
        """Return the JSON for the database and the history."""
        data: dict[str, Any] = {"page": self.page, "box": list(self.box), "old": self.old, "new": self.new}
        if self.lost:
            data["lost"] = True
        if self.present is not None:
            data["present"] = self.present
        return data

    @classmethod
    def from_data(cls, row: dict[str, Any]) -> Correction:
        """Read what :meth:`to_data` wrote."""
        left, top, right, bottom = row["box"]
        box = (left, top, right, bottom)
        return cls(int(row["page"]), box, row["old"], row["new"], row.get("lost") is True, row.get("present"))


@dataclass(frozen=True)
class TextPage:
    """The hidden lines of one page in reading order, in pixels at 300 dpi of the page as it is shown."""

    width: int
    height: int
    lines: tuple[Line, ...]
    #: False when the page has text of its own, which belongs to the document.
    can_correct: bool

    def box(self, line: Line) -> Box:
        """Where *line* stands, as parts of the page."""
        return (
            round(min(word.left for word in line) / self.width, 4),
            round(min(word.top for word in line) / self.height, 4),
            round(max(word.right for word in line) / self.width, 4),
            round(max(word.bottom for word in line) / self.height, 4),
        )


def tidy(text: str) -> str:
    """Return *text* with one space between words."""
    return " ".join(text.split())


def line_text(line: Line) -> str:
    """The words of *line* with one space between them."""
    return " ".join(word.text for word in line)


def stored_corrections(record: Any) -> list[Correction]:
    """Return the corrected lines of *record*."""
    raw = getattr(record, "text_corrections", None)
    if not isinstance(raw, str):
        return []
    try:
        return [Correction.from_data(row) for row in json.loads(raw)]
    except (KeyError, TypeError, ValueError):
        return []


def to_json(corrections: Iterable[Correction]) -> str | None:
    """Return what belongs in the database."""
    rows = [correction.to_data() for correction in corrections]
    return json.dumps(rows, ensure_ascii=False) if rows else None


# --- reading --------------------------------------------------------------------------------------------------------


def _shows_text(content: Any, mode: int = 0, *, depth: int = 0) -> bool:
    """Tell whether a page or form writes visible text."""
    if depth > 5:
        return True
    resources = content.resources if isinstance(content, pikepdf.Page) else content.get("/Resources", None)
    forms = resources.get("/XObject", None) if resources is not None else None
    saved: list[int] = []
    for instruction in pikepdf.parse_content_stream(content):
        operator = str(instruction.operator)
        if operator == "q":
            saved.append(mode)
        elif operator == "Q" and saved:
            mode = saved.pop()
        elif operator == "Tr":
            mode = int(instruction.operands[0])
        elif operator == "Do" and forms is not None:
            form = forms.get(str(instruction.operands[0]), None)
            if form is not None and form.get("/Subtype", None) == "/Form" and _shows_text(form, mode, depth=depth + 1):
                return True
        elif operator in ("Tj", "TJ", "'", '"') and mode not in (3, 7):
            return True
    return False


def _size(page: pikepdf.Page) -> tuple[float, float]:
    """Width and height in points of the page as it is shown."""
    x0, y0, x1, y1 = (float(value) for value in page.mediabox)
    width, height = abs(x1 - x0), abs(y1 - y0)
    return (height, width) if int(page.obj.get("/Rotate", 0)) % 180 else (width, height)


def _word(token: Any, width: int, height: int) -> Word | None:
    text = "".join(char for char in token.text or "" if char.isprintable()).strip()
    left, right = sorted(round(float(token.attrib[key]) * _SCALE) for key in ("xMin", "xMax"))
    top, bottom = sorted(round(float(token.attrib[key]) * _SCALE) for key in ("yMin", "yMax"))
    left, top = min(max(left, 0), width - 1), min(max(top, 0), height - 1)
    if not text:
        return None
    return Word(text, left, top, min(max(right, left + 1), width), min(max(bottom, top + 1), height))


def read_page(path: str | Path, number: int) -> TextPage:
    """Read the lines of page *number*, from 1."""
    try:
        with pikepdf.open(path) as pdf:
            if not 1 <= number <= len(pdf.pages):
                raise TextCorrectionError("no_page")
            page = pdf.pages[number - 1]
            points = _size(page)
            try:
                can_correct = not _shows_text(page)
            except (pikepdf.PdfError, AttributeError, IndexError, TypeError, ValueError):
                can_correct = False
    except pikepdf.PasswordError:
        raise TextCorrectionError("password") from None
    except pikepdf.PdfError:
        raise TextCorrectionError("unreadable") from None
    command = ["pdftotext", "-bbox-layout", "-f", str(number), "-l", str(number), str(path), "-"]
    try:
        xml = subprocess.run(command, check=True, capture_output=True, timeout=_SECONDS).stdout  # noqa: S603
        found = fromstring(re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b"", xml)).iterfind(".//{*}line")
    except (OSError, subprocess.SubprocessError, SyntaxError, ValueError):
        raise TextCorrectionError("unreadable") from None
    width, height = (max(1, round(value * _SCALE)) for value in points)
    lines = []
    for row in found:
        line = tuple(word for token in row.iterfind("{*}word") if (word := _word(token, width, height)))
        if line:
            lines.append(line)
    return TextPage(width, height, tuple(lines), can_correct)


# --- changing a line ------------------------------------------------------------------------------------------------


def replace_text(line: Line, text: str) -> Line:
    """Put the words of *text* where the words of *line* stood. New words share the place of those they replace."""
    if way := direction(line):
        # A line down is a line up of the turned page, and the other way round.
        return turned_line(replace_text(turned_line(line, way, 0, 0), text), -way, 0, 0)
    before, after = [word.text for word in line], text.split()
    words: list[Word] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if tag == "equal":
            words.extend(line[i1:i2])
        elif i2 - i1 == j2 - j1:
            words.extend(replace(word, text=new) for word, new in zip(line[i1:i2], after[j1:j2], strict=True))
        elif j1 < j2:
            new = after[j1:j2]
            span = line[i1:i2]
            if not span and i1:  # only new words: they share the place of the word before them
                new, span = [words.pop().text, *new], line[i1 - 1 : i1]
            elif not span:  # or of the first word, which follows in the next step
                span = line[:1]
            whole = Word(
                "",
                min(word.left for word in span),
                min(word.top for word in span),
                max(word.right for word in span),
                max(word.bottom for word in span),
            )
            words.extend(_spread(new, whole))
    return tuple(words)


def _spread(texts: list[str], place: Word) -> list[Word]:
    """Share *place* between *texts* by their length, with a gap of one letter between them."""
    letters = len(" ".join(texts))
    step = (place.right - place.left) / letters
    words, at = [], 0
    for text in texts:
        left = place.left + round(at * step)
        right = place.left + round((at + len(text)) * step)
        words.append(replace(place, text=text, left=left, right=max(right, left + 1)))
        at += len(text) + 1
    return words


def _distance(one: Box, other: Box) -> float:
    return max(abs((one[0] + one[2]) - (other[0] + other[2])) / 2, abs((one[1] + one[3]) - (other[1] + other[3])) / 2)


def _find(page: TextPage, lines: list[Line], correction: Correction, text: str) -> int | None:
    """Return the line that reads *text*. Of several, only one that stands where the correction was made."""
    places = {index: page.box(line) for index, line in enumerate(lines) if line and tidy(line_text(line)) == text}
    if len(places) == 1:
        return next(iter(places))
    near = [index for index, box in places.items() if _distance(box, correction.box) <= _NEAR]
    return min(near, key=lambda index: _distance(places[index], correction.box)) if near else None


def _find_words(page: TextPage, lines: list[Line], correction: Correction, text: str) -> list[tuple[int, int]] | None:
    """Return line and place of the words that read *text* where the correction was made.

    Once a page was written again, readers may break its lines elsewhere, and the next run brings the first lines
    back. So the words may be a part of one line, or stand in several pieces of one row.
    """
    wanted = text.split()
    if not wanted:
        return None
    left, top, right, bottom = correction.box
    slack = (bottom - top) / 4
    row = []
    for index, line in enumerate(lines):
        for place, word in enumerate(line):
            box = page.box((word,))
            across, down = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            if left - _NEAR <= across <= right + _NEAR and top - slack <= down <= bottom + slack:
                row.append((index, place))
    row.sort(key=lambda at: lines[at[0]][at[1]].left)
    found = []
    for chain in ([(index, place) for place in range(len(line))] for index, line in enumerate(lines)):
        found.extend(chain[at : at + len(wanted)] for at in range(len(chain) - len(wanted) + 1))
    found.extend(row[at : at + len(wanted)] for at in range(len(row) - len(wanted) + 1))
    best = None
    for run in found:
        words = tuple(lines[index][place] for index, place in run)
        if [word.text for word in words] == wanted:
            away = _distance(page.box(words), correction.box)
            if away <= _NEAR and (best is None or away < best[0]):
                best = (away, run)
    return best[1] if best else None


def _replace_words(lines: list[Line], run: list[tuple[int, int]], text: str) -> None:
    """Put *text* in the place of the words at *run*, which end up in the line of the first of them."""
    first, start = run[0]
    new = replace_text(tuple(lines[index][place] for index, place in run), text)
    before = sum(1 for place in range(start) if (first, place) not in run)
    gone = set(run)
    for index in {index for index, _ in run}:
        lines[index] = tuple(word for place, word in enumerate(lines[index]) if (index, place) not in gone)
    lines[first] = (*lines[first][:before], *new, *lines[first][before:])


def correct_page(page: TextPage, corrections: list[Correction]) -> tuple[TextPage, list[Correction], list[Correction]]:
    """Return *page* with the corrections, those that were made, and those whose line is not there."""
    lines = list(page.lines)
    made, lost = [], []
    for correction in corrections:
        index = _find(page, lines, correction, correction.old)
        if index is not None:
            lines[index] = replace_text(lines[index], correction.new)
            made.append(correction)
        elif run := _find_words(page, lines, correction, correction.old):
            _replace_words(lines, run, correction.new)
            made.append(correction)
        elif not correction.new or (
            _find(page, lines, correction, correction.new) is None
            and _find_words(page, lines, correction, correction.new) is None
        ):
            lost.append(correction)
    return replace(page, lines=tuple(line for line in lines if line)), made, lost


def undone(correction: Correction) -> Correction:
    """The correction that takes *correction* back."""
    return replace(correction, old=correction.new, new=correction.old, lost=False)


def correct_text(text: str, corrections: Iterable[Correction]) -> str:
    """Make the same corrections in the text of the document, which may come from another OCR engine."""
    for correction in corrections:
        text = _correct_line(text, correction.old, correction.new)
    return text


def _pattern(words: list[str]) -> re.Pattern[str]:
    return re.compile(r"(?<!\S)" + r"\s+".join(re.escape(word) for word in words) + r"(?!\S)")


def _correct_line(text: str, old: str, new: str) -> str:
    before, after = old.split(), new.split()
    if not before:
        return text
    whole = _pattern(before)
    if whole.search(text):
        return whole.sub(lambda _: new, text, count=1)
    if after and _pattern(after).search(text):
        return text
    # Another engine broke the line elsewhere or read its other words differently. Look for the changed words together
    # with a word next to them, because the same number may stand elsewhere and be right there.
    missing = False
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        for left, right in ((1, 1), (1, 0), (0, 1)):
            if (left and not i1) or (right and i2 == len(before)):
                continue
            around = _pattern(before[i1 - left : i2 + right])
            if len(around.findall(text)) == 1:
                put = " ".join([*before[i1 - left : i1], *after[j1:j2], *before[i2 : i2 + right]])
                text = around.sub(lambda _, put=put: put, text)  # type: ignore[misc]
                break
        else:
            missing = missing or j1 < j2
    # The search has to find the right words in any case.
    return f"{text.rstrip()}\n{new}" if missing else text


# --- writing --------------------------------------------------------------------------------------------------------


def check_text(text: str) -> None:
    """Raise when the hidden text cannot hold *text*."""
    if len(text) > MAX_LINE or not text.isprintable():
        raise TextCorrectionError("bad_text")
    if not supported_text(text):
        raise TextCorrectionError("bad_letter")


def _write(path: str, pages: dict[int, TextPage]) -> None:
    """Replace the hidden text of *pages* (from 1) in the PDF *path*, once the new file is complete."""
    with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as directory:
        layer, corrected = Path(directory, "layer.pdf"), Path(directory, "corrected.pdf")
        numbers = sorted(pages)
        write_layer([(pages[n].width, pages[n].height, pages[n].lines) for n in numbers], layer)
        with pikepdf.open(path) as pdf, pikepdf.open(layer) as texts:
            for number, text in zip(numbers, texts.pages, strict=True):
                page = pikepdf.Page(pdf.pages[number - 1])
                _drop_hidden_text(pdf, page, 0)
                if pages[number].lines:
                    page.add_overlay(text, pikepdf.Rectangle(page.mediabox))
            pdf.save(corrected)
        os.replace(corrected, path)


def original_page(edits: PageEdits | None, shown: int) -> int:
    """Return which page of the original stands at place *shown*."""
    if edits is None or not 1 <= shown <= len(edits.pages):
        return shown
    return edits.pages[shown - 1].page


def shown_page(edits: PageEdits | None, page: int) -> int | None:
    """Return where *page* of the original stands, or ``None`` when it was left out."""
    if edits is None:
        return page
    return next((place for place, edit in enumerate(edits.pages, start=1) if edit.page == page), None)


def apply_corrections(
    path: str, text: str, corrections: list[Correction], edits: PageEdits | None
) -> tuple[str, list[Correction]]:
    """Correct the PDF *path* and its *text*. Return the text and those corrections whose line is not there.

    When the PDF cannot be written, the text is corrected all the same.
    """
    by_page: dict[int, list[Correction]] = {}
    for correction in corrections:
        by_page.setdefault(correction.page, []).append(correction)
    changed: dict[int, TextPage] = {}
    done: list[Correction] = []
    lost: list[Correction] = []
    for number, wanted in by_page.items():
        place = shown_page(edits, number)
        if place is None:
            continue  # the page was left out; the correction counts again when it comes back
        try:
            page = read_page(path, place)
        except TextCorrectionError:
            page = None
        if page is None or not page.can_correct:
            lost.extend(wanted)
            continue
        page, made, missing = correct_page(page, wanted)
        lost.extend(missing)
        done.extend(made)
        if made:
            changed[place] = page
    # Only what was wrong here: the old words may stand elsewhere and be right there.
    text = correct_text(text, done)
    if changed:
        try:
            _write(path, changed)
        except (OSError, RuntimeError, ValueError, pikepdf.PdfError) as error:
            logger.warning("Could not write the corrected text layer (%s)", type(error).__name__)
    return text, lost


def settle(corrections: Iterable[Correction], lost: Iterable[Correction]) -> list[Correction]:
    """Return the list once everything was written, with the *lost* ones marked and without those taken back."""
    missing = {correction.plain for correction in lost}
    return [replace(one.plain, lost=one.plain in missing) for one in corrections if one.old != one.new]


def add_corrections(known: list[Correction], new: Iterable[Correction]) -> list[Correction]:
    """Add *new* to *known*. Correcting a line again changes the entry it has."""
    result = list(known)
    for correction in new:
        if correction.new == correction.old:
            continue
        for index, before in enumerate(result):
            same_place = before.page == correction.page and _distance(before.box, correction.box) <= _NEAR / 2
            if same_place and before.new == correction.old and not before.lost:
                present = before.new if before.present is None else before.present
                result[index] = Correction(before.page, correction.box, before.old, correction.new, present=present)
                break
        else:
            result.append(replace(correction, present=correction.old))
    return result
