"""Detect document boundaries inside a multi-letter scan (issue #1355).

A batch scan often holds several letters in one PDF. This module looks at the
text of each page and proposes where one document ends and the next begins.
It only *proposes*: nothing here changes a file or a database row.

Detection is deterministic and cheap. It uses signals that a person would use
when sorting a stack of paper:

* explicit separator sheets ("Trennblatt", "separator sheet", patch codes),
* page numbering that restarts ("Seite 1 von 3") or continues ("Seite 2 von 3"),
* the start of a letter (salutation, subject line, address block, date line),
* the end of a letter on the previous page ("Mit freundlichen Grüßen"),
* a change of letterhead between the current document and the new page.

Each page after the first gets a score. A high score is a boundary, a low score
is a continuation, and a score in between is *ambiguous*. Ambiguous pages are
the only ones a later step may send to the AI, working from the OCR text that
already exists. Blank pages (often the empty back side of a duplex scan) are
never a boundary on their own and are left out of every part.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Bump when the rules change so stored proposals can be recomputed.
DETECTOR_VERSION = 3

BOUNDARY_THRESHOLD = 0.5
CONTINUATION_THRESHOLD = 0.15
BLANK_PAGE_MAX_CHARS = 25
MAX_PAGES = 300
MAX_CHARS_PER_PAGE = 6000

_SEPARATOR_RE = re.compile(
    r"\b(trennblatt|trennseite|separator\s+(sheet|page)|patch\s*[-_ ]?(code|t|ii)\b|document\s+separator)",
    re.IGNORECASE,
)
_PAGE_OF_RE = re.compile(
    r"\b(?:seite|page|blatt|pg\.?)\s*(\d{1,3})\s*(?:von|of|/)\s*(\d{1,3})\b",
    re.IGNORECASE,
)
_PAGE_ONLY_RE = re.compile(r"(?:^|\n)\s*-?\s*(?:seite|page)\s+(\d{1,3})\s*-?\s*(?:$|\n)", re.IGNORECASE)
# "Stand: 16.01.2025  Seite 1": the number ends a header or footer line that holds something else too. It must be set
# off from it, because running text ends a line with "siehe Seite 4" as well.
_PAGE_AT_LINE_END_RE = re.compile(r"(?:\s{2}|\t|[|·•–—-]\s?|\d\s)(?:seite|page)\s+(\d{1,3})\s*-?\s*$", re.IGNORECASE)
_PAGE_NUMBER_LINES = 5
_SALUTATION_RE = re.compile(
    r"^\s*(sehr\s+geehrte[rs]?|liebe[rs]?\s+\w+|guten\s+tag|hallo\s+\w+|dear\s+\w+|"
    r"to\s+whom\s+it\s+may\s+concern|ladies\s+and\s+gentlemen|madame?,?|monsieur)",
    re.IGNORECASE | re.MULTILINE,
)
_SUBJECT_RE = re.compile(
    r"^\s*(betreff|betr\.|subject|re:|ihr\s+zeichen|unser\s+zeichen|ihre\s+nachricht|"
    r"kundennummer|kunden-nr\.?|rechnungsnummer|rechnung\s+nr\.?|vertragsnummer|aktenzeichen|"
    r"invoice\s+(no|number)|account\s+number)",
    re.IGNORECASE | re.MULTILINE,
)
_POSTCODE_RE = re.compile(r"(?:^|\n)\s*(?:D-)?\d{5}\s+[A-ZÄÖÜ][\wäöüß.\- ]{2,}", re.MULTILINE)
_DATE_RE = re.compile(
    r"\b(\d{1,2}\.\s?\d{1,2}\.\s?(19|20)\d{2}|\d{1,2}\.\s+(januar|februar|märz|maerz|april|mai|juni|juli|august|"
    r"september|oktober|november|dezember)\s+(19|20)\d{2}|(january|february|march|april|may|june|july|august|"
    r"september|october|november|december)\s+\d{1,2},\s+(19|20)\d{2})\b",
    re.IGNORECASE,
)
_CLOSING_RE = re.compile(
    r"(mit\s+freundlichen\s+gr(ü|ue)(ß|ss)en|freundliche\s+gr(ü|ue)(ß|ss)e|viele\s+gr(ü|ue)(ß|ss)e|"
    r"beste\s+gr(ü|ue)(ß|ss)e|hochachtungsvoll|kind\s+regards|best\s+regards|yours\s+(sincerely|faithfully)|"
    r"sincerely,|cordialement|dieses\s+schreiben\s+wurde\s+maschinell\s+erstellt)",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[a-zäöüß]{3,}", re.IGNORECASE)


@dataclass
class PageSignals:
    """Signals found on one page."""

    index: int
    char_count: int
    blank: bool = False
    separator: bool = False
    page_no: int | None = None
    page_total: int | None = None
    salutation: bool = False
    subject_line: bool = False
    address_block: bool = False
    date_line: bool = False
    closing: bool = False
    header: frozenset[str] = field(default_factory=frozenset)

    @property
    def letter_start_score(self) -> float:
        """How much this page looks like the first page of a letter (0 to 0.6)."""
        score = 0.0
        if self.salutation:
            score += 0.3
        if self.subject_line:
            score += 0.15
        if self.address_block:
            score += 0.1
        if self.date_line:
            score += 0.05
        return score


@dataclass
class Boundary:
    """The decision for one page: does a new document start here?"""

    page: int  # zero-based page index
    score: float
    decision: str  # "boundary", "continuation" or "ambiguous"
    reasons: list[str]


@dataclass
class ProposedPart:
    """One proposed document: an inclusive, zero-based page range."""

    start_page: int
    end_page: int
    pages: list[int]
    reason: str
    confidence: float


@dataclass
class SplitProposal:
    """The result of :func:`propose_split` for one PDF."""

    page_count: int
    parts: list[ProposedPart]
    boundaries: list[Boundary]
    skipped_pages: list[int]
    confidence: float
    needs_review: bool
    detector_version: int = DETECTOR_VERSION

    @property
    def part_count(self) -> int:
        """Number of proposed documents."""
        return len(self.parts)

    @property
    def is_split(self) -> bool:
        """True when more than one document was found."""
        return len(self.parts) > 1

    @property
    def ambiguous_pages(self) -> list[int]:
        """Pages where the deterministic signals disagree."""
        return [b.page for b in self.boundaries if b.decision == "ambiguous"]

    def to_dict(self) -> dict[str, Any]:
        """Serialise for storage and the API (page numbers stay zero-based)."""
        return {
            "detector_version": self.detector_version,
            "page_count": self.page_count,
            "part_count": self.part_count,
            "confidence": round(self.confidence, 3),
            "needs_review": self.needs_review,
            "skipped_pages": self.skipped_pages,
            "ambiguous_pages": self.ambiguous_pages,
            "parts": [asdict(p) for p in self.parts],
            "boundaries": [asdict(b) for b in self.boundaries if b.decision != "continuation" or b.reasons],
        }


def _header_tokens(text: str) -> frozenset[str]:
    """Normalised words from the top of a page, used to compare letterheads."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    top = " ".join(lines[:4]).lower()
    return frozenset(_WORD_RE.findall(top))


