"""Tell the owner of a matter once when a reply did not arrive by the day they were waiting for (#1938).

A matter waits until ``waiting_until``. An incoming letter ends that (:func:`app.services.matters.attach`), so a matter
that still waits the day after has no reply. Its owner hears about it through the channels of the reminders for dates
and payments, and the matter is open again. That change is also the mark that the reminder went out; the day stays on
the matter, so that its page can say what did not arrive.
"""

from __future__ import annotations

import datetime as dt
import logging

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, Matter, MatterDocument
from app.services.matters import BY_RULE, LINKED, OPEN, WAITING
from app.utils.attention_items import is_sensitive
from app.utils.fact_reminders import MAX_LISTED, REMINDER_HOUR, instance_now, language_of_owner, notify_owner
from app.utils.i18n import format_date, translate

logger = logging.getLogger(__name__)


def missing_replies(db: Session, today: dt.date, *, again: bool = False) -> dict[str, list[Matter]]:
    """Return the matters whose reply did not arrive in time, by owner.

    With *again* those that the owner was told about today are included: the daily mail lists them as well.
    """
    wanted = and_(Matter.state == WAITING, Matter.waiting_until < today)
    if again:
        yesterday = today - dt.timedelta(days=1)
        wanted = or_(wanted, and_(Matter.state == OPEN, Matter.waiting_until == yesterday))
    grouped: dict[str, list[Matter]] = {}
    has_letters = (
        db.query(MatterDocument.matter_id)
        .join(FileRecord, FileRecord.id == MatterDocument.file_id)
        .filter(MatterDocument.status == LINKED)
    )
    rows = db.query(Matter).filter(wanted, Matter.owner_id.isnot(None), Matter.id.in_(has_letters))
    for matter in rows.order_by(Matter.waiting_until, Matter.id):
        grouped.setdefault(str(matter.owner_id), []).append(matter)
    return grouped


def reply_line(db: Session, matter: Matter, locale: str | None) -> str:
    """Return one line about a matter. With a sensitive letter in it, it is not named."""
    letters = (
        db.query(FileRecord)
        .join(MatterDocument, MatterDocument.file_id == FileRecord.id)
        .filter(MatterDocument.matter_id == matter.id, MatterDocument.status == LINKED)
    )
    hidden = any(is_sensitive(letter) for letter in letters)
    title = translate("replies.private", locale) if hidden else str(matter.title)
    return translate("replies.line", locale, title=title, date=format_date(matter.waiting_until, locale or "en"))


def _tell(db: Session, owner_id: str, matters: list[Matter]) -> None:
    locale = language_of_owner(db, owner_id)
    count = len(matters)
    suffix = "one" if count == 1 else "many"
    lines = [f"- {reply_line(db, matter, locale)}" for matter in matters[:MAX_LISTED]]
    if count > MAX_LISTED:
        lines.append(translate("reminders.more", locale, count=count - MAX_LISTED))
    base = (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
    path = f"/matters/{matters[0].id}" if count == 1 else "/matters"
    lines += [translate("replies.unlinked", locale), f"{base}{path}"]
    notify_owner(
        db,
        owner_id,
        title=translate(f"replies.title_{suffix}", locale, count=count),
        detail="\n".join(lines),
        push_key=f"replies.push_{suffix}",
        count=count,
    )


def send_reply_reminders(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """Remind every owner once about replies that did not arrive. Safe to repeat. Returns counts only."""
    local = instance_now(now)
    if local.hour < REMINDER_HOUR:
        return {"owners": 0, "matters": 0}
    owners = told = 0
    for owner_id, matters in missing_replies(db, local.date()).items():
        try:
            _tell(db, owner_id, matters)
        except Exception as exc:  # noqa: BLE001 - one owner must not stop the others
            logger.warning("Reminder about a reply failed for one owner (%s)", type(exc).__name__)
            continue
        for matter in matters:
            # Only from "waiting": a letter or the person may have changed the matter in this moment.
            db.query(Matter).filter(
                Matter.id == matter.id, Matter.state == WAITING, Matter.waiting_until == matter.waiting_until
            ).update(
                {"state": OPEN, "state_source": BY_RULE, "state_at": dt.datetime.now(dt.timezone.utc)},
                synchronize_session=False,
            )
        db.commit()
        owners += 1
        told += len(matters)
    return {"owners": owners, "matters": told}
