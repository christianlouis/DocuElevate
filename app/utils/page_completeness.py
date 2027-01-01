"""Detect incomplete scans and complete rescans that replace them (issue #1399).

A letter scanned with a missing page (the feeder skipped a sheet) is usually
scanned again. Both versions then stay in the archive, because the bytes differ
and the SHA-256 duplicate check never matches.

This module does two things, both deterministic and cheap:

* :func:`check_completeness` reads the page numbering ("Seite 2 von 3",
  "Page 2 of 3") from the text of each page and says whether pages are missing.
* :func:`find_superseded` looks for an older incomplete file of the same owner
  that a new, complete scan replaces: same sender, same document date or
  reference, and the old text largely contained in the new one.

Marking a file as superseded never deletes it. The old file leaves the
documents list, search and delivery, shows up in the "Ersetzt durch Neuscan"
list and can be restored with :func:`restore_superseded`.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models import FileRecord
from app.utils.document_boundaries import PageSignals, page_signals

logger = logging.getLogger(__name__)

COMPLETE = "complete"
INCOMPLETE = "incomplete"
UNKNOWN = "unknown"

# Page totals above this are more likely a misread number than a real letter.
MAX_TRUSTED_TOTAL = 60
# How far back a rescan looks for the incomplete original.
RESCAN_LOOKBACK_DAYS = 60
# Share of the old file's words that must also be in the new scan.
MIN_TEXT_CONTAINMENT = 0.8
# Candidates read per new file; a rescan follows its original within days.
MAX_CANDIDATES = 200

_WORD_RE = re.compile(r"[a-zäöüß0-9]{3,}", re.IGNORECASE)
_DATE_PREFIX_RE = re.compile(r"^((?:19|20)\d{2}-\d{2}-\d{2})")
_UNKNOWN_VALUES = {"", "unknown", "unbekannt", "none", "null", "n/a"}


@dataclass
class NumberedRun:
    """One run of page numbers that belong together ("1 von 3", "2 von 3", ...)."""

    total: int
    numbers: list[int]
    start_page: int  # zero-based index of the first page counted for this run
    end_page: int  # zero-based index of the last page counted for this run
    pages_available: int  # non-blank pages between start_page and end_page

    @property
    def missing(self) -> int:
        """How many pages the run lacks, at least."""
        return max(0, self.total - self.pages_available)


@dataclass
class CompletenessResult:
    """The verdict for one file."""

    status: str
    page_count: int
    missing_pages: int = 0
    reasons: list[str] = field(default_factory=list)
    runs: list[NumberedRun] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialise for storage on the file record."""
        return {
            "status": self.status,
            "page_count": self.page_count,
            "missing_pages": self.missing_pages,
            "reasons": self.reasons,
            "runs": [asdict(run) for run in self.runs],
        }


def _runs(numbered: list[PageSignals]) -> list[list[PageSignals]]:
    """Group numbered pages: a new run starts where the numbering restarts or the total changes."""
    groups: list[list[PageSignals]] = []
    for sig in numbered:
        last = groups[-1][-1] if groups else None
        if last and sig.page_total == last.page_total and (sig.page_no or 0) > (last.page_no or 0):
            groups[-1].append(sig)
        else:
            groups.append([sig])
    return groups


def check_completeness(page_texts: list[str]) -> CompletenessResult:
    """Say whether the page numbering of a document shows missing pages.

    Pages are grouped into runs: a run starts where the numbering restarts or
    its total changes, so a stack of several letters is judged letter by letter.
    A run may use every non-blank page from just after the previous run's last
    numbered page to just before the next run's first numbered page. It is
    incomplete when it has fewer such pages than "von y" says. A page whose
    number was not read still counts, so an OCR miss alone never makes a file
    incomplete, and unnumbered pages between two runs count for both.

    Args:
        page_texts: Text of each page, in order.

    Returns:
        ``complete`` or ``incomplete`` when numbering was found, ``unknown`` otherwise.
    """
    signals = [page_signals(index, text) for index, text in enumerate(page_texts)]
    numbered = [
        s
        for s in signals
        if s.page_no is not None and s.page_total is not None and 1 < s.page_total <= MAX_TRUSTED_TOTAL
    ]
    result = CompletenessResult(status=UNKNOWN, page_count=len(page_texts))
    if not numbered:
        return result

    groups = _runs(numbered)
    for position, group in enumerate(groups):
        first, last = group[0], group[-1]
        total = int(last.page_total or 0)
        start = 0 if position == 0 else groups[position - 1][-1].index + 1
        end = groups[position + 1][0].index - 1 if position + 1 < len(groups) else len(signals) - 1
        available = sum(1 for s in signals[start : end + 1] if not s.blank)
        run = NumberedRun(
            total=total,
            numbers=[int(s.page_no or 0) for s in group],
            start_page=start,
            end_page=end,
            pages_available=available,
        )
        result.runs.append(run)
        if not run.missing:
            continue
        result.missing_pages += run.missing
        before = sum(1 for s in signals[start : first.index] if not s.blank)
        after = sum(1 for s in signals[last.index + 1 : end + 1] if not s.blank)
        reasons = []
        if (first.page_no or 1) - 1 > before:
            reasons.append(f"starts_at_page_{first.page_no}_of_{total}")
        if (last.page_no or 0) < total and after == 0:
            reasons.append(f"ends_at_page_{last.page_no}_of_{total}")
        result.reasons.extend(reasons or [f"has_{available}_of_{total}_pages"])

    result.status = INCOMPLETE if result.missing_pages else COMPLETE
    return result


