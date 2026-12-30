"""The daily round over open questions: one mail with answer links (#1587) and one push (#1635) per person.

A round has something to say when a question is new, when an unanswered one comes back, or when a date is due. It
never changes the source of a question: no retry, no split, no assignment, nothing on behalf of the person.
"""

from __future__ import annotations

import datetime as dt
import html
import logging
from dataclasses import dataclass, field

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AttentionItem, FileRecord, Matter, NotificationPlan, RegularMailHint, TribeMembership
from app.services.regular_mail import hint_lines, unmailed_hints
from app.utils.answer_links import answers_by_link, base_url, issue_answer_link
from app.utils.attention_feed import push_category, push_data
from app.utils.attention_items import (
    KIND_FACT_DUE,
    KIND_LETTER,
    OPEN_WEB,
    STATE_OPEN,
    card_url,
    comes_back_at,
    context_of,
    describe,
    is_sensitive,
    mark_resurfaced,
    options_of,
    visible_items,
)
from app.utils.decision_cards import card_details
from app.utils.fact_reminders import MIN_CONFIDENCE_FOR_LEAD, Reminder, collect, instance_now
from app.utils.features import feature_enabled
from app.utils.i18n import format_date, format_number, translate
from app.utils.notification_plan import (
    digest_address,
    has_arrived,
    is_quiet,
    is_reachable,
    language_of,
    round_hour,
    stop_token,
    stored_plan,
)
from app.utils.payment_changes import PaymentChange, change_line, payment_changes
from app.utils.question_levels import LEVELS, ROUND_SIZE, Ranked, asked, rank_questions
from app.utils.reply_reminders import missing_replies, reply_line

logger = logging.getLogger(__name__)

#: A round that could not run at its hour is made up for this long, then it waits for the next day.
WINDOW_HOURS = 4


@dataclass
class Round:
    """What one person hears about today: at most one round of questions, none of them can wait."""

    items: list[AttentionItem]
    back: list[AttentionItem]
    new: list[AttentionItem]
    #: More questions than one round holds are open.
    more: bool = False
    reminders: list[Reminder] = field(default_factory=list)
    replies: list[Matter] = field(default_factory=list)
    changes: list[PaymentChange] = field(default_factory=list)
    missing: list[RegularMailHint] = field(default_factory=list)


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _people(db: Session, today: dt.date) -> list[str]:
    """Everyone who may have something to hear about: owners, admins of Tribes with questions, people with dates."""
    is_open = AttentionItem.state == STATE_OPEN
    people = {row[0] for row in db.query(AttentionItem.owner_id).filter(is_open).distinct()}
    if settings.multi_user_enabled:
        tribes = db.query(AttentionItem.tribe_id).filter(is_open, AttentionItem.tribe_id.isnot(None))
        people |= {
            row[0]
            for row in db.query(TribeMembership.user_id).filter(
                TribeMembership.role == "admin", TribeMembership.tribe_id.in_(tribes)
            )
        }
    people |= set(collect(db, today, again=True)) | set(missing_replies(db, today, again=True))
    people |= set(payment_changes(db, today, again=True)) | set(_missing_mail(db))
    return sorted(person for person in people if person)


def _missing_mail(db: Session) -> dict[str, list[RegularMailHint]]:
    """Regular letters that did not arrive and that no mail has named yet (#1947)."""
    return unmailed_hints(db) if feature_enabled("tax_and_deadlines") else {}


def _items_for(db: Session, owner_id: str, now: dt.datetime) -> list[AttentionItem]:
    items = visible_items(db, owner_id, now=now, limit=None)
    if not settings.multi_user_enabled:
        items = [item for item in items if item.owner_id == owner_id]
    return items


def _claim(db: Session, plan: NotificationPlan, now: dt.datetime) -> bool:
    """Take today's round for this person; of two runs at the same moment only one gets it. Commits."""
    midnight = instance_now(now).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(dt.timezone.utc)
    claimed = (
        db.query(NotificationPlan)
        .filter(
            NotificationPlan.id == plan.id,
            or_(NotificationPlan.last_round_at.is_(None), NotificationPlan.last_round_at < midnight),
        )
        .update({"last_round_at": now}, synchronize_session=False)
    )
    db.commit()
    return claimed == 1


