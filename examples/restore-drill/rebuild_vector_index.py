"""Bring search by meaning back for a slice of the restored documents, without the internet (#1828).

    rebuild_vector_index.py [NUMBER_OF_DOCUMENTS] [USD_PER_MILLION_TOKENS]

Runs in the drill-vectors container (vectors.yaml). A small model in the container computes the vectors, so nothing
leaves the test namespace. The proof: the stored AI summary of a document, which is worded differently from the
document itself, must find that document among the first ten hits. Prints counts and times, never names or contents.
"""

import json
import logging
import random
import sys
import time

sys.path.insert(0, "/app")
logging.disable(logging.CRITICAL)

from sqlalchemy import func  # noqa: E402

from app.config import settings  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import FileRecord  # noqa: E402
from app.utils.similarity import local_embeddings_active  # noqa: E402
from app.utils.vector_index import QdrantVectorIndex  # noqa: E402

QUESTIONS = 50
HITS = 10
MIN_SHARE = 0.8
# One document with millions of characters would hold up the drill for many minutes.
MAX_CHARACTERS = 200_000
# Measured in production on 2026-12-24: 124 million tokens in 219,643 chunks for 363.6 million characters,
# with text-embedding-3-small, 600 tokens per chunk and 80 tokens of overlap.
TOKENS_PER_CHARACTER = 0.341


def summary_of(record: FileRecord) -> str:
    """Return the stored summary, or an empty string."""
    try:
        metadata = json.loads(record.ai_metadata or "{}")
    except ValueError:
        return ""
    return str(metadata.get("summary") or "").strip() if isinstance(metadata, dict) else ""


def main(limit: int = 300, usd_per_million: float = 0.02) -> int:
    """Index *limit* random documents, search for them and print what a full rebuild would take."""
    if "@drill-db:" not in settings.database_url or "drill-qdrant" not in settings.vector_index_url:
        sys.exit("This is not the restored copy")
    if not local_embeddings_active():
        sys.exit("Set EMBEDDING_PROVIDER=local: this drill must not send documents anywhere")
    db = SessionLocal()
    has_text = (FileRecord.ocr_text.isnot(None), FileRecord.ocr_text != "", FileRecord.deleted_at.is_(None))
    documents, characters = db.query(func.count(FileRecord.id), func.sum(func.length(FileRecord.ocr_text))).filter(
        *has_text
    )[0]
    if not documents:
        sys.exit("The database has no documents with text")
    ids = [
        row.id for row in db.query(FileRecord.id).filter(*has_text, func.length(FileRecord.ocr_text) <= MAX_CHARACTERS)
    ]
    print(f"{documents - len(ids)} of {documents} documents are too long for the sample", flush=True)
    chosen = random.sample(ids, min(limit, len(ids)))
    index = QdrantVectorIndex()

    chunks = read = 0
    questions: list[tuple[int, str, str]] = []
    started = time.monotonic()
    for number, file_id in enumerate(chosen, 1):
        record = db.get(FileRecord, file_id)
        chunks += index.index_document(record)
        read += len(record.ocr_text)
        if summary := summary_of(record):
            questions.append((file_id, record.owner_id, summary))
        db.expunge_all()
        if number % 50 == 0:
            print(f"  {number} documents, {chunks} chunks, {time.monotonic() - started:.0f} s", flush=True)
    seconds = max(time.monotonic() - started, 0.001)

    questions = questions[:QUESTIONS]
    found = 0
    for file_id, owner, question in questions:
        hits = index.search(question, limit=HITS, owner_id=owner)
        found += file_id in {hit["payload"]["document_id"] for hit in hits}
    passed = bool(questions) and found >= MIN_SHARE * len(questions) and index.status()["points_count"] == chunks

    print(f"{len(chosen)} documents, {chunks} chunks in {seconds:.0f} s")
    print("ok  " if passed else "FAIL", f"found by meaning: {found} of {len(questions)}")
    tokens = characters * TOKENS_PER_CHARACTER
    print(f"All {documents} documents with this local model: about {characters / read * seconds / 3600:.1f} hours")
    print(f"All {documents} documents with the embedding service: about {tokens / 1e6:.0f} million tokens,", end=" ")
    print(f"{tokens / 1e6 * usd_per_million:.2f} USD")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main(*(kind(value) for kind, value in zip((int, float), sys.argv[1:], strict=False))))
