"""The two questions the new interface asks next to the letter: who is it for, and is a page missing (#1753).

Nothing here uses AI. The likely people come from the identity profiles and learned numbers of the letter's own Tribe.
"""

import html
import json
import logging
import re
import subprocess  # noqa: S404 - fixed argument list, no shell
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Request
from sqlalchemy import exists
from sqlalchemy.orm import Session, load_only

from app.models import AttentionItem, FileRecord, RecipientProfile
from app.utils.attention_items import BY_OWNER, KIND_ASSIGN, STATE_ANSWERED, visible_items
from app.utils.learned_identifiers import match
from app.utils.page_completeness import INCOMPLETE, RESCAN_LOOKBACK_DAYS, completeness_detail
from app.utils.recipient_classifier import Profile, classify, profile_from_row
from app.utils.shelf import was_split
from app.utils.stack_letters import missing_pages
from app.utils.start_page import own_files
from app.utils.tribe_people import Person

logger = logging.getLogger(__name__)

KIND_MISSING_PAGE = "missing_page"
"""Only stored as an answered item, once somebody keeps an incomplete letter as it is."""

SIGNAL_LEARNED = "learned"
MAX_REASONS = 2
MARK_TIMEOUT_SECONDS = 10
_WORD = re.compile(r'<word xMin="([\d.]+)" yMin="([\d.]+)" xMax="([\d.]+)" yMax="([\d.]+)">(.*?)</word>')
_PAGE = re.compile(r'<page width="([\d.]+)" height="([\d.]+)"')


@dataclass
class Likely:
    """The people a letter is probably for, and what on the letter says so."""

    people: list[Person] = field(default_factory=list)
    reasons: list[dict[str, str]] = field(default_factory=list)


def likely_people(db: Session, record: FileRecord, members: list[Person]) -> Likely:
    """Return who of *members* the letter is probably for, the surest first.

    *members* must be people of the letter's own Tribe; nobody else is ever returned. A reason is
    ``{"signal", "value", "name"}``; ``value`` is only set for what is printed on the letter as a name or address.
    """
    by_id = {str(person.user_id): person for person in members if person.user_id}
    text = str(record.ocr_text or "")
    rows = db.query(RecipientProfile).filter(RecipientProfile.tribe_id == record.tribe_id).all()
    profiles = [profile_from_row(row) for row in rows]
    described = {profile.user_id for profile in profiles if profile.kind == "person"}
    # Without a profile the name in the account has to do. A first name alone says too little.
    profiles += [
        Profile(label=person.name, user_id=user_id, names=[person.name])
        for user_id, person in by_id.items()
        if user_id not in described and len(person.name.split()) > 1
    ]

    found = Likely()
    for user_id in match(db, str(record.tribe_id), text):
        if user_id in by_id:
            found.people.append(by_id[user_id])
            found.reasons.append({"signal": SIGNAL_LEARNED, "value": "", "name": by_id[user_id].name})
    result = classify(text, profiles, None)
    for user_id in result.recipients:
        if user_id in by_id and by_id[user_id] not in found.people:
            found.people.append(by_id[user_id])
    for entry in result.evidence:
        shown = entry["value"] if entry["signal"].startswith("name") or entry["signal"] == "address" else ""
        reason = {"signal": entry["signal"], "value": shown, "name": entry["profile"]}
        if found.people and reason not in found.reasons:
            found.reasons.append(reason)
    del found.reasons[MAX_REASONS:]
    return found


def letters_without_person(db: Session, owner_id: str | None) -> list[FileRecord]:
    """Return the letters of shared intakes that *owner_id* may give to somebody, in the order of the questions."""
    ids = [item.file_id for item in visible_items(db, owner_id) if item.kind == KIND_ASSIGN and item.file_id]
    records = {
        record.id: record
        for record in db.query(FileRecord).filter(FileRecord.id.in_(ids), FileRecord.assignment_pending.is_(True))
    }
    return [records[file_id] for file_id in dict.fromkeys(ids) if file_id in records]