def _page_number_in_margin(text: str) -> int | None:
    """Return the page number at the end of one of the first or last lines of a page, if there is one."""
    lines = [line for line in text.splitlines() if line.strip()]
    margin = lines[:_PAGE_NUMBER_LINES] + lines[_PAGE_NUMBER_LINES:][-_PAGE_NUMBER_LINES:]
    for line in margin:
        if match := _PAGE_AT_LINE_END_RE.search(line):
            return int(match.group(1))
    return None


def _top(text: str, fraction: float) -> str:
    """Return roughly the first *fraction* of the page's text (at least 400 characters)."""
    keep = max(400, int(len(text) * fraction))
    return text[:keep]


def _bottom(text: str, fraction: float) -> str:
    """Return roughly the last *fraction* of the page's text (at least 400 characters)."""
    keep = max(400, int(len(text) * fraction))
    return text[-keep:]


def page_signals(index: int, text: str) -> PageSignals:
    """Extract the boundary signals from one page's text."""
    text = (text or "")[:MAX_CHARS_PER_PAGE]
    stripped = re.sub(r"\s+", "", text)
    signals = PageSignals(index=index, char_count=len(stripped))
    if len(stripped) <= BLANK_PAGE_MAX_CHARS:
        signals.blank = True
        signals.separator = bool(_SEPARATOR_RE.search(text))
        return signals
    if len(stripped) < 400 and _SEPARATOR_RE.search(text):
        signals.separator = True
        return signals

    match = _PAGE_OF_RE.search(text)
    if match:
        number, total = int(match.group(1)), int(match.group(2))
        if 1 <= number <= total:
            signals.page_no, signals.page_total = number, total
    else:
        only = _PAGE_ONLY_RE.search(text)
        if only:
            signals.page_no = int(only.group(1))
        else:
            signals.page_no = _page_number_in_margin(text)

    upper = _top(text, 0.6)
    signals.salutation = bool(_SALUTATION_RE.search(upper))
    signals.subject_line = bool(_SUBJECT_RE.search(_top(text, 0.5)))
    signals.address_block = bool(_POSTCODE_RE.search(_top(text, 0.4)))
    signals.date_line = bool(_DATE_RE.search(_top(text, 0.4)))
    signals.closing = bool(_CLOSING_RE.search(_bottom(text, 0.5)))
    signals.header = _header_tokens(text)
    return signals


