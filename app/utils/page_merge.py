"""Find single-page files that are pages of one document and propose merging them (#1394).

The opposite of the stack split (#1355): older scans sometimes hold one letter as several files, one page per
file. This module looks at single-page files of one owner that arrived close together through the same way in,
and proposes runs of them as one document, in page order. It only *proposes*: nothing here changes a file.

Signals, in the order a person would use them:

* page numbering across files ("Seite 1 von 3" ... "Seite 3 von 3"), the strongest signal,
* a first page that starts a letter and later pages that do not,
* the same letterhead on the pages,
* the closing ("Mit freundlichen Grüßen") on the last page only.

A run is only proposed when the files form a chain without a contradiction: a page that restarts the numbering,
starts a new letter under another letterhead, or follows a page that closed its letter ends the run. A run held
together by page numbering that is complete (1..n of n) gets a high confidence; a run held together only by the
weaker signals is proposed with a low confidence and always needs a person's look.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.utils.document_boundaries import PageSignals, _similarity, page_signals

#: Bump when the rules change so stored proposals can be recomputed.
MERGER_VERSION = 1
#: Most time between two files of one run (one scan batch, one mail, one watch-folder run).
MAX_GAP = timedelta(minutes=10)
#: Most files in one run (a letter with more pages than this is not a single-page scan batch).
MAX_RUN = 30
#: Confidence for a run whose pages are numbered 1..n of n without a gap.
NUMBERED_CONFIDENCE = 0.95
#: Confidence for a run held together by numbering that is not complete, or by letter signals only.
WEAK_CONFIDENCE = 0.6
#: Two letterheads with at least this similarity count as the same sender.
SAME_LETTERHEAD = 0.5


@dataclass(frozen=True)
class MergeCandidate:
    """One single-page file that may belong to a multi-file document."""

    file_id: int
    created_at: datetime
    group: tuple[Any, ...]
    text: str


@dataclass
class MergeProposal:
    """A run of files proposed as one document, in page order."""

    file_ids: list[int]
    confidence: float
    reasons: list[str] = field(default_factory=list)
    merger_version: int = MERGER_VERSION

    def to_dict(self) -> dict[str, Any]:
        """Serialise for storage and the API."""
        return asdict(self)


def _joins(prev: PageSignals, page: PageSignals, first: PageSignals) -> str | None:
    """Return why *page* continues the run that ends with *prev*, or None when it does not."""
    if page.blank or page.separator or prev.separator:
        return None
    if page.page_no is not None and prev.page_no is not None:
        same_total = page.page_total is None or prev.page_total in (None, page.page_total)
        if page.page_no == prev.page_no + 1 and same_total:
            return "page_numbering_continues"
        return None
    if page.page_no == 1:
        return None
    if prev.closing:
        return None
    similarity = _similarity(page.header, first.header)
    if page.letter_start_score >= 0.3 and (similarity is None or similarity < SAME_LETTERHEAD):
        return None
    if similarity is not None and similarity >= SAME_LETTERHEAD and page.letter_start_score < 0.3:
        return "same_letterhead_no_new_letter"
    return None


def _starts(page: PageSignals) -> bool:
    """Return whether *page* can be the first page of a run."""
    if page.blank or page.separator:
        return False
    if page.page_no is not None:
        return page.page_no == 1
    return page.letter_start_score >= 0.3 and not page.closing


def _confidence(pages: list[PageSignals], reasons: set[str]) -> float:
    numbered = [p.page_no for p in pages]
    total = pages[0].page_total
    complete = numbered == list(range(1, len(pages) + 1)) and (total is None or total == len(pages))
    if reasons == {"page_numbering_continues"} and complete:
        return NUMBERED_CONFIDENCE
    return WEAK_CONFIDENCE


def propose_merges(candidates: list[MergeCandidate]) -> list[MergeProposal]:
    """Return the runs of *candidates* that look like pages of one document; candidates may be in any order.

    Only candidates with the same ``group`` (owner, tenant, Tribe, privacy flag and way in) are ever merged, and
    only when each arrived at most :data:`MAX_GAP` after the one before.
    """
    by_group: dict[tuple[Any, ...], list[MergeCandidate]] = {}
    for item in candidates:
        by_group.setdefault(item.group, []).append(item)

    proposals: list[MergeProposal] = []
    for items in by_group.values():
        items.sort(key=lambda c: (c.created_at, c.file_id))
        signals = [page_signals(0, c.text) for c in items]
        index = 0
        while index < len(items):
            if not _starts(signals[index]):
                index += 1
                continue
            run = [index]
            reasons: set[str] = set()
            while run[-1] + 1 < len(items) and len(run) < MAX_RUN:
                nxt = run[-1] + 1
                if items[nxt].created_at - items[run[-1]].created_at > MAX_GAP:
                    break
                why = _joins(signals[run[-1]], signals[nxt], signals[run[0]])
                if why is None:
                    break
                reasons.add(why)
                run.append(nxt)
                if signals[nxt].page_total is not None and signals[nxt].page_no == signals[nxt].page_total:
                    break
            if len(run) > 1:
                pages = [signals[i] for i in run]
                proposals.append(
                    MergeProposal(
                        file_ids=[items[i].file_id for i in run],
                        confidence=_confidence(pages, reasons),
                        reasons=sorted(reasons),
                    )
                )
            index = run[-1] + 1
    return proposals
