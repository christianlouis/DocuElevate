"""Ask before a document is filed that is in the archive already, although its file is a different one.

A new document comes here when its text and its details are known, and before anything follows from them: no date, no
matter, no delivery. If the archive holds the same content, the document is *held* and its owner gets a question with
both versions (``app.utils.attention_items.KIND_DUPLICATE``). Whatever the answer, nothing is lost: what is not wanted
goes to the trash, and a replaced version stays as one that was superseded.

The rules are in :mod:`app.utils.duplicate_rules`, the look and the quality of the pages in
:mod:`app.utils.duplicate_look`. No AI takes part.
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, exists, func, insert, or_, select, text
from sqlalchemy.orm import Session, aliased

from app.config import settings
from app.database import SessionLocal
from app.models import DocumentMergeProposal, DuplicateCheck, DuplicateKey, FileRecord
from app.utils.duplicate_look import (
    BETTER_NEW,
    EQUAL,
    Look,
    Quality,
    Verdict,
    alike,
    better,
    quality,
    read_look,
)
from app.utils.duplicate_rules import KIND_INSIDE, KIND_MORE, Comparison, Content, compare, has_text, search_keys
from app.utils.file_metadata import document_title, stored_metadata
from app.utils.protection import clean_value, document_date, metadata_of

logger = logging.getLogger(__name__)

HELD = "held"
"""Waits for an answer; neither filed nor delivered."""
SEPARATE = "separate"
"""Filed next to the other one, because its owner said so or the other one is gone."""
DROPPED = "dropped"
"""Not filed: in the trash."""
REPLACED = "replaced"
"""Filed, and the earlier version was superseded by it."""
CLEAR = "clear"
"""Nothing like it was found."""

DROP_NEW = "drop_new"
KEEP_BOTH = "keep_both"
REPLACE_OLD = "replace_old"

#: A document with no key but this one was read and has nothing to be found by.
NOTHING = 0
#: Only from this percentage on an answer is recommended.
RECOMMEND_FROM = 90
#: Below the limit for a question, but near enough for a look at the pages to decide.
_NEAR = 20
#: A key that more documents than this have in common, such as the own address, says nothing.
_COMMON = 200
_CANDIDATES = 8
_INDEX_BATCH = 200


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_held() -> ColumnElement[bool]:
    """Match documents that wait for an answer and are not filed yet."""
    return exists().where(DuplicateCheck.file_id == FileRecord.id, DuplicateCheck.state == HELD)


def check_of(db: Session, file_id: int | None) -> DuplicateCheck | None:
    """Return what was found for a document."""
    return db.query(DuplicateCheck).filter(DuplicateCheck.file_id == file_id).first() if file_id else None


def details_of(check: DuplicateCheck) -> dict[str, Any]:
    """Return the compared facts and the quality of both versions."""
    return json.loads(check.details) if check.details else {}


def content_of(record: FileRecord) -> Content:
    """Return what the comparison needs to know about a document."""
    details = metadata_of(record)
    amounts = []
    for one in details.get("monetary_amounts") or []:
        try:
            amounts.append(int(one["amount_cents"]) if "amount_cents" in one else round(float(one["amount"]) * 100))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    reference = clean_value(details.get("reference_number"))
    return Content(
        text=str(record.ocr_text or ""),
        day=document_date(record),
        references=(str(reference),) if reference else (),
        amounts=tuple(amounts),
        sender=str(clean_value(details.get("absender")) or ""),
    )


# ---------------------------------------------------------------------------
# Finding
# ---------------------------------------------------------------------------


def _lock(db: Session, owner_id: str | None) -> None:
    """Let the documents of one person go one after the other until the transaction ends.

    Two copies that are processed side by side must not both wait for the other.
    """
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"duplicates:{owner_id or ''}"})


def _same_owner(record: FileRecord) -> ColumnElement[bool]:
    return FileRecord.owner_id.is_(None) if record.owner_id is None else FileRecord.owner_id == record.owner_id


def _in_archive() -> ColumnElement[bool]:
    """Match documents a new one can be a duplicate of. Those in the trash are left out by the session itself."""
    part = aliased(FileRecord)
    return and_(
        FileRecord.is_duplicate.is_(False),
        FileRecord.superseded_by_id.is_(None),
        FileRecord.assignment_pending.is_(False),
        # A stack that was split is there as its letters.
        ~exists().where(part.split_parent_id == FileRecord.id),
    )


def store_keys(db: Session, file_id: int, content: str | None) -> set[int]:
    """Write the keys a document is found by; the caller commits."""
    keys = search_keys(content or "") if has_text(content) else set()
    db.execute(delete(DuplicateKey).where(DuplicateKey.file_id == file_id))
    db.execute(insert(DuplicateKey), [{"file_id": file_id, "key": key} for key in sorted(keys or {NOTHING})])
    return keys


def _candidates(db: Session, record: FileRecord, keys: set[int]) -> list[int]:
    """Return the documents that share the most and the rarest keys with *record*, the nearest first."""
    shared = (
        select(DuplicateKey.key, func.count().label("number"))
        .join(FileRecord, FileRecord.id == DuplicateKey.file_id)
        .where(DuplicateKey.key.in_(keys), DuplicateKey.file_id != record.id, _same_owner(record))
        .where(FileRecord.deleted_at.is_(None))
        .group_by(DuplicateKey.key)
        .having(func.count() <= _COMMON)
    )
    weights = {int(row.key): row.number**-0.5 for row in db.execute(shared)}
    if not weights:
        return []
    rows = (
        db.query(DuplicateKey.file_id, DuplicateKey.key)
        .join(FileRecord, FileRecord.id == DuplicateKey.file_id)
        .filter(DuplicateKey.key.in_(weights), DuplicateKey.file_id != record.id, _same_owner(record), _in_archive())
    )
    scores: dict[int, float] = defaultdict(float)
    for file_id, key in rows:
        scores[int(file_id)] += weights[int(key)]
    scores.pop(int(record.split_parent_id or 0), None)
    return sorted(scores, key=lambda one: (-scores[one], one))[:_CANDIDATES]


def _best(db: Session, record: FileRecord, new: Content, keys: set[int]) -> tuple[FileRecord, Comparison] | None:
    """Return the document that is most likely the same; one that is filed before one that waits itself."""
    ids = _candidates(db, record, keys)
    if not ids:
        return None
    waiting = {
        int(row.file_id)
        for row in db.query(DuplicateCheck.file_id).filter(
            DuplicateCheck.file_id.in_(ids), DuplicateCheck.state == HELD
        )
    }
    found = []
    for other in db.query(FileRecord).filter(FileRecord.id.in_(ids)):
        found.append((compare(new, content_of(other)), other))
    if not found:
        return None
    # Among equally good ones the first that came is the original.
    result, other = max(
        found, key=lambda one: (one[0].percent - 15 * (int(one[1].id) in waiting), one[0].words_back, -int(one[1].id))
    )
    return other, result


# ---------------------------------------------------------------------------
# Holding
# ---------------------------------------------------------------------------


def _takes_part(db: Session, record: FileRecord) -> bool:
    """Whether a document is new and its owner can be asked."""
    if record.is_duplicate or record.processed_file_path or record.assignment_pending or record.superseded_by_id:
        return False
    if record.delivery_suppressed:  # an old record that gets its file back
        return False
    merged = db.query(DocumentMergeProposal.id).filter(
        or_(
            DocumentMergeProposal.merged_file_id == record.id,
            DocumentMergeProposal.merged_filehash == record.filehash,
        )
    )
    return merged.first() is None  # put together from pages that are in the archive, on purpose


def hold_if_duplicate(file_id: int | None, content: str, metadata: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Say whether a new document has to wait for its owner's answer, and ask them.

    *payload* is kept for :func:`take_payload`. A failure here never stops a document: it is filed as before.
    """
    if not file_id or not settings.duplicate_check_enabled:
        return False
    try:
        with SessionLocal() as db:
            return _check(db, file_id, content, metadata, payload)
    except Exception as error:  # noqa: BLE001 - a document that is filed twice is better than one that is not filed
        logger.warning("Duplicate check of file %s failed: %s", file_id, type(error).__name__)
        return False


