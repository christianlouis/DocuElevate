"""Remove invented dates from the AI metadata of documents that were already processed.

Older extractions wrote a default date (mostly ``2023-10-01``) or a placeholder (``0000-00-00``) into the
suggested filename of documents that have no date. New extractions drop such dates
(:func:`app.utils.metadata_prompt.normalize_metadata`); this maintenance command applies the same rule to the
stored ``files.ai_metadata``. The default date ``2023-10-01`` is checked more strictly: it stays only when the
document's text or the name it arrived with contains this very day (#1604).

* Dry run by default: it only counts and lists affected file ids.
* ``--apply`` rewrites the metadata and keeps the old value in ``filename_before_date_check``.
* ``--revert`` restores every value from ``filename_before_date_check``.

Only the database record changes. Files already delivered to storage destinations keep their names.

Run inside a DocuElevate container: ``python -m app.utils.metadata_date_backfill [--apply | --revert]``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from collections.abc import Iterator
from typing import Any

from app.utils.metadata_prompt import (
    contains_date,
    date_supported_by_text,
    filename_date,
    has_placeholder_date,
    in_far_future,
    strip_date,
    strip_placeholder_date,
    strip_unsupported_date,
)

logger = logging.getLogger(__name__)

BACKUP_KEY = "filename_before_date_check"
# The training cut-off that the former default model wrote into documents without a date.
DEFAULT_DATE = "2023-10-01"


def corrected_filename(filename: str, text: str | None, arrived_as: str | None = None) -> tuple[str, str] | None:
    """Return ``(new_filename, reason)`` when the filename's date must go, else None.

    ``reason`` is ``"placeholder"`` for dates like ``0000-00-00`` and ``"not_in_text"`` for a real-looking date
    whose year the document text does not contain and that *arrived_as* does not confirm either (photos, faxes
    and statements often carry their date only in the name). ``"default_date"`` is the known default that neither the text
    nor *arrived_as*, the name of the uploaded file, confirms. ``"future"`` is a year no document can carry yet.
    Any other date is left alone when there is no text to check it against.
    """
    if has_placeholder_date(filename):
        return strip_placeholder_date(filename), "placeholder"
    iso_date = filename_date(filename)
    if (
        iso_date
        and text
        and text.strip()
        and not date_supported_by_text(iso_date, text)
        and not contains_date(iso_date, arrived_as or "")
    ):
        return strip_unsupported_date(filename, text), "not_in_text"
    if iso_date == DEFAULT_DATE and not contains_date(iso_date, f"{text or ''}\n{arrived_as or ''}"):
        return strip_date(filename), "default_date"
    if iso_date and in_far_future(iso_date):
        return strip_date(filename), "future"
    return None


def _load(raw: str | None) -> dict[str, Any] | None:
    """Parse stored metadata, returning None for empty or invalid JSON."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _iter_records(db: Any, batch_size: int) -> Iterator[Any]:
    """Yield file records that carry AI metadata, in id order and in batches."""
    from app.models import FileRecord

    last_id = 0
    while True:
        batch = (
            db.query(FileRecord)
            .filter(FileRecord.id > last_id, FileRecord.ai_metadata.isnot(None))
            .order_by(FileRecord.id)
            .limit(batch_size)
            .all()
        )
        if not batch:
            return
        yield from batch
        last_id = batch[-1].id


def run(db: Any, *, apply: bool = False, revert: bool = False, batch_size: int = 500) -> dict[str, Any]:
    """Scan (and optionally fix or revert) stored metadata; return counts and up to 20 example ids per reason."""
    counts: Counter[str] = Counter()
    examples: dict[str, list[int]] = {}
    pending = 0
    for record in _iter_records(db, batch_size):
        metadata = _load(record.ai_metadata)
        if metadata is None:
            continue
        counts["scanned"] += 1
        if revert:
            if BACKUP_KEY not in metadata:
                continue
            metadata["filename"] = metadata.pop(BACKUP_KEY)
            reason = "reverted"
        else:
            filename = metadata.get("filename")
            if not isinstance(filename, str) or BACKUP_KEY in metadata:
                continue
            result = corrected_filename(filename, record.ocr_text, record.original_filename)
            if result is None:
                continue
            new_filename, reason = result
            metadata[BACKUP_KEY] = filename
            metadata["filename"] = new_filename
        counts[reason] += 1
        examples.setdefault(reason, [])
        if len(examples[reason]) < 20:
            examples[reason].append(record.id)
        if apply or revert:
            record.ai_metadata = json.dumps(metadata, ensure_ascii=False)
            pending += 1
            if pending >= batch_size:
                db.commit()
                pending = 0
    if apply or revert:
        db.commit()
    return {
        "mode": "revert" if revert else ("apply" if apply else "dry-run"),
        "counts": dict(counts),
        "examples": examples,
    }


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description="Remove invented dates from stored AI metadata.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true", help="Write the corrections (default: dry run)")
    group.add_argument("--revert", action="store_true", help="Restore filenames saved by an earlier --apply")
    parser.add_argument("--batch-size", type=int, default=500)
    args = parser.parse_args(argv)

    from app.database import SessionLocal

    with SessionLocal() as db:
        report = run(db, apply=args.apply, revert=args.revert, batch_size=args.batch_size)
    json.dump(report, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
