"""Answer one open question from a link, without signing in (#1586).

Whoever holds the link may answer exactly one question as exactly one person, once, within two weeks. Nothing else:
no session is created, no other document is shown, and settings, passwords and deletion are not reachable.

Only the SHA-256 hash of the secret is stored. The page answers "no longer open" for every link that cannot be used,
whatever the reason, so nobody learns whether a secret ever existed. Opening a link never changes anything, because
mail programs open links on their own; only the button on the page does.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import secrets
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import AttentionAnswerLink, AttentionItem, DocumentSplitProposal, FileRecord, UserProfile
from app.services.account_deletion import deletion_blocked
from app.utils.attention_items import (
    KIND_AGENT_QUESTION,
    KIND_SPLIT,
    LATER_DAYS,
    OPEN_WEB,
    STATE_OPEN,
    NotAllowed,
    answer_question,
    can_answer,
    context_of,
    is_reversible,
    options_of,
    undo_answer,
    without_later,
)
from app.utils.protection import effective_level, rank

logger = logging.getLogger(__name__)

LINK_DAYS = 14
UNDO_HOURS = 24
#: Page pictures are shown for documents up to this protection level only (#1577).
PREVIEW_LIMIT = "C"
MAX_PREVIEW_PAGES = 12
CHANNEL = "link"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _utc(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def base_url() -> str:
    """Return the public address of this instance, without a slash at the end."""
    return (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")


def hash_token(token: str) -> str:
    """Return the SHA-256 hex digest under which a secret is stored."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_proof(token: str) -> str:
    """Return the CSRF token of the page for *token*.

    It is derived from the secret instead of a session, because the page must not create one.
    """
    key = str(settings.session_secret or "").encode()
    return hmac.new(key, f"answer-link-csrf:{token}".encode(), hashlib.sha256).hexdigest()


def is_csrf_proof(token: str, proof: str) -> bool:
    """Return whether *proof* came from the page for *token*."""
    return hmac.compare_digest(csrf_proof(token).encode(), proof.encode())


def answers_by_link(item: AttentionItem) -> list[dict[str, str]]:
    """Return the answers a link may give. "Fix in DocuElevate" needs a sign-in, so it is not among them.

    Answers that decide on a tax entry are given on the web page only, which shows what each one does (#1581).
    """
    if item.kind == KIND_AGENT_QUESTION and context_of(item).get("tax_item_id"):
        return []
    return [option for option in without_later(options_of(item)) if option["key"] != OPEN_WEB]


def issue_answer_link(db: Session, item: AttentionItem, recipient_owner_id: str, *, commit: bool = True) -> str:
    """Create a link with which *recipient_owner_id* can answer *item*, and return its full address.

    Raises :class:`NotAllowed` when this person may not answer the item, or not by link. Commits,
    unless the caller does so once its message went out.
    """
    if not can_answer(db, item, recipient_owner_id) or not answers_by_link(item):
        raise NotAllowed("no answer link for this person and question")
    token = secrets.token_urlsafe(32)
    db.add(
        AttentionAnswerLink(
            token_hash=hash_token(token),
            item_id=item.id,
            owner_id=recipient_owner_id,
            expires_at=_now() + dt.timedelta(days=LINK_DAYS),
        )
    )
    if commit:
        db.commit()
    return f"{base_url()}/a/{token}"


def _find(db: Session, token: str) -> tuple[AttentionAnswerLink, AttentionItem] | None:
    """Return the link and its question while the person may still act; used links are included."""
    if not token or len(token) > 128:
        return None
    link = db.query(AttentionAnswerLink).filter(AttentionAnswerLink.token_hash == hash_token(token)).first()
    item = db.get(AttentionItem, link.item_id) if link is not None else None
    if link is None or item is None:
        return None
    owner_id = str(link.owner_id)
    blocked = db.query(UserProfile.id).filter(UserProfile.user_id == owner_id, UserProfile.is_blocked.is_(True)).first()
    if blocked or deletion_blocked(db, owner_id) or not can_answer(db, item, owner_id):
        return None
    if item.file_id and db.query(FileRecord.id).filter(FileRecord.id == item.file_id).first() is None:
        return None  # in the trash
    return link, item


def open_link(db: Session, token: str) -> tuple[AttentionAnswerLink, AttentionItem] | None:
    """Return the link and its question when it can be answered now, else ``None``. Changes nothing."""
    found = _find(db, token)
    if found is None:
        return None
    link, item = found
    if link.used_at is not None or _utc(link.expires_at) <= _now() or item.state != STATE_OPEN:
        return None
    return found


def answer(db: Session, token: str, answer_key: str) -> tuple[AttentionItem, dict[str, Any], bool] | None:
    """Answer the question behind *token*; return item, result and whether it can be undone.

    ``None`` means the link cannot be used (any more) or the answer is not one of the question's. Of two attempts at
    the same moment only one wins, because the link is claimed in one statement.
    """
    found = open_link(db, token)
    if found is None:
        return None
    link, item = found
    if answer_key not in {option["key"] for option in answers_by_link(item)} | set(LATER_DAYS):
        return None
    claimed = (
        db.query(AttentionAnswerLink)
        .filter(AttentionAnswerLink.id == link.id, AttentionAnswerLink.used_at.is_(None))
        .update({"used_at": _now()}, synchronize_session=False)
    )
    if claimed != 1:
        db.rollback()
        return None
    try:
        # Commits the claim together with the answer; an exception takes both back.
        item, result = answer_question(db, int(item.id), answer_key, str(link.owner_id), CHANNEL)
    except Exception:
        db.rollback()
        raise
    return item, result, is_reversible(item)


def undo(db: Session, token: str) -> AttentionItem | None:
    """Take back the answer given with *token* within a day; the link then works again. ``None``: not possible."""
    found = _find(db, token)
    if found is None:
        return None
    link, item = found
    if link.used_at is None or _utc(link.used_at) <= _now() - dt.timedelta(hours=UNDO_HOURS):
        return None
    if item.answered_via != CHANNEL or item.answered_by != link.owner_id:
        return None
    link.used_at = None
    if not undo_answer(db, item, str(link.owner_id)):
        db.rollback()
        return None
    return item


def preview_pages(db: Session, item: AttentionItem) -> list[dict[str, int]]:
    """Return ``{start, end}`` of each proposed document of a scan, when its pages may be shown without sign-in.

    Not for private documents, and not above level C; a document that was not classified yet counts as strict.
    """
    from app.utils.split_edit import load_data, ranges_of

    if item.kind != KIND_SPLIT:
        return []
    record = db.get(FileRecord, item.file_id)
    if record is None or record.is_private or rank(effective_level(record)) > rank(PREVIEW_LIMIT):
        return []
    row = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == item.file_id).first()
    if row is None:
        return []
    return [{"start": first + 1, "end": last + 1} for first, last in ranges_of(load_data(row))][:MAX_PREVIEW_PAGES]