def _check(db: Session, file_id: int, content: str, metadata: dict[str, Any], payload: dict[str, Any]) -> bool:
    record = db.get(FileRecord, file_id)
    if record is None:
        return False
    check = check_of(db, file_id)
    if check is not None and check.state != CLEAR:
        if check.state == HELD:  # processed again while it waits
            check.payload = json.dumps(payload, ensure_ascii=False, default=str)
            db.commit()
        return bool(check.state == HELD)
    taking_part = _takes_part(db, record)
    _lock(db, record.owner_id)
    keys = store_keys(db, file_id, content)
    if not taking_part:
        db.commit()
        return False
    # Stored now and not only when it is filed, because the next copy may come before that.
    record.ocr_text = content or None
    record.ai_metadata = json.dumps({**stored_metadata(record), **metadata}, ensure_ascii=False, default=str)
    new = content_of(record)
    found = _best(db, record, new, keys) if keys else None
    limit = settings.duplicate_check_percent
    if found is None or found[1].percent < limit - _NEAR:
        db.commit()
        return False
    other, result = found

    def hold() -> None:
        record.document_title = document_title(metadata, record.original_filename)
        _hold(db, record, other, result, payload)

    if result.percent >= limit:
        hold()  # releases the lock; the pages are looked at afterwards
        _look_at_both(db, file_id)
        return True
    db.commit()
    looks = read_look(_drawable(record)), read_look(_drawable(other))
    if looks[0] is None or looks[1] is None:
        return False
    likeness = alike(looks[0], looks[1])
    result = compare(new, content_of(other), likeness)
    if result.percent < limit:
        return False
    _lock(db, record.owner_id)
    twin = check_of(db, int(other.id))
    if twin is not None and twin.state == HELD and twin.other_id == file_id:
        db.commit()
        return False
    hold()
    _look_at_both(db, file_id, looks)
    return True


