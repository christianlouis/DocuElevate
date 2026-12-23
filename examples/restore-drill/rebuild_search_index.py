"""Fill an empty Meilisearch index from the restored database. Runs inside the drill API container."""

import json
import sys
import time

sys.path.insert(0, "/app")

from app.database import SessionLocal  # noqa: E402
from app.models import FileRecord  # noqa: E402
from app.utils.meilisearch_client import index_documents  # noqa: E402

BATCH = 200


def metadata_of(record: FileRecord) -> dict:
    """Return the stored metadata, or an empty dict when it cannot be read."""
    try:
        parsed = json.loads(record.ai_metadata) if record.ai_metadata else {}
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def main() -> None:
    """Index every document that has text and is not in the trash."""
    db = SessionLocal()
    started = time.time()
    has_text = (FileRecord.ocr_text.isnot(None), FileRecord.ocr_text != "", FileRecord.deleted_at.is_(None))
    ids = [row.id for row in db.query(FileRecord.id).filter(*has_text).order_by(FileRecord.id)]
    committed = 0
    for offset in range(0, len(ids), BATCH):
        records = db.query(FileRecord).filter(FileRecord.id.in_(ids[offset : offset + BATCH]))
        committed += index_documents([(record, record.ocr_text or "", metadata_of(record)) for record in records])
        db.expunge_all()
        print(f"{committed} of {len(ids)} after {time.time() - started:.0f} s", flush=True)
    if committed != len(ids):
        sys.exit("Some documents were not indexed")


if __name__ == "__main__":
    main()
