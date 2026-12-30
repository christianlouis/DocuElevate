"""Letters an assistant wrote and wants to have sent, until the person decides.

An assistant writes a draft and asks for it to be sent; that opens a question on a card. The person reads the letter, sees
the price and sends it, or refuses. Only an assistant with a permission of its own sends without that, see
:func:`send_now`. The content of the draft says who wrote it (``assistant``), how it should go out (``request``), and who
sent it without a question (``sent_by``).
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from sqlalchemy.orm import Session

from app.models import AttentionItem, FileRecord, LetterDraft, SentLetter
from app.services import letters, reply_drafts
from app.services.letter_layout import page_count
from app.services.letter_pdf import Address, LetterError
from app.services.letterxpress import Options
from app.utils import attention_items as questions

#: So many letters of assistants may lie around unfinished, and so many may wait for the person.
MAX_DRAFTS = 50
MAX_WAITING = 20
#: So many letters go out within 24 hours without the person being asked, so that a mistake cannot empty the credit.
MAX_SENT_A_DAY = 10
#: While a letter is being sent nobody else starts it. Later the server must have stopped in between.
CLAIM_FOR = dt.timedelta(minutes=10)
#: The letter did not go out.
_NOT_SENT = ("failed", "cancelled")

OPEN, REFUSED = "open", "refused"
#: States of a letter for the assistant, besides those of :class:`app.models.SentLetter`.
STATE_DRAFT, STATE_WAITING, STATE_REFUSED, STATE_FILED = "draft", "waiting_for_approval", "refused", "filed_not_sent"


class RequestError(Exception):
    """The letter cannot be changed or requested; the message is safe to show to the assistant."""


def _drafts(db: Session, owner_id: str) -> Any:
    # A quote inside a text is stored as \", so this only finds the entry itself.
    return db.query(LetterDraft).filter(
        LetterDraft.owner_id == owner_id, LetterDraft.content.contains('"assistant": "', autoescape=True)
    )


def drafts_of(db: Session, owner_id: str, offset: int, limit: int) -> tuple[list[LetterDraft], int]:
    """Return one page of the letters assistants wrote for this person, the newest first, and how many there are."""
    query = _drafts(db, owner_id)
    return query.order_by(LetterDraft.id.desc()).offset(offset).limit(limit).all(), query.count()


def find(db: Session, owner_id: str, draft_id: int) -> LetterDraft | None:
    """Return one letter an assistant wrote for this person. Letters of the person's own are not found."""
    return _drafts(db, owner_id).filter(LetterDraft.id == draft_id).one_or_none()


def has_room(db: Session, owner_id: str) -> bool:
    """Whether an assistant may begin another letter."""
    return _drafts(db, owner_id).filter(LetterDraft.filed_at.is_(None)).count() < MAX_DRAFTS


def _put(db: Session, draft: LetterDraft, **values: Any) -> None:
    """Set these entries of the content, or remove them with None."""
    content = {key: one for key, one in reply_drafts.content_of(draft).items() if key not in values}
    content.update({key: one for key, one in values.items() if one is not None})
    draft.content = json.dumps(content, ensure_ascii=False)
    db.flush()


def mark(db: Session, draft: LetterDraft, assistant: str) -> None:
    """Note who wrote the letter. A refused wish is forgotten, because the letter is another one now. Caller commits."""
    _put(db, draft, assistant=assistant, request=None)


def wish_of(draft: LetterDraft) -> dict[str, Any] | None:
    """Return how an assistant wants the letter to go out, while the person has not decided."""
    wish = reply_drafts.content_of(draft).get("request")
    return wish if wish and wish["state"] == OPEN else None


def _sent(db: Session, draft: LetterDraft) -> SentLetter | None:
    if draft.filed_file_id is None:
        return None
    return (
        db.query(SentLetter)
        .filter_by(owner_id=draft.owner_id, file_id=draft.filed_file_id)
        .filter(SentLetter.status != "prepared")
        .order_by(SentLetter.id.desc())
        .first()
    )