def _hold(
    db: Session, record: FileRecord, other: FileRecord, result: Comparison, payload: dict[str, Any] | None
) -> DuplicateCheck:
    from app.utils.attention_items import produce_duplicate

    check = check_of(db, int(record.id))
    if check is None:
        check = DuplicateCheck(file_id=record.id)
        db.add(check)
    check.state = HELD
    check.other_id = other.id
    check.percent = result.percent
    check.details = json.dumps(asdict(result), ensure_ascii=False)
    if payload is not None:
        check.payload = json.dumps(payload, ensure_ascii=False, default=str)
    db.flush()
    produce_duplicate(db, record, other, check)
    db.commit()
    logger.info("File %s waits: %s %% the same as file %s", record.id, result.percent, other.id)
    return check


def _drawable(record: FileRecord) -> str | None:
    """Return the file as it came in, or the PDF that was made of it."""
    for path in (record.original_file_path, record.local_filename, record.processed_file_path):
        if path and Path(path).is_file() and _has_pages(path):
            return str(path)
    return None


def _has_pages(path: str) -> bool:
    """Whether pages can be drawn from a file: a PDF or a picture."""
    with open(path, "rb") as stream:
        head = stream.read(1024)
    return b"%PDF" in head or Path(path).suffix.lower() in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp"}