def completeness_detail(record: FileRecord) -> dict[str, Any]:
    """Return the stored completeness detail of *record* (empty when none)."""
    try:
        value = json.loads(record.page_completeness_detail or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def store_completeness(record: FileRecord, result: CompletenessResult) -> None:
    """Write *result* to *record* (the caller commits)."""
    record.page_completeness = result.status
    record.page_completeness_detail = json.dumps(result.to_dict())


def _metadata(record: FileRecord) -> dict[str, Any]:
    try:
        value = json.loads(record.ai_metadata or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _norm(value: Any) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip().lower()
    return "" if text in _UNKNOWN_VALUES else text


def _sender(metadata: dict[str, Any]) -> str:
    return _norm(metadata.get("correspondent")) or _norm(metadata.get("absender"))


def _document_date(metadata: dict[str, Any]) -> str:
    match = _DATE_PREFIX_RE.match(str(metadata.get("filename") or ""))
    return match.group(1) if match else _norm(metadata.get("document_date"))


def _words(text: str | None) -> set[str]:
    return {w.lower() for w in _WORD_RE.findall(text or "")}


def text_containment(old_text: str | None, new_text: str | None) -> float:
    """Share of the old text's words that are also in the new text (0 to 1)."""
    old, new = _words(old_text), _words(new_text)
    if len(old) < 20:
        return 0.0
    return len(old & new) / len(old)


def _page_count(record: FileRecord) -> int:
    return int(completeness_detail(record).get("page_count") or 0)


def rescan_match(old: FileRecord, new: FileRecord) -> dict[str, Any] | None:
    """Return why *new* replaces *old*, or ``None`` when it does not.

    The old file must be incomplete. The new one must be complete or have more
    pages. Both must come from the same sender (or carry the same reference
    number), must not disagree on the document date, and the old text must be
    largely contained in the new one.
    """
    if old.id == new.id or old.owner_id != new.owner_id or not old.owner_id:
        return None
    if old.page_completeness != INCOMPLETE:
        return None
    if new.page_completeness != COMPLETE and _page_count(new) <= _page_count(old):
        return None
    old_meta, new_meta = _metadata(old), _metadata(new)
    same_sender = bool(_sender(old_meta)) and _sender(old_meta) == _sender(new_meta)
    old_ref, new_ref = _norm(old_meta.get("reference_number")), _norm(new_meta.get("reference_number"))
    same_reference = bool(old_ref) and old_ref == new_ref
    if not (same_sender or same_reference):
        return None
    if old_ref and new_ref and old_ref != new_ref:
        return None
    old_date, new_date = _document_date(old_meta), _document_date(new_meta)
    if old_date and new_date and old_date != new_date:
        return None
    containment = text_containment(old.ocr_text, new.ocr_text)
    if containment < MIN_TEXT_CONTAINMENT:
        return None
    return {
        "same_sender": same_sender,
        "same_reference": same_reference,
        "same_date": bool(old_date) and old_date == new_date,
        "text_containment": round(containment, 3),
        "old_pages": _page_count(old),
        "new_pages": _page_count(new),
    }


def find_superseded(db: Session, new: FileRecord, now: datetime | None = None) -> list[tuple[FileRecord, dict]]:
    """Return the older incomplete files of the same owner that *new* replaces.

    Only files from the last :data:`RESCAN_LOOKBACK_DAYS` days are compared,
    and never files that are already superseded, duplicates or the file itself.
    """
    if not new.owner_id or new.page_completeness == UNKNOWN or new.page_completeness is None:
        return []
    since = (now or datetime.now(timezone.utc)) - timedelta(days=RESCAN_LOOKBACK_DAYS)
    candidates = (
        db.query(FileRecord)
        .filter(
            FileRecord.owner_id == new.owner_id,
            FileRecord.id != new.id,
            FileRecord.page_completeness == INCOMPLETE,
            FileRecord.superseded_by_id.is_(None),
            FileRecord.is_duplicate.is_(False),
            FileRecord.created_at >= since,
        )
        .order_by(FileRecord.id.desc())
        .limit(MAX_CANDIDATES)
        .all()
    )
    matches = []
    for old in candidates:
        reason = rescan_match(old, new)
        if reason is not None:
            matches.append((old, reason))
    return matches


def _drop_from_search(record: FileRecord) -> None:
    """Remove a superseded file from the text and vector search (best effort)."""
    from app.config import settings
    from app.utils.meilisearch_client import delete_document

    delete_document(record.id)
    if settings.vector_index_enabled:
        try:
            from app.utils.vector_index import QdrantVectorIndex

            QdrantVectorIndex().delete_documents([int(record.id)], owner_id=record.owner_id)
        except Exception as exc:  # noqa: BLE001 - search clean-up must not block the marking
            logger.warning("Could not remove superseded file %s from vector search: %s", record.id, type(exc).__name__)


def _add_to_search(record: FileRecord) -> None:
    """Put a restored file back into the text and vector search (best effort)."""
    from app.config import settings
    from app.utils.meilisearch_client import index_document

    index_document(record, record.ocr_text or "", _metadata(record))
    if settings.vector_index_enabled:
        try:
            from app.tasks.vector_index import index_document_vectors

            index_document_vectors.delay(record.id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not queue vector indexing for restored file %s: %s", record.id, type(exc).__name__)


def mark_superseded(db: Session, old: FileRecord, new: FileRecord, reason: dict[str, Any]) -> None:
    """Mark *old* as replaced by *new*. Nothing is deleted; the caller commits."""
    from app.services.paper_originals import hand_on

    old.superseded_by_id = new.id
    old.superseded_at = datetime.now(timezone.utc)
    detail = completeness_detail(old)
    detail["superseded_reason"] = reason
    if hand_on(db, int(old.id), int(new.id)):
        detail["paper_number_to"] = int(new.id)
    old.page_completeness_detail = json.dumps(detail)
    db.flush()
    _drop_from_search(old)
    logger.info("File %s superseded by rescan %s", old.id, new.id)


def restore_superseded(db: Session, record: FileRecord) -> None:
    """Undo :func:`mark_superseded`; the caller commits."""
    from app.services.paper_originals import hand_on

    record.superseded_by_id = None
    record.superseded_at = None
    detail = completeness_detail(record)
    detail.pop("superseded_reason", None)
    moved_to = detail.pop("paper_number_to", None)
    if moved_to:
        hand_on(db, int(moved_to), int(record.id))
    detail["restored_at"] = datetime.now(timezone.utc).isoformat()
    record.page_completeness_detail = json.dumps(detail)
    db.flush()
    _add_to_search(record)
    logger.info("Superseded file %s restored", record.id)


@dataclass
class _Snapshot:
    """A read-only copy of the fields the report compares (never written back)."""

    id: int
    owner_id: str | None
    created_at: datetime | None
    page_completeness: str | None
    page_completeness_detail: str | None
    ai_metadata: str | None
    ocr_text: str | None


def rescan_report(
    db: Session,
    owner_id: str,
    page_texts_for: Any,
    limit: int | None = None,
) -> dict[str, Any]:
    """Report incomplete files and superseded pairs of one owner without changing anything.

    Args:
        db: Database session (only read from).
        owner_id: The owner whose files are checked.
        page_texts_for: ``callable(record) -> list[str] | None`` that reads a file's page texts,
            or returns ``None`` when the file cannot be read. Used for files not checked yet.
        limit: Check at most this many files (newest first).

    Returns:
        Counts per verdict, the incomplete files and the pairs a rescan would supersede.
    """
    query = (
        db.query(FileRecord)
        .filter(FileRecord.owner_id == owner_id, FileRecord.is_duplicate.is_(False))
        .order_by(FileRecord.id.desc())
    )
    if limit:
        query = query.limit(limit)
    snapshots: list[_Snapshot] = []
    counts = {COMPLETE: 0, INCOMPLETE: 0, UNKNOWN: 0, "not_readable": 0}
    incomplete: list[dict[str, Any]] = []
    for record in query.yield_per(200):
        status, detail_json = record.page_completeness, record.page_completeness_detail
        if status is None:
            texts = page_texts_for(record)
            if texts is None:
                counts["not_readable"] += 1
                continue
            result = check_completeness(texts)
            status, detail_json = result.status, json.dumps(result.to_dict())
        counts[status] = counts.get(status, 0) + 1
        snap = _Snapshot(
            id=record.id,
            owner_id=record.owner_id,
            created_at=record.created_at,
            page_completeness=status,
            page_completeness_detail=detail_json,
            ai_metadata=record.ai_metadata,
            ocr_text=record.ocr_text,
        )
        snapshots.append(snap)
        if status == INCOMPLETE:
            detail = json.loads(detail_json or "{}")
            incomplete.append(
                {"file_id": record.id, "missing_pages": detail.get("missing_pages"), "reasons": detail.get("reasons")}
            )
    pairs: list[dict[str, Any]] = []
    window = timedelta(days=RESCAN_LOOKBACK_DAYS)
    by_age = sorted(snapshots, key=lambda s: (s.created_at or datetime.min.replace(tzinfo=timezone.utc), s.id))
    for position, old in enumerate(by_age):
        if old.page_completeness != INCOMPLETE:
            continue
        for new in by_age[position + 1 :]:
            if old.created_at and new.created_at and _aware(new.created_at) - _aware(old.created_at) > window:
                break
            reason = rescan_match(old, new)  # type: ignore[arg-type]
            if reason is not None:
                pairs.append({"old_file_id": old.id, "new_file_id": new.id, **reason})
                break
    return {"owner_id": owner_id, "counts": counts, "incomplete": incomplete, "superseded_pairs": pairs}


def _aware(value: datetime) -> datetime:
    """Treat a naive timestamp (SQLite) as UTC."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
