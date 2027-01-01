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
from collections.abc import Sequence
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, exists, func, insert, or_, select, text
from sqlalchemy.orm import Session, aliased

from app.config import settings
from app.database import SessionLocal
from app.models import DocumentMergeProposal, DuplicateCheck, DuplicateKey, DuplicateLook, FileRecord
from app.utils.duplicate_look import (
    BETTER_NEW,
    EQUAL,
    Look,
    Quality,
    Verdict,
    alike,
    better,
    coarse,
    coarsely_alike,
    first_pages_alike,
    quality,
    read_look,
    telling,
)
from app.utils.duplicate_rules import (
    KIND_INSIDE,
    KIND_MORE,
    Comparison,
    Content,
    compare,
    compare_looks,
    has_text,
    search_keys,
)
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
#: Results this close to the best one are as good; the more complete document is taken then.
_AS_SURE = 3
#: So many more copies are looked at before a new version is called the better one.
_MORE_COPIES = 3
#: Less alike than this, even when drawn very small, are only different pictures.
_COARSELY = 0.7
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


def store_look(db: Session, file_id: int, look: Look | None) -> bytes | None:
    """Write how the first page of a document without text looks and return it; the caller commits.

    Nothing is returned for a page that says too little. That it was looked at is written all the same.
    """
    small = look.pages[0].small if look is not None and telling(look) else None
    db.execute(delete(DuplicateLook).where(DuplicateLook.file_id == file_id))
    db.execute(
        insert(DuplicateLook).values(file_id=file_id, small=small, coarse=coarse(small) if small is not None else None)
    )
    return small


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


def _best(db: Session, record: FileRecord, new: Content, keys: set[int]) -> list[tuple[FileRecord, Comparison]]:
    """Return the document that is most likely the same and after it others that are as likely.

    One that is filed comes before one that waits itself. Of several copies the most complete one comes first: next to
    a photo of page 1 alone every new scan would look like the better version.
    """
    ids = _candidates(db, record, keys)
    if not ids:
        return []
    waiting = {
        int(row.file_id)
        for row in db.query(DuplicateCheck.file_id).filter(
            DuplicateCheck.file_id.in_(ids), DuplicateCheck.state == HELD
        )
    }
    found = []
    for other in db.query(FileRecord).filter(FileRecord.id.in_(ids)):
        result = compare(new, content_of(other))
        found.append((result.percent - 15 * (int(other.id) in waiting), other, result))
    top = max((sure for sure, _other, _result in found), default=0)
    copies = [(other, result) for sure, other, result in found if sure >= top - _AS_SURE]
    # Among equally good ones the first that came is the original.
    return sorted(copies, key=lambda one: (-min(one[1].words, one[1].words_back), int(one[0].id)))


def _look_alikes(db: Session, record: FileRecord, small: bytes | None) -> list[tuple[FileRecord, Comparison]]:
    """Return documents without text whose first page looks like *small*, the most similar first."""
    if small is None:
        return []
    rows = (
        db.query(DuplicateLook.file_id, DuplicateLook.coarse)
        .join(FileRecord, FileRecord.id == DuplicateLook.file_id)
        .filter(DuplicateLook.coarse.isnot(None), DuplicateLook.file_id != record.id)
        .filter(_same_owner(record), _in_archive())
        .all()
    )
    shares = coarsely_alike(coarse(small), [row.coarse for row in rows])
    near = sorted(
        ((-share, int(row.file_id)) for share, row in zip(shares, rows, strict=True) if share >= _COARSELY),
    )[:_CANDIDATES]
    found = []
    for _share, file_id in near:
        look, other = db.get(DuplicateLook, file_id), db.get(FileRecord, file_id)
        if look is not None and other is not None and file_id != record.split_parent_id:
            waiting = check_of(db, file_id)
            result = compare_looks(first_pages_alike(small, look.small))
            sure = result.percent - 15 * (waiting is not None and waiting.state == HELD)
            found.append((sure, other, result))
    found.sort(key=lambda one: (-one[0], int(one[1].id)))
    return [(other, result) for _sure, other, result in found]