def _similarity(a: frozenset[str], b: frozenset[str]) -> float | None:
    """Jaccard similarity of two token sets, or ``None`` when either is too small."""
    if len(a) < 3 or len(b) < 3:
        return None
    return len(a & b) / len(a | b)


def _score_page(page: PageSignals, prev: PageSignals, part_first: PageSignals, after_separator: bool) -> Boundary:
    """Score whether *page* starts a new document."""
    score = 0.0
    reasons: list[str] = []

    if after_separator:
        score += 0.9
        reasons.append("separator_sheet")

    if page.page_no is not None:
        if page.page_no == 1:
            score += 0.45
            reasons.append("page_numbering_restarts")
            if prev.page_no is not None and prev.page_no > 1:
                score += 0.15  # the document before was numbered too, so this is not a stray "page 1"
        elif prev.page_no is not None and page.page_no == prev.page_no + 1:
            if page.page_total is None or prev.page_total in (None, page.page_total):
                score -= 0.8
                reasons.append("page_numbering_continues")
        elif page.page_no > 1:
            score -= 0.4
            reasons.append("page_number_not_first")

    start = page.letter_start_score
    if start:
        score += start
        reasons.append("letter_start")

    if prev.closing:
        score += 0.2
        reasons.append("previous_page_closes_letter")

    # A letterhead repeated on every page often carries a postcode, a date or a
    # customer number, which would otherwise look like a new letter.
    similarity = _similarity(page.header, part_first.header)
    if similarity is not None and start > 0:
        if similarity < 0.25 and start >= 0.3:
            score += 0.15
            reasons.append("letterhead_changes")
        elif similarity > 0.7 and page.page_no != 1:
            score -= 0.15
            reasons.append("same_letterhead")

    score = max(-1.0, min(1.5, score))
    if score >= BOUNDARY_THRESHOLD:
        decision = "boundary"
    elif score <= CONTINUATION_THRESHOLD:
        decision = "continuation"
    else:
        decision = "ambiguous"
    return Boundary(page=page.index, score=round(score, 3), decision=decision, reasons=reasons)


def _certainty(boundary: Boundary) -> float:
    """Map a score to a 0..1 certainty for its decision."""
    if boundary.decision == "boundary":
        return min(1.0, 0.6 + (boundary.score - BOUNDARY_THRESHOLD))
    if boundary.decision == "continuation":
        return min(1.0, 0.6 + (CONTINUATION_THRESHOLD - boundary.score))
    middle = (BOUNDARY_THRESHOLD + CONTINUATION_THRESHOLD) / 2
    return max(0.0, 0.5 - abs(boundary.score - middle))