def wish_for_file(db: Session, owner_id: str, file_id: int) -> dict[str, Any] | None:
    """Return the open wish for a filed letter that did not go out yet, for the form that sends it."""
    draft = db.query(LetterDraft).filter_by(owner_id=owner_id, filed_file_id=file_id).first()
    if draft is None or _sent(db, draft) is not None:
        return None
    wish = wish_of(draft)
    return {key: wish[key] for key in ("registered", "color", "duplex")} if wish else None


def state_of(db: Session, draft: LetterDraft) -> tuple[str, dict[str, Any] | None]:
    """Return where the letter stands, and how it was sent."""
    sent = _sent(db, draft)
    if sent is not None:
        return str(sent.status), letters.letter_view(sent)
    wish = reply_drafts.content_of(draft).get("request")
    if wish:
        return (STATE_WAITING if wish["state"] == OPEN else STATE_REFUSED), None
    return (STATE_FILED if draft.filed_at is not None else STATE_DRAFT), None


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _is_claimed(content: dict[str, Any]) -> bool:
    since = content.get("sending_since")
    return bool(since) and dt.datetime.fromisoformat(since) > _now() - CLAIM_FOR


def check_changeable(draft: LetterDraft) -> None:
    """Refuse a change of what the person may be reading right now.

    Raises:
        RequestError: The letter waits for the person or is filed.
    """
    if draft.filed_at is not None:
        raise RequestError("This letter is filed already and stays as it is. Write a new one.")
    if _is_claimed(reply_drafts.content_of(draft)):
        raise RequestError("This letter is being sent right now.")
    if wish_of(draft) is not None:
        raise RequestError("This letter waits for the user and cannot be changed. They can refuse it first.")


def _check_sendable(db: Session, draft: LetterDraft, registered: str) -> dict[str, Any]:
    """Return the content of a letter that can go out by post, or raise :class:`RequestError`."""
    content = reply_drafts.content_of(draft)
    if draft.filed_at is None and (gaps := reply_drafts.gaps_of(db, draft, content)):
        raise RequestError("The letter is not complete. Missing: " + ", ".join(gaps))
    if reply_drafts.way_of(db, draft) == "signature":
        raise RequestError("This letter needs a signature by hand on paper. The user has to print and sign it.")
    if registered and content["recipient"].get("country"):
        raise RequestError("Registered letters only work within Germany. Choose registered=no.")
    return content


def request_sending(
    db: Session, draft: LetterDraft, *, registered: str, color: bool, duplex: bool
) -> tuple[AttentionItem, dict[str, int]]:
    """Ask the person to send the letter. Returns the question, and pages and price. The caller commits.

    Only the number of pages goes to the letter service, for the price.

    Raises:
        RequestError: The letter is not complete, waits already, or cannot be sent by post.
        LetterError: The PDF cannot be made, or the service does not name a price.
    """
    check_changeable(draft)
    owner_id, content = str(draft.owner_id), _check_sendable(db, draft, registered)
    abroad = bool(content["recipient"].get("country"))
    waiting = db.query(AttentionItem).filter_by(
        kind=questions.KIND_LETTER, owner_id=owner_id, state=questions.STATE_OPEN
    )
    if waiting.count() >= MAX_WAITING:
        raise RequestError("Too many letters wait for the user. Wait until they decided.")
    pages = page_count(reply_drafts.printed(db, draft, content))
    options = Options(color=color, duplex=duplex, abroad=abroad, registered=registered)
    quote = letters.quote(db, owner_id, pages, options)
    wish = {
        "state": OPEN,
        "registered": registered,
        "color": color,
        "duplex": duplex,
        "at": _now().isoformat(),
        **quote,
    }
    _put(db, draft, request=wish)
    return questions.produce_letter(db, draft, str(content["assistant"])), quote


def _claim(db: Session, draft: LetterDraft) -> None:
    """Take the letter for sending. Of two calls at the same time only one gets it. Commits."""
    before = str(draft.content)
    content = json.loads(before)
    if _is_claimed(content):
        raise RequestError("This letter is being sent right now. Look at it again with get_letter.")
    after = json.dumps({**content, "sending_since": _now().isoformat()}, ensure_ascii=False)
    taken = (
        db.query(LetterDraft)
        .filter(LetterDraft.id == draft.id, LetterDraft.content == before)
        .update({LetterDraft.content: after}, synchronize_session=False)
    )
    db.commit()
    if not taken:
        raise RequestError("This letter was just changed or is being sent. Look at it again with get_letter.")
    db.refresh(draft)