def _compared(record: FileRecord, other: FileRecord, looks: tuple[Look, Look] | None = None) -> Comparison:
    """Compare two documents by their content, or by their pages alone where the new one has no text."""
    if has_text(record.ocr_text):
        return compare(content_of(record), content_of(other), alike(*looks) if looks else None)
    # A page that only one of them has makes them different, whichever it is.
    return compare_looks(min(alike(*looks), alike(*reversed(looks))) if looks else 0.0)


# ---------------------------------------------------------------------------
# Holding
# ---------------------------------------------------------------------------


def _takes_part(db: Session, record: FileRecord, filed: bool) -> bool:
    """Whether a document is new and its owner can be asked. *filed* is Tribe post that waited for its person."""
    from app.services.tribe_invitations import has_no_login

    if record.is_duplicate or record.assignment_pending or record.superseded_by_id:
        return False
    if record.processed_file_path and not filed:
        return False
    if record.owner_id and has_no_login(db, str(record.owner_id)):  # nobody would ever answer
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


def hold_tribe_post(file_id: int | None, payload: dict[str, Any]) -> bool:
    """Say whether post of a Tribe has to wait for the answer of the person it was just given to.

    Until then nobody could say in whose archive to look. The letter is filed already, only its delivery waits:
    *payload* says how to go on with it.
    """
    if not file_id or not settings.duplicate_check_enabled:
        return False
    try:
        with SessionLocal() as db:
            record = db.get(FileRecord, file_id)
            if record is None or not record.tribe_intake:
                return False
            return _check(db, file_id, str(record.ocr_text or ""), stored_metadata(record), payload, filed=True)
    except Exception as error:  # noqa: BLE001 - as above
        logger.warning("Duplicate check of Tribe post %s failed: %s", file_id, type(error).__name__)
        return False


def _check(
    db: Session,
    file_id: int,
    content: str,
    metadata: dict[str, Any],
    payload: dict[str, Any],
    *,
    filed: bool = False,
) -> bool:
    record = db.get(FileRecord, file_id)
    if record is None:
        return False
    check = check_of(db, file_id)
    if check is not None and check.state != CLEAR:
        if check.state == HELD:  # processed again while it waits
            check.payload = json.dumps(payload, ensure_ascii=False, default=str)
            db.commit()
        return bool(check.state == HELD)
    taking_part = _takes_part(db, record, filed)
    look = None if has_text(content) or not taking_part else read_look(_drawable(record))  # drawn before the lock
    _lock(db, record.owner_id)
    keys = store_keys(db, file_id, content)
    if not taking_part:
        db.commit()
        return False
    small = None if has_text(content) else store_look(db, file_id, look)
    # Stored now and not only when it is filed, because the next copy may come before that.
    record.ocr_text = content or None
    record.ai_metadata = json.dumps({**stored_metadata(record), **metadata}, ensure_ascii=False, default=str)
    found = _best(db, record, content_of(record), keys) if keys else _look_alikes(db, record, small)
    limit = settings.duplicate_check_percent
    if not found or found[0][1].percent < limit - _NEAR:
        db.commit()
        return False
    other, result = found[0]
    copies = [int(copy.id) for copy, _result in found[1:]]

    def hold() -> None:
        if not filed:
            record.document_title = document_title(metadata, record.original_filename)
        _hold(db, record, other, result, payload)

    if keys and result.percent >= limit:
        hold()  # releases the lock; the pages are looked at afterwards
        _look_at_both(db, file_id, copies=copies)
        return True
    db.commit()
    new, old = look or read_look(_drawable(record)), read_look(_drawable(other))
    if new is None or old is None:
        return False
    looks = new, old
    result = _compared(record, other, looks)
    if result.percent < limit:
        return False
    _lock(db, record.owner_id)
    twin = check_of(db, int(other.id))
    if twin is not None and twin.state == HELD and twin.other_id == file_id:
        db.commit()
        return False
    hold()
    _look_at_both(db, file_id, looks, copies)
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