def _look_at_both(db: Session, file_id: int, looks: tuple[Look | None, Look | None] | None = None) -> None:
    """Add to a question how much the pages look alike and which version is the better one."""
    try:
        check = check_of(db, file_id)
        record, other = db.get(FileRecord, file_id), db.get(FileRecord, check.other_id or 0) if check else None
        if check is None or record is None or other is None:
            return
        new, old = looks or (read_look(_drawable(record)), read_look(_drawable(other)))
        details = details_of(check)
        marks = [quality(look) if look else None for look in (new, old)]
        verdict = better(marks[0], marks[1], words=details["words"], words_back=details["words_back"])
        details["look"] = round(100 * alike(new, old)) if new and old else None
        details["quality"] = {"new": marks[0] and asdict(marks[0]), "old": marks[1] and asdict(marks[1])}
        details["better"], details["better_reasons"] = verdict.better, list(verdict.reasons)
        check.details = json.dumps(details, ensure_ascii=False)
        db.commit()
    except Exception as error:  # noqa: BLE001 - the question stands without it
        db.rollback()
        logger.warning("Could not compare the pages of file %s: %s", file_id, type(error).__name__)


def verdict_of(details: dict[str, Any]) -> Verdict:
    """Return which version is the better one, as it was measured."""
    return Verdict(str(details.get("better") or EQUAL), tuple(details.get("better_reasons") or ()))


def quality_of(details: dict[str, Any], side: str) -> Quality | None:
    """Return how good the ``new`` or the ``old`` version is."""
    found = (details.get("quality") or {}).get(side)
    return Quality(**found) if found else None


def recommendation(check: DuplicateCheck) -> str | None:
    """Return the answer that fits what was measured, or ``None`` when only a person can tell."""
    details = details_of(check)
    if check.percent < RECOMMEND_FROM:
        return None
    if details.get("kind") == KIND_MORE:
        # Everything of the earlier one is in here. What comes on top must not get lost.
        return REPLACE_OLD if details.get("words_back", 0) >= 95 else None
    if details.get("kind") == KIND_INSIDE:
        return DROP_NEW if details.get("words", 0) >= 95 else None
    return REPLACE_OLD if verdict_of(details).better == BETTER_NEW else DROP_NEW


# ---------------------------------------------------------------------------
# Answering
# ---------------------------------------------------------------------------


def decide(db: Session, check: DuplicateCheck, answer: str, actor: str | None) -> Any:
    """Carry an answer out; the caller commits and then calls what is returned, if anything."""
    from app.utils.page_completeness import mark_superseded

    record = db.get(FileRecord, check.file_id)
    if record is None or check.state != HELD:
        raise ValueError("This document does not wait for an answer")
    file_id = int(record.id)
    check.decided_at, check.decided_by = _now(), actor
    if answer == DROP_NEW:
        check.state = DROPPED
        record.deleted_at, record.deleted_by = _now(), actor
        return None
    if answer == REPLACE_OLD:
        other = db.get(FileRecord, check.other_id or 0)
        # The earlier one may have been given to somebody else since the question was asked.
        if other is not None and other.owner_id == record.owner_id and other.superseded_by_id is None:
            mark_superseded(db, other, record, {"rule": "duplicate", "percent": check.percent})
        check.state = REPLACED
    elif answer == KEEP_BOTH:
        check.state = SEPARATE
    else:
        raise ValueError(f"Unknown answer {answer!r}")
    return lambda: _queue_filing(file_id)


def take_back(db: Session, check: DuplicateCheck) -> bool:
    """Let a document that went to the trash wait for an answer again; the caller commits."""
    record = (
        db.query(FileRecord)
        .execution_options(include_trashed=True)
        .filter(FileRecord.id == check.file_id, FileRecord.deleted_at.isnot(None))
        .first()
    )
    if record is None or check.state != DROPPED:
        return False
    record.deleted_at = record.deleted_by = None
    check.state, check.decided_at, check.decided_by = HELD, None, None
    return True


def _queue_filing(file_id: int) -> None:
    from app.tasks.duplicate_check import file_held_document

    file_held_document.delay(file_id)