def _is_time(plan: NotificationPlan, local: dt.datetime) -> bool:
    start = round_hour(plan)
    return start <= local.hour < start + WINDOW_HOURS and not is_quiet(plan, local.hour)


def _collect(db: Session, plan: NotificationPlan, previous: dt.datetime | None, now: dt.datetime) -> Round:
    """Pick today's questions: the most urgent level first, within a level what comes back, then what is new.

    A question that does not fit is not marked as asked, so it comes back in one of the next rounds.
    """
    ranked = rank_questions(db, _items_for(db, str(plan.owner_id), now), now)

    def comes_back(item: AttentionItem) -> bool:
        return comes_back_at(item) <= now

    def is_new(item: AttentionItem) -> bool:
        return previous is None or _aware(item.created_at) > _aware(previous)

    def order(one: Ranked) -> tuple[int, bool, bool]:
        return LEVELS.index(one.level), not comes_back(one.item), not is_new(one.item)

    items = asked(sorted(ranked, key=order))  # stable
    chosen = items[:ROUND_SIZE]
    back = [item for item in chosen if comes_back(item)]
    known = {item.id for item in back}
    new = [item for item in chosen if item.id not in known and is_new(item)]
    return Round(items=chosen, back=back, new=new, more=len(items) > len(chosen))


# ---------------------------------------------------------------------------
# Mail
# ---------------------------------------------------------------------------


@dataclass
class _Block:
    """One entry of the mail: a line of text, what is known about it and the links."""

    text: str
    notes: list[str]
    links: list[tuple[str, str]]
    more: list[tuple[str, str]] = field(default_factory=list)


def _question_block(db: Session, item: AttentionItem, owner_id: str, locale: str) -> _Block:
    unnamed = item.kind == KIND_LETTER  # whom somebody writes to and about what stays out of mails
    question, options = describe(db, item, locale, hide_title=unnamed)
    labels = {option["key"]: option["label"] for option in options}
    links: list[tuple[str, str]] = []
    more: list[tuple[str, str]] = []
    card = card_details(db, item, db.get(FileRecord, item.file_id) if item.file_id else None, locale)
    answers = [answer for answer in answers_by_link(item) if answer["key"] not in card.futile]
    if answers:
        url = issue_answer_link(db, item, owner_id, commit=False)
        links = [(labels.get(answer["key"], answer["label"]), f"{url}?o={answer['key']}") for answer in answers]
        more.append((translate("digest.later", locale), url))
    if not answers or any(option["key"] == OPEN_WEB for option in options_of(item)):
        more.append((translate("digest.open", locale), f"{base_url()}{card_url(item)}"))
    notes = [] if unnamed else [card.background, *([] if card.parts else card.lines), card.reason]
    if item.resurface_count and item.created_at:
        since = format_date(instance_now(_aware(item.created_at)), locale)
        notes.append(translate("digest.still_open", locale, date=since))
    return _Block(question, [note for note in notes if note], links, more)


def _missing_blocks(db: Session, hints: list[RegularMailHint], locale: str) -> list[_Block]:
    """One entry per letter that did not arrive; the answers are given on the page, after signing in."""
    open_page = (translate("digest.open", locale), f"{base_url()}/upcoming")
    title = translate("regular_mail.title", locale)
    return [_Block(title, [line], [], [open_page]) for line in hint_lines(db, hints, locale)]


def _date_line(reminder: Reminder, locale: str) -> str:
    fact = reminder.fact
    parts = [format_date(fact.due_date, locale), str(fact.label)]
    if fact.amount_cents is not None:
        parts.append(f"{format_number(fact.amount_cents / 100, locale)} {fact.currency or ''}".strip())
    if reminder.correspondent:
        parts.append(reminder.correspondent)
    if fact.confidence is not None and fact.confidence < MIN_CONFIDENCE_FOR_LEAD:
        parts.append(translate("reminders.check", locale))
    return " · ".join(parts)