def _look_at_both(
    db: Session,
    file_id: int,
    looks: tuple[Look | None, Look | None] | None = None,
    copies: Sequence[int] = (),
) -> None:
    """Add to a question how much the pages look alike and which version is the better one.

    *copies* are other documents that are as likely the same. Where the new version is better than the first one but
    not better than one of these, the question is about that one.
    """
    try:
        check = check_of(db, file_id)
        record, other = db.get(FileRecord, file_id), db.get(FileRecord, check.other_id or 0) if check else None
        if check is None or record is None or other is None:
            return
        new, old = looks or (read_look(_drawable(record)), read_look(_drawable(other)))
        details = _with_looks(details_of(check), new, old)
        for copy in copies[:_MORE_COPIES] if details["better"] == BETTER_NEW else ():
            another = db.get(FileRecord, copy)
            if another is None or another.superseded_by_id or another.owner_id != record.owner_id:
                continue
            look = read_look(_drawable(another))
            result = _compared(record, another, (new, look) if new and look and not has_text(record.ocr_text) else None)
            if result.percent < settings.duplicate_check_percent:
                continue
            found = _with_looks(asdict(result), new, look)
            if found["better"] != BETTER_NEW:
                _hold(db, record, another, result, None)
                details = found
                break
        check.details = json.dumps(details, ensure_ascii=False)
        db.commit()
    except Exception as error:  # noqa: BLE001 - the question stands without it
        db.rollback()
        logger.warning("Could not compare the pages of file %s: %s", file_id, type(error).__name__)


def _with_looks(details: dict[str, Any], new: Look | None, old: Look | None) -> dict[str, Any]:
    marks = [quality(look) if look else None for look in (new, old)]
    verdict = better(marks[0], marks[1], words=details["words"] or 0, words_back=details["words_back"] or 0)
    return {
        **details,
        "look": round(100 * alike(new, old)) if new and old else None,
        "quality": {"new": marks[0] and asdict(marks[0]), "old": marks[1] and asdict(marks[1])},
        "better": verdict.better,
        "better_reasons": list(verdict.reasons),
    }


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
            or_(
                FileRecord.processed_file_path.is_(None),
                FileRecord.tribe_intake.is_(True),  # filed before it had its person, but not delivered
            ),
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
        found = _search_again(db, record)
        if settings.duplicate_check_enabled and found and found[0][1].percent >= settings.duplicate_check_percent:
            _hold(db, record, *found[0], None)
            _look_at_both(db, int(record.id), copies=[int(copy.id) for copy, _result in found[1:]])
            continue
        check.state, check.decided_at = SEPARATE, _now()
        close_for_file(db, KIND_DUPLICATE, int(record.id), state=STATE_OBSOLETE)
        db.commit()
        _queue_filing(int(record.id))
        released += 1
    return released


def _search_again(db: Session, record: FileRecord) -> list[tuple[FileRecord, Comparison]]:
    """Return what the archive holds of a document that was compared before."""
    content = str(record.ocr_text or "")
    if has_text(content):
        return _best(db, record, content_of(record), search_keys(content))
    look = db.get(DuplicateLook, record.id)
    return _look_alikes(db, record, look.small if look else None)


def index_looks(db: Session, seconds: float) -> int:
    """Draw the first page of documents without text that were not looked at yet, for at most so many *seconds*.

    Commits after each document, because drawing one can take seconds.
    """
    end, done, after = time.monotonic() + seconds, 0, 0
    nothing = exists().where(DuplicateKey.file_id == FileRecord.id, DuplicateKey.key == NOTHING)
    while time.monotonic() < end:
        record = (
            db.query(FileRecord)
            .filter(
                FileRecord.id > after,
                or_(nothing, FileRecord.ocr_text.is_(None)),
                FileRecord.processed_file_path.isnot(None),
                _in_archive(),
                ~exists().where(DuplicateLook.file_id == FileRecord.id),
            )
            .order_by(FileRecord.id)
            .first()
        )
        if record is None:
            break
        after, path = int(record.id), _drawable(record)
        db.commit()  # nothing is kept open while the page is drawn
        store_look(db, after, read_look(path, 1))
        db.commit()
        done += 1
    return done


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