def incomplete_letters(
    db: Session, request: Request, owner_id: str | None, now: datetime | None = None
) -> list[FileRecord]:
    """Return the user's own recent letters that lack a page and were not kept as they are, newest first."""
    since = (now or datetime.now(timezone.utc)) - timedelta(days=RESCAN_LOOKBACK_DAYS)
    kept = exists().where(AttentionItem.file_id == FileRecord.id, AttentionItem.kind == KIND_MISSING_PAGE)
    query = own_files(db.query(FileRecord), request, owner_id).filter(
        FileRecord.page_completeness == INCOMPLETE,
        FileRecord.superseded_by_id.is_(None),
        FileRecord.is_duplicate.is_(False),
        FileRecord.assignment_pending.is_(False),
        FileRecord.created_at >= since,
        ~kept,
        ~was_split(),  # its letters are asked about instead
    )
    columns = (FileRecord.document_title, FileRecord.original_filename, FileRecord.page_completeness)
    query = query.options(load_only(*columns, FileRecord.page_completeness_detail))
    return query.order_by(FileRecord.id.desc()).limit(100).all()


def keep_incomplete(db: Session, record: FileRecord, actor: str | None) -> None:
    """Remember that the letter is fine without its missing page, so that nobody is asked again. Commits."""
    already = db.query(AttentionItem.id).filter_by(kind=KIND_MISSING_PAGE, file_id=record.id).first()
    if already is None:
        db.add(
            AttentionItem(
                kind=KIND_MISSING_PAGE,
                owner_id=record.owner_id,
                tribe_id=record.tribe_id,
                file_id=record.id,
                question=KIND_MISSING_PAGE,
                options="[]",
                answerable_by=json.dumps(BY_OWNER),
                state=STATE_ANSWERED,
                answer_key="keep",
                answered_by=actor,
                answered_via="web",
                answered_at=datetime.now(timezone.utc),
            )
        )
        db.commit()


def gap(record: FileRecord) -> dict[str, Any]:
    """Return what is known about the missing page: how many, which one, how many there should be."""
    count, number = missing_pages(record)
    detail = completeness_detail(record)
    runs = detail.get("runs") or []
    total = runs[0].get("total") if len(runs) == 1 and isinstance(runs[0], dict) else None
    pages = detail.get("page_count")
    return {
        "missing": count,
        "missing_page": number,
        "total": total if isinstance(total, int) else None,
        "pages": pages if isinstance(pages, int) and pages > 0 else 1,
    }


def _plain(word: str) -> str:
    return re.sub(r"\W", "", word).casefold()


def find_on_first_page(pdf_path: str, value: str) -> dict[str, float] | None:
    """Return where *value* is printed on the first page, in percent of the page, or ``None``.

    Reads the text layer of the PDF, so a scan without one has no answer.
    """
    wanted = [word for word in map(_plain, re.split(r"[\s,]+", value)) if word]
    if not wanted:
        return None
    command = ["pdftotext", "-bbox", "-f", "1", "-l", "1", pdf_path, "-"]
    try:
        done = subprocess.run(command, check=True, capture_output=True, timeout=MARK_TIMEOUT_SECONDS)  # noqa: S603
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("Could not read word positions: %s", type(exc).__name__)
        return None
    output = done.stdout.decode("utf-8", "replace")
    page = _PAGE.search(output)
    words = [(*map(float, found[:4]), _plain(html.unescape(found[4]))) for found in _WORD.findall(output)]
    if page is None:
        return None
    width, height = float(page[1]), float(page[2])
    for start in range(len(words) - len(wanted) + 1):
        part = words[start : start + len(wanted)]
        if [word[4] for word in part] != wanted or not width or not height:
            continue
        left, top = min(word[0] for word in part), min(word[1] for word in part)
        right, bottom = max(word[2] for word in part), max(word[3] for word in part)
        return {
            "left": round(100 * left / width, 2),
            "top": round(100 * top / height, 2),
            "width": round(100 * (right - left) / width, 2),
            "height": round(100 * (bottom - top) / height, 2),
        }
    return None
