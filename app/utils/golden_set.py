"""Real golden set for the extraction evaluation (#880).

The owner marks documents in DocuElevate with the tag ``goldset`` after checking (and if needed correcting) their
metadata. ``export_cases`` turns exactly these documents into evaluation cases: the OCR text as input and the
checked metadata as the expected values. The file is meant for a private bucket and must never be committed to the
public repository.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from app.models import FileRecord
from app.utils.metadata_prompt import filename_date

GOLD_TAG = "goldset"
#: Metadata keys copied as gold values when present (dates come from the filename, as the harness scores them).
GOLD_FIELDS = ("correspondent", "absender", "empfaenger", "kommunikationsart", "language", "reference_number")


def _metadata(record: FileRecord) -> dict[str, Any]:
    try:
        data = json.loads(record.ai_metadata or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _tags(metadata: dict[str, Any]) -> set[str]:
    raw = metadata.get("tags") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    return {str(tag).strip().casefold() for tag in raw if str(tag).strip()}


def marked(db: Session, owner_id: str, tag: str = GOLD_TAG) -> list[FileRecord]:
    """The owner's own documents carrying *tag* (never other people's), oldest first."""
    wanted = tag.casefold()
    rows = (
        db.query(FileRecord)
        .filter(FileRecord.owner_id == owner_id, FileRecord.is_duplicate.is_(False))
        .filter(FileRecord.ai_metadata.isnot(None))
        .order_by(FileRecord.id)
        .yield_per(200)
    )
    return [r for r in rows if wanted in _tags(_metadata(r))]


def case_for(record: FileRecord) -> dict[str, Any] | None:
    """One evaluation case, or None when the document has no text."""
    if not (record.ocr_text or "").strip():
        return None
    metadata = _metadata(record)
    expected: dict[str, Any] = {"date": filename_date(str(metadata.get("filename") or ""))}
    for key in GOLD_FIELDS:
        value = metadata.get(key)
        if value not in (None, "", "Unknown"):
            expected[key] = value
    words = [w for w in str(metadata.get("title") or "").split() if len(w) > 3][:2]
    if words:
        expected["title_keywords"] = words
    return {"id": f"real-{record.id}", "note": "Real document, checked by its owner.", "text": record.ocr_text,
            "expected": expected}  # fmt: skip


def export_cases(db: Session, owner_id: str, tag: str = GOLD_TAG) -> tuple[list[dict[str, Any]], list[int]]:
    """Cases for the marked documents, and the ids that were skipped for lack of text."""
    cases, skipped = [], []
    for record in marked(db, owner_id, tag):
        case = case_for(record)
        if case is None:
            skipped.append(record.id)
        else:
            cases.append(case)
    return cases, skipped
