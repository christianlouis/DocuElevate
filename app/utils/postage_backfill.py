"""Correct date, postage and sender of postage labels that were already processed.

Applies :func:`app.utils.postage.apply_postage` to the stored ``files.ai_metadata``. It reads only the stored text, so
it costs no AI call. Labels on which a person changed one of these details are left alone.

* Dry run by default: it only counts and lists affected file ids.
* ``--apply`` writes the corrections and keeps the old values in ``before_postage``.
* ``--revert`` restores them.

Only the database record changes. Files already delivered to storage destinations keep their names.

Run inside a DocuElevate container: ``python -m app.utils.postage_backfill [--apply | --revert] [--only ID ...]``.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from sqlalchemy import or_

from app.models import FileRecord
from app.utils.file_metadata import stored_metadata
from app.utils.postage import apply_postage

BACKUP_KEY = "before_postage"
_FIELDS = ("filename", "monetary_amounts", "correspondent", "absender")
_EDITED = {*_FIELDS, "date", "betrag"}


def _correct(metadata: dict[str, Any], text: str | None) -> bool:
    if BACKUP_KEY in metadata or _EDITED & set(metadata.get("edited_fields") or []):
        return False
    before = {key: metadata[key] for key in _FIELDS if key in metadata}
    if not apply_postage(metadata, text):
        return False
    metadata[BACKUP_KEY] = before
    return True


def _restore(metadata: dict[str, Any]) -> bool:
    before = metadata.pop(BACKUP_KEY, None)
    if not isinstance(before, dict):
        return False
    for key in _FIELDS:
        metadata.pop(key, None)
    metadata.update(before)
    return True


def run(db: Any, *, apply: bool = False, revert: bool = False, only: list[int] | None = None) -> dict[str, Any]:
    """Check (and optionally correct or restore) all postage labels; return the count and the affected file ids.

    *only* limits the run to these file ids, for a sample before the rest.
    """
    stamped = or_(FileRecord.ocr_text.like("%IM %"), FileRecord.ocr_text.ilike("%frankit%"))
    query = db.query(FileRecord.id).filter(FileRecord.ai_metadata.isnot(None), stamped)
    if only is not None:
        query = query.filter(FileRecord.id.in_(only))
    ids = [row.id for row in query.order_by(FileRecord.id)]
    changed: list[int] = []
    for file_id in ids:
        record = db.get(FileRecord, file_id)
        if record is None:
            continue
        metadata = stored_metadata(record)
        if not (_restore(metadata) if revert else _correct(metadata, record.ocr_text)):
            continue
        changed.append(file_id)
        if apply or revert:
            record.ai_metadata = json.dumps(metadata, ensure_ascii=False)
            db.commit()
    mode = "revert" if revert else "apply" if apply else "dry-run"
    return {"mode": mode, "count": len(changed), "file_ids": changed}


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description="Correct the details of stored postage labels.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", action="store_true", help="Write the corrections (default: dry run)")
    group.add_argument("--revert", action="store_true", help="Restore the values saved by an earlier --apply")
    parser.add_argument("--only", type=int, nargs="+", metavar="ID", help="Limit the run to these file ids")
    args = parser.parse_args(argv)

    from app.database import SessionLocal

    with SessionLocal() as db:
        report = run(db, apply=args.apply, revert=args.revert, only=args.only)
    json.dump(report, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
