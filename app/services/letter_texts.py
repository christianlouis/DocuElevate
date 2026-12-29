"""Own texts for letters (#2064): keep a good letter, usually with gaps, and start the next one from it. Private."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import LetterDraft, LetterText
from app.services.reply_drafts import ReplyError, content_of, replace_text

MOST = 100


def texts_of(db: Session, owner_id: str) -> list[LetterText]:
    """Return the person's texts by name."""
    rows = db.query(LetterText).filter(LetterText.owner_id == owner_id).all()
    return sorted(rows, key=lambda row: (str(row.name).casefold(), row.id))


def find(db: Session, owner_id: str, text_id: int) -> LetterText | None:
    """Return a text of this person."""
    return db.query(LetterText).filter_by(id=text_id, owner_id=owner_id).one_or_none()


def keep(db: Session, draft: LetterDraft, name: str) -> LetterText:
    """Keep subject, text and closing of a letter under a name. No address goes along. The caller commits.

    Raises:
        ReplyError: The name is taken, or there are too many texts.
    """
    owner_id, content = str(draft.owner_id), content_of(draft)
    known = texts_of(db, owner_id)
    if any(str(row.name).casefold() == name.casefold() for row in known):
        raise ReplyError("text_name")
    if len(known) >= MOST:
        raise ReplyError("too_many_texts")
    row = LetterText(
        owner_id=owner_id,
        name=name,
        subject=content["subject"],
        body=content["body"],
        closing=content.get("closing") or "",
    )
    db.add(row)
    db.flush()
    return row


def use(db: Session, draft: LetterDraft, row: LetterText) -> None:
    """Put a kept text into a letter; what stood there before can be brought back. The caller commits."""
    parts = {"body": str(row.body), "subject": str(row.subject), "closing": str(row.closing)}
    replace_text(db, draft, {name: value for name, value in parts.items() if value}, by_ai=False, check=[])