def after_restore(db: Session, file_ids: list[int]) -> None:
    """File documents that somebody takes out of the trash after all: they never were."""
    checks = db.query(DuplicateCheck).filter(DuplicateCheck.file_id.in_(file_ids), DuplicateCheck.state == DROPPED)
    waiting = []
    for check in checks.all():
        check.state = SEPARATE
        waiting.append(int(check.file_id))
    db.commit()
    for file_id in waiting:
        _queue_filing(file_id)


def take_payload(db: Session, file_id: int) -> dict[str, Any] | None:
    """Return what the next step of a decided document needs; ``None`` if it is filed already or still waits."""
    check = check_of(db, file_id)
    if check is None or check.state not in (SEPARATE, REPLACED) or not check.payload:
        return None
    return json.loads(check.payload)


def undelivered(db: Session) -> list[int]:
    """Return decided documents whose next step never started, for example because the queue was down."""
    rows = (
        db.query(DuplicateCheck.file_id)
        .join(FileRecord, FileRecord.id == DuplicateCheck.file_id)
        .filter(
            DuplicateCheck.state.in_((SEPARATE, REPLACED)),
            DuplicateCheck.payload.isnot(None),
            DuplicateCheck.decided_at < _now() - timedelta(minutes=30),
            FileRecord.processed_file_path.is_(None),
        )
        .limit(200)
    )
    return [int(row.file_id) for row in rows]


def forget_payload(db: Session, file_id: int) -> None:
    """Drop what was kept once the next step has it. Commits."""
    db.query(DuplicateCheck).filter(DuplicateCheck.file_id == file_id).update({DuplicateCheck.payload: None})
    db.commit()


# ---------------------------------------------------------------------------
# Upkeep
# ---------------------------------------------------------------------------


def release_lonely(db: Session) -> int:
    """Look again where the earlier document is gone: ask about another copy, or file the document. Commits."""
    from app.utils.attention_items import KIND_DUPLICATE, STATE_OBSOLETE, close_for_file

    still_there = select(FileRecord.id).where(
        FileRecord.id == DuplicateCheck.other_id,
        FileRecord.deleted_at.is_(None),
        FileRecord.superseded_by_id.is_(None),
    )
    lonely = db.query(DuplicateCheck).filter(DuplicateCheck.state == HELD, ~still_there.exists()).limit(200).all()
    released = 0
    for check in lonely:
        record = db.get(FileRecord, check.file_id)
        if record is None:
            continue  # in the trash; it is looked at when it comes back
        content = str(record.ocr_text or "")
        found = _best(db, record, content_of(record), search_keys(content)) if has_text(content) else None
        if settings.duplicate_check_enabled and found and found[1].percent >= settings.duplicate_check_percent:
            _hold(db, record, found[0], found[1], None)
            _look_at_both(db, int(record.id))
            continue
        check.state, check.decided_at = SEPARATE, _now()
        close_for_file(db, KIND_DUPLICATE, int(record.id), state=STATE_OBSOLETE)
        db.commit()
        _queue_filing(int(record.id))
        released += 1
    return released


def index_archive(db: Session, seconds: float) -> int:
    """Write the keys of documents that have none yet, for at most so many *seconds*. Commits after each batch."""
    end, done = time.monotonic() + seconds, 0
    after = 0
    while time.monotonic() < end:
        rows = (
            db.query(FileRecord.id, FileRecord.ocr_text)
            .filter(
                FileRecord.id > after,
                FileRecord.ocr_text.isnot(None),
                FileRecord.processed_file_path.isnot(None),  # one on its way gets its keys there
                _in_archive(),
                ~exists().where(DuplicateKey.file_id == FileRecord.id),
            )
            .order_by(FileRecord.id)
            .limit(_INDEX_BATCH)
            .all()
        )
        if not rows:
            break
        for file_id, content in rows:
            store_keys(db, int(file_id), content)
        after = int(rows[-1].id)
        db.commit()
        done += len(rows)
    return done