def _date_lines(db: Session, reminders: list[Reminder], named: list[AttentionItem], locale: str) -> list[str]:
    """The due dates that no listed question asks about already."""
    asked = {context_of(item).get("fact_id") for item in named if item.kind == KIND_FACT_DUE}
    lines = []
    for reminder in reminders:
        if reminder.fact.id in asked:
            continue
        if is_sensitive(db.get(FileRecord, reminder.fact.file_id)):
            lines.append(f"{format_date(reminder.fact.due_date, locale)} · {translate('digest.private_one', locale)}")
        else:
            lines.append(_date_line(reminder, locale))
    return lines


def _button(url: str, label: str) -> str:
    return (
        f'<a href="{html.escape(url, quote=True)}" style="display:inline-block;background:#1e40af;color:#ffffff;'
        "text-decoration:none;padding:10px 18px;border-radius:5px;font-weight:600;font-size:15px;"
        f'margin:0 8px 8px 0;">{html.escape(label)}</a>'
    )


def _send_mail(db: Session, plan: NotificationPlan, todo: Round, address: str) -> None:
    """Build and send the mail. Sensitive documents are counted, never named."""
    from app.utils.local_auth import _mail_html, _paragraph, _small, _smtp_send

    owner_id = str(plan.owner_id)
    locale = language_of(db, owner_id)
    sensitive = [
        item for item in todo.items if is_sensitive(db.get(FileRecord, item.file_id) if item.file_id else None)
    ]
    hidden = {item.id for item in sensitive}
    named = [item for item in todo.items if item.id not in hidden]
    blocks = [_question_block(db, item, owner_id, locale) for item in named]
    if sensitive:
        one = len(sensitive) == 1
        text = translate("digest.private_one" if one else "digest.private_many", locale, count=len(sensitive))
        path = card_url(sensitive[0]) if one else "/attention/cards"
        blocks.append(_Block(text, [], [], [(translate("digest.open", locale), f"{base_url()}{path}")]))
    blocks += _missing_blocks(db, todo.missing, locale)
    dates = _date_lines(db, todo.reminders, named, locale)
    dates += [reply_line(db, matter, locale) for matter in todo.replies]
    dates += [change_line(change, locale) for change in todo.changes]
    count = len(todo.items)
    if count:
        subject = translate("digest.subject_one" if count == 1 else "digest.subject_many", locale, count=count)
    elif todo.missing and not dates:
        subject = translate("regular_mail.title", locale)
    else:
        subject = translate("digest.subject_dates", locale)

    parts: list[str] = []
    plain: list[str] = []
    for block in blocks:
        parts.append('<div style="border-top:1px solid #d5dfec;padding:16px 0 4px;">')
        parts.append(_paragraph(f"<strong>{html.escape(block.text)}</strong>"))
        parts += [_small(html.escape(note)) for note in block.notes]
        if block.links:
            parts.append('<p style="margin:0 0 8px;">' + "".join(_button(url, label) for label, url in block.links))
            parts.append("</p>")
        quiet = " &nbsp; ".join(
            f'<a href="{html.escape(url, quote=True)}" style="color:#1e40af;">{html.escape(label)}</a>'
            for label, url in block.more
        )
        parts.append(_small(quiet) + "</div>")
        lines = [block.text, *block.notes]
        plain.append("\n".join([*lines, *(f"  {label}: {url}" for label, url in [*block.links, *block.more])]))
    if todo.more:
        more = translate("digest.more_wait", locale)
        parts.append(_small(html.escape(more)))
        plain.append(more)
    if dates:
        heading = translate("digest.dates", locale)
        rows = "".join(f"<li>{html.escape(line)}</li>" for line in dates)
        parts.append(_paragraph(f"<strong>{html.escape(heading)}</strong>"))
        parts.append(f'<ul style="color:#33425c;margin:0 0 12px;padding-left:20px;">{rows}</ul>')
        plain.append("\n".join([heading, *(f"- {line}" for line in dates)]))
    stop = f"{base_url()}/a/{stop_token(plan)}/mail"
    hint, stop_label = translate("digest.hint", locale), translate("digest.stop", locale)
    parts.append(
        _small(
            f'{html.escape(hint)} <a href="{html.escape(stop, quote=True)}" style="color:#46566f;">'
            f"{html.escape(stop_label)}</a>"
        )
    )
    plain.append(f"{hint}\n{stop_label}: {stop}")
    body = _mail_html(art="arrive", lang=locale, heading=html.escape(subject), content="".join(parts))
    _smtp_send(subject, body, "\n\n".join(plain), address, art="arrive")


