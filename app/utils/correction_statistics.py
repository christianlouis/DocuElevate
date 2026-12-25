"""How often the AI was right on a person's own documents (#1932).

Counts, for the last months, the documents the AI read and those a person corrected afterwards. A document without a
correction is not proof that it was right, so callers must not present the share as a hit rate.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from fastapi import Request
from sqlalchemy import case, distinct, exists, extract, func
from sqlalchemy.orm import Query, Session

from app.models import FileProcessingStep, FileRecord, MetadataCorrection
from app.utils.start_page import own_files
from app.utils.user_scope import get_current_owner_id

MONTHS = 12
_READ_STEP = "extract_metadata_with_gpt"


def _first_month(today: dt.date) -> dt.datetime:
    """Return the start of the oldest month that is shown; the current month is the last one."""
    index = today.year * 12 + today.month - MONTHS
    return dt.datetime(index // 12, index % 12 + 1, 1, tzinfo=dt.timezone.utc)


def untouched_percent(read: int, corrected: int) -> int | None:
    """Share of documents without a correction, rounded down so that it never says 100 while there was one."""
    return 100 * (read - corrected) // read if read else None


def correction_statistics(db: Session, request: Request, today: dt.date | None = None) -> dict[str, Any]:
    """Return the counts of the caller's own documents, per month of arrival and per corrected field."""
    owner_id = get_current_owner_id(request)
    since = _first_month(today or dt.datetime.now(dt.timezone.utc).date())

    def scoped(query: Query) -> Query:
        read_by_ai = exists().where(
            FileProcessingStep.file_id == FileRecord.id,
            FileProcessingStep.step_name == _READ_STEP,
            FileProcessingStep.status == "success",
        )
        return own_files(query, request, owner_id).filter(FileRecord.created_at >= since, read_by_ai)

    year = extract("year", FileRecord.created_at).label("arrival_year")
    month = extract("month", FileRecord.created_at).label("arrival_month")
    has_correction = exists().where(MetadataCorrection.file_id == FileRecord.id)
    rows = (
        scoped(db.query(year, month, func.count(FileRecord.id), func.count(case((has_correction, 1)))))
        .group_by("arrival_year", "arrival_month")
        .all()
    )
    months = [
        {
            "year": int(y),
            "month": int(m),
            "read": read,
            "corrected": corrected,
            "untouched_percent": untouched_percent(read, corrected),
        }
        for y, m, read, corrected in sorted(rows, key=lambda row: (row[0], row[1]), reverse=True)
    ]
    fields = (
        scoped(
            db.query(MetadataCorrection.field, func.count(distinct(FileRecord.id))).join(
                FileRecord, MetadataCorrection.file_id == FileRecord.id
            )
        )
        .group_by(MetadataCorrection.field)
        .all()
    )
    read = sum(row["read"] for row in months)
    corrected = sum(row["corrected"] for row in months)
    return {
        "read": read,
        "corrected": corrected,
        "untouched_percent": untouched_percent(read, corrected),
        "months": months,
        "fields": [
            {"field": field, "documents": count} for field, count in sorted(fields, key=lambda row: (-row[1], row[0]))
        ],
    }