def propose_separator_split(
    page_texts: list[str],
    extra_separators: set[int] | None = None,
    *,
    keep_empty_pages: bool = False,
) -> SplitProposal | None:
    """Split only at separator sheets, when the scan contains any.

    A separator sheet is an explicit instruction from the person who scanned the
    stack, so it wins over every heuristic: the documents are exactly the runs of
    pages between separator sheets. Separator sheets and blank pages at the edges
    of a run are left out. Returns ``None`` when the scan has no separator sheet.

    Args:
        page_texts: Text of each page, in order.
        extra_separators: Zero-based pages that are separator sheets whatever their
            text says, e.g. pages with a separator QR code.
        keep_empty_pages: Keep pages without text instead of treating them as blank.
            Used when the scan has no text at all, so "no text" says nothing about
            a page being empty.
    """
    signals = [page_signals(i, t) for i, t in enumerate(page_texts)]
    for page in signals:
        if extra_separators and page.index in extra_separators:
            page.separator = True
        if keep_empty_pages:
            page.blank = False
    if not any(page.separator for page in signals):
        return None
    parts: list[ProposedPart] = []
    skipped: list[int] = []
    run: list[PageSignals] = []

    def close_run() -> None:
        content = [page for page in run if not page.blank]
        if content:
            start, end = content[0].index, content[-1].index
            parts.append(
                ProposedPart(
                    start_page=start,
                    end_page=end,
                    pages=[page.index for page in content],
                    reason="separator_sheet" if parts or signals[0].separator else "first_page",
                    confidence=1.0,
                )
            )
        run.clear()

    for page in signals:
        if page.separator:
            skipped.append(page.index)
            close_run()
            continue
        if page.blank:
            skipped.append(page.index)
        run.append(page)
    close_run()
    return SplitProposal(
        page_count=len(page_texts),
        parts=parts,
        boundaries=[],
        skipped_pages=skipped,
        confidence=1.0,
        needs_review=False,
    )


def propose_split(page_texts: list[str], *, review_below: float = 0.7) -> SplitProposal:
    """Propose how to split a PDF, given the text of each page.

    Ambiguous pages are treated as continuations for the proposed parts (the
    safe choice: an unsplit document loses nothing) and mark the proposal as
    needing review.

    Args:
        page_texts: Text of each page, in order.
        review_below: Proposals with a lower overall confidence need review.

    Returns:
        A :class:`SplitProposal`. ``is_split`` is False for a single document.
    """
    signals = [page_signals(i, t) for i, t in enumerate(page_texts)]
    boundaries: list[Boundary] = []
    skipped: list[int] = []
    parts: list[ProposedPart] = []
    current: list[int] = []
    current_reason = "first_page"
    current_conf = 1.0
    part_first: PageSignals | None = None
    prev: PageSignals | None = None
    after_separator = False

    def close_part() -> None:
        if current:
            parts.append(
                ProposedPart(
                    start_page=current[0],
                    end_page=current[-1],
                    pages=list(current),
                    reason=current_reason,
                    confidence=round(current_conf, 3),
                )
            )

    for page in signals:
        if page.separator:
            skipped.append(page.index)
            after_separator = True
            continue
        if page.blank:
            skipped.append(page.index)
            continue
        if prev is None or part_first is None:
            current = [page.index]
            current_reason = "separator_sheet" if after_separator else "first_page"
            part_first = page
            prev = page
            after_separator = False
            continue

        boundary = _score_page(page, prev, part_first, after_separator)
        boundaries.append(boundary)
        after_separator = False
        if boundary.decision == "boundary":
            close_part()
            current = [page.index]
            current_reason = ", ".join(boundary.reasons)
            current_conf = _certainty(boundary)
            part_first = page
        else:
            current.append(page.index)
        prev = page

    close_part()

    certainties = [_certainty(b) for b in boundaries]
    confidence = min(certainties) if certainties else 1.0
    needs_review = any(b.decision == "ambiguous" for b in boundaries) or (len(parts) > 1 and confidence < review_below)
    return SplitProposal(
        page_count=len(page_texts),
        parts=parts,
        boundaries=boundaries,
        skipped_pages=skipped,
        confidence=confidence,
        needs_review=needs_review,
    )


def extract_page_texts(pdf_path: str, max_pages: int = MAX_PAGES) -> list[str]:
    """Return the text layer of each page of *pdf_path*.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If the PDF has more than *max_pages* pages.
    """
    from pypdf import PdfReader

    if not os.path.exists(pdf_path):
        raise FileNotFoundError(pdf_path)
    reader = PdfReader(pdf_path)
    if len(reader.pages) > max_pages:
        raise ValueError(f"too_many_pages:{len(reader.pages)}")
    texts: list[str] = []
    for page in reader.pages:
        try:
            texts.append((page.extract_text() or "")[:MAX_CHARS_PER_PAGE])
        except Exception:  # noqa: BLE001 - one unreadable page must not stop the scan
            logger.debug("Could not extract text from a page of %s", os.path.basename(pdf_path))
            texts.append("")
    return texts