# ---------------------------------------------------------------------------
# The round
# ---------------------------------------------------------------------------


def _send_push(db: Session, plan: NotificationPlan, items: list[AttentionItem]) -> None:
    """Counts only: a lock screen is not the place for details. A single question comes with its answers."""
    from app.utils.push_notification import send_push_to_owner

    count = len(items)
    only = items[0] if count == 1 else None
    locale = language_of(db, str(plan.owner_id))
    suffix = "one" if count == 1 else "many"
    send_push_to_owner(
        owner_id=str(plan.owner_id),
        title=translate("digest.push_title", locale),
        body=translate(f"digest.push_{suffix}", locale, count=count),
        data={"event_type": "attention.open", **(push_data(only) if only else {})},
        category_id=push_category(db, only) if only else None,
    )


def run_round(
    db: Session,
    owner_id: str,
    reminders: list[Reminder],
    now: dt.datetime,
    replies: list[Matter] | None = None,
    changes: list[PaymentChange] | None = None,
    missing: list[RegularMailHint] | None = None,
) -> tuple[bool, bool]:
    """Run today's round for one person if it is time; return whether a mail and a push went out."""
    local = instance_now(now)
    if not is_reachable(db, owner_id) or not has_arrived(db, owner_id):
        return False, False
    plan = stored_plan(db, owner_id)
    previous = plan.last_round_at
    if not _is_time(plan, local) or not _claim(db, plan, now):
        return False, False
    try:
        todo = _collect(db, plan, previous, now)
        todo.reminders = reminders
        todo.replies = replies or []
        todo.changes = changes or []
        todo.missing = missing or []
        for item in todo.back:
            mark_resurfaced(item, now)
        address = digest_address(db, plan)
        news = (todo.back, todo.new, todo.reminders, todo.replies, todo.changes, todo.missing)
        mailed = bool(address and any(news))
        if mailed and address:
            _send_mail(db, plan, todo, address)
            for hint in todo.missing:
                hint.mailed_on = local.date()
        db.commit()
    except Exception:
        # Nothing went out: take links and marks back, and let the next hourly run try again.
        db.rollback()
        db.query(NotificationPlan).filter(NotificationPlan.owner_id == owner_id).update({"last_round_at": previous})
        db.commit()
        raise
    held = [item for item in todo.new if is_quiet(plan, instance_now(_aware(item.created_at)).hour)]
    pushed = bool(plan.push_enabled and (todo.back or held))
    if pushed:
        _send_push(db, plan, todo.items)
    return mailed, pushed


def run_rounds(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """Run the round of everyone whose hour it is. Safe to run more than once an hour. Returns counts only."""
    now = now or dt.datetime.now(dt.timezone.utc)
    today = instance_now(now).date()
    due = collect(db, today, again=True)
    replies = missing_replies(db, today, again=True)
    changes = payment_changes(db, today, again=True)
    missing = _missing_mail(db)
    mails = pushes = 0
    for owner_id in _people(db, today):
        try:
            mailed, pushed = run_round(
                db,
                owner_id,
                due.get(owner_id, []),
                now,
                replies.get(owner_id),
                changes.get(owner_id),
                missing.get(owner_id),
            )
        except Exception as exc:  # noqa: BLE001 - one person must not stop the others
            db.rollback()
            logger.warning("Daily round failed for one person: %s", type(exc).__name__)
            continue
        mails += mailed
        pushes += pushed
    return {"mails": mails, "pushes": pushes}