def _sent_today(db: Session, owner_id: str) -> int:
    return (
        db.query(SentLetter.id)
        .join(LetterDraft, LetterDraft.filed_file_id == SentLetter.file_id)
        .filter(SentLetter.owner_id == owner_id, SentLetter.confirmed_at > _now() - dt.timedelta(days=1))
        .filter(LetterDraft.content.contains('"sent_by": "', autoescape=True))
        .count()
    )


def send_now(
    db: Session, draft: LetterDraft, assistant: str, *, registered: str, color: bool, duplex: bool
) -> SentLetter:
    """File the letter and hand it to the letter service without asking the person. Works once per letter. Commits.

    The caller has checked that the person allowed exactly this.

    Raises:
        RequestError: The letter is not complete, went out already, or too many did today.
        ReplyError: It cannot be filed.
        LetterError: It was not sent. It stays filed, and the call may be repeated.
    """
    owner_id = str(draft.owner_id)
    content = _check_sendable(db, draft, registered)
    if (content.get("request") or {}).get("state") == REFUSED:
        raise RequestError("The user refused to send this letter. Ask them what to change.")
    if letters.account_of(db, owner_id) is None:
        raise LetterError("not_connected")
    _claim(db, draft)
    try:
        before = _sent(db, draft)
        if before is not None and before.status == "cancelled" and not before.is_test:
            # Whoever took it back, or the service that read another address, had a reason.
            raise RequestError("This letter was taken back. Ask the user, and write a new one if they want it.")
        if before is not None and before.status != "failed" and not before.is_test:
            raise RequestError("This letter went out already. It is never sent twice.")
        if _sent_today(db, owner_id) >= MAX_SENT_A_DAY:
            raise RequestError(
                f"At most {MAX_SENT_A_DAY} letters a day go out without the user. Use request_letter_sending."
            )
        if draft.filed_at is None:
            record = reply_drafts.file_draft(db, draft)
        else:
            found = db.get(FileRecord, draft.filed_file_id) if draft.filed_file_id else None
            if found is None or found.deleted_at is not None:
                raise RequestError("The user deleted this letter.")
            record = found
        ready = letters.prepare(
            db,
            owner_id,
            record,
            Address(**content["recipient"]),
            cover=False,  # the address already stands in the window
            color=color,
            duplex=duplex,
            registered=registered,
        )
        letter = db.query(SentLetter).filter_by(id=ready["id"], owner_id=owner_id).one()
        # Noted before the letter leaves, so that it counts for today whatever happens then.
        _put(db, draft, sent_by=assistant)
        db.commit()
        letters.send(db, owner_id, letter, record)
        if letter.status not in _NOT_SENT:
            settle(db, draft, actor=owner_id, sent=True)
            db.commit()
        return letter
    finally:
        db.rollback()  # nothing is left open when it did not work; what was done is committed
        db.refresh(draft)
        _put(db, draft, sending_since=None)
        db.commit()


def refuse(db: Session, draft: LetterDraft) -> None:
    """The person does not want the letter sent. The text stays. The caller commits."""
    wish = wish_of(draft)
    if wish is not None:
        _put(db, draft, request={**wish, "state": REFUSED})


def settle(db: Session, draft: LetterDraft | None, *, actor: str | None = None, sent: bool = False) -> None:
    """Close the question about a letter that was sent or thrown away. The caller commits."""
    if draft is None:
        return
    rows = db.query(AttentionItem).filter_by(
        kind=questions.KIND_LETTER, owner_id=draft.owner_id, state=questions.STATE_OPEN
    )
    for item in rows:
        if questions.context_of(item).get("draft_id") == draft.id:
            item.state = questions.STATE_ANSWERED if sent else questions.STATE_OBSOLETE
            item.answered_by, item.answered_at = actor, _now()
            item.answered_via = "web" if sent else None


def settle_sent(db: Session, owner_id: str, file_id: int | None) -> None:
    """Close the question about the letter that was filed as this document. The caller commits."""
    if file_id is not None:
        draft = db.query(LetterDraft).filter_by(owner_id=owner_id, filed_file_id=file_id).first()
        settle(db, draft, actor=owner_id, sent=True)
