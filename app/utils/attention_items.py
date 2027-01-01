"""One question model for everything that needs a person (#1585).

Every "Needs you" source writes one :class:`~app.models.AttentionItem`: a short question with 2–4 fixed
answers. :func:`answer_question` is the only way to answer one, whatever the channel (web, app, mail link,
chat, MCP), so the permission check lives in one place. The actions reuse the existing code paths of each
source; the old web endpoints keep working and close the matching item themselves (:func:`close_for_file`).

Questions carry the document title only, never OCR text, summaries or other document content.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Query, Session, defer

from app.config import settings
from app.models import (
    AttentionItem,
    DocumentFact,
    DocumentReviewItem,
    DocumentSplitProposal,
    DuplicateCheck,
    EmergencyContact,
    FileProcessingStep,
    FileRecord,
    InboundAddress,
    InboundMail,
    LetterDraft,
    Matter,
    MatterDocument,
    TribeMembership,
    UserProfile,
)
from app.utils import attention_events
from app.utils.i18n import format_date, translate
from app.utils.protection import derive_level, metadata_of, rank

logger = logging.getLogger(__name__)

KIND_REVIEW = "review"
KIND_SPLIT = "split"
KIND_ASSIGN = "assign_person"
KIND_DELIVERY = "delivery"
KIND_FACT_DUE = "fact_due"
KIND_AGENT_QUESTION = "agent_question"
KIND_MAIL = "mail"
KIND_EMERGENCY = "emergency"
KIND_MATTER = "matter"
KIND_LETTER = "letter"
KIND_DUPLICATE = "duplicate"
KINDS = (
    KIND_REVIEW,
    KIND_SPLIT,
    KIND_ASSIGN,
    KIND_DELIVERY,
    KIND_FACT_DUE,
    KIND_AGENT_QUESTION,
    KIND_MAIL,
    KIND_EMERGENCY,
    KIND_MATTER,
    KIND_LETTER,
    KIND_DUPLICATE,
)

#: How many open questions a page loads at most.
MAX_VISIBLE = 500

STATE_OPEN = "open"
STATE_ANSWERED = "answered"
STATE_EXPIRED = "expired"
STATE_OBSOLETE = "obsolete"
STATE_DISMISSED = "dismissed"
STATES = (STATE_OPEN, STATE_ANSWERED, STATE_EXPIRED, STATE_OBSOLETE, STATE_DISMISSED)

CHANNELS = ("web", "app", "link", "mail", "chat", "mcp", "api")
BY_OWNER = "owner"
BY_TRIBE_ADMIN = "tribe_admin"

OPEN_WEB = "open_web"
#: Answers every agent question takes besides its own options (#1563).
OWN_WORDS = "own_words"
#: A date that does not matter or was read wrongly: the entry goes away without being done.
DROP = "drop"
DISMISS = "dismiss"
MAX_ANSWER_TEXT = 1000
MAX_QUESTION = 300
MAX_CANDIDATES = 3
SNOOZE_DAYS = 3
#: "Remind me later" (#1635): every question takes these answers besides its own; they postpone and never close it.
LATER_DAYS = {"later_1d": 1, "later_3d": 3, "later_7d": 7}
#: Options that "remind me later" replaces wherever it is offered; they stay valid for older clients.
_REPLACED_BY_LATER = frozenset({"later", "remind_3d"})
#: Days until an unanswered question comes back for the first, the second and every further time.
RESURFACE_DAYS = (3, 7, 14)


class AttentionError(Exception):
    """Base class of the errors :func:`answer_question` raises."""


class NotFound(AttentionError):
    """No item with this id, or none the actor may see."""


class NotAllowed(AttentionError):
    """The actor may not answer this item, or not through this channel."""


class AlreadyAnswered(AttentionError):
    """The item is no longer open."""


class InvalidOption(AttentionError):
    """The answer is not one of the item's options."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _load(raw: str | None, default: Any) -> Any:
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


def _t(key: str, locale: str | None = None, **kwargs: Any) -> str:
    return translate(f"attention_items.{key}", locale, **kwargs)


def document_name(record: FileRecord) -> str:
    """The document's title for a question: title or file name, never its text."""
    title = str(record.document_title or record.original_filename or f"#{record.id}").strip()
    return title[:120]


def _option(key: str, label_key: str | None = None, label: str | None = None) -> dict[str, str]:
    return {"key": key, "label": label if label is not None else _t(f"option.{label_key or key}")}


def options_of(item: AttentionItem) -> list[dict[str, str]]:
    """The item's answers as a list of ``{key, label}``."""
    value = _load(item.options, [])
    return [o for o in value if isinstance(o, dict) and isinstance(o.get("key"), str)]


def later_options(locale: str | None = None) -> list[dict[str, str]]:
    """The answers with which a person pushes a question back."""
    return [{"key": key, "label": _t(f"option.{key}", locale)} for key in LATER_DAYS]


def without_later(options: list[dict[str, str]]) -> list[dict[str, str]]:
    """Leave out the options that :func:`later_options` replaces."""
    return [option for option in options if option["key"] not in _REPLACED_BY_LATER]


def comes_back_at(item: AttentionItem) -> dt.datetime:
    """When an unanswered question comes back."""
    if item.resurface_at is not None:
        return _aware(item.resurface_at)
    return _aware(item.created_at) + dt.timedelta(days=RESURFACE_DAYS[0])


def mark_resurfaced(item: AttentionItem, now: dt.datetime) -> None:
    """Note that *item* came back and when it does so next. Touches nothing but the question; the caller commits."""
    item.resurface_count = int(item.resurface_count or 0) + 1
    item.resurface_at = now + dt.timedelta(days=RESURFACE_DAYS[min(item.resurface_count, len(RESURFACE_DAYS) - 1)])


def context_of(item: AttentionItem) -> dict[str, Any]:
    """What the item's action needs (review item id, fact id, failed steps, candidates)."""
    value = _load(item.context, {})
    return value if isinstance(value, dict) else {}


def is_sensitive(record: FileRecord | None) -> bool:
    """Whether title and sender must stay out of a channel that shows them without sign-in (mail, link).

    Private documents and those from protection level D1 on (#1577). A document without a level yet is judged by the
    same rules that will classify it, so a new letter from a hospital is not named in the meantime.
    """
    if record is None:
        return False
    if record.is_private:
        return True
    level = record.protection_level
    if level is None:
        known = {"title": record.document_title or record.original_filename, "filename": record.original_filename}
        level = derive_level({**known, **{k: v for k, v in metadata_of(record).items() if v}})
    return level is not None and rank(level) >= rank("D1")


def describe(
    db: Session, item: AttentionItem, locale: str | None, *, hide_title: bool = False
) -> tuple[str, list[dict[str, str]]]:
    """Return question and answers in the reader's language; stored texts are in the instance's default language.

    With *hide_title* the question names neither the document nor the date's label. The words of an assistant are
    replaced as well, since they may name both, and so are sender and subject of a waiting mail.
    """
    options = []
    split = _split_words(db, item) if item.kind == KIND_SPLIT else {}
    fact = db.get(DocumentFact, context_of(item).get("fact_id") or 0) if item.kind == KIND_FACT_DUE else None
    to_pay = fact is not None and fact.kind == "payment_due"
    words = split.get("answers") or ({"done": "paid"} if to_pay and not hide_title else {})
    for option in options_of(item):
        key = f"attention_items.option.{words.get(option['key'], option['key'])}"
        text = translate(key, locale)
        options.append({"key": option["key"], "label": option.get("label", "") if text == key else text})
    if item.kind == KIND_MATTER:
        options = _name_matters(db, item, options, locale, hide_title=hide_title)
    if hide_title:
        hidden = {
            KIND_MAIL: "question.mail_hidden",
            KIND_EMERGENCY: "question.emergency_hidden",
            KIND_LETTER: "question.letter",
        }
        return _t(hidden.get(str(item.kind), "question.hidden"), locale), options
    if item.kind == KIND_EMERGENCY:
        return _t("question.emergency", locale, name=context_of(item).get("name", "")), options
    if item.kind == KIND_LETTER:
        return _t("question.letter_named", locale, name=context_of(item).get("recipient", "")), options
    if item.kind == KIND_MAIL:
        mail = db.get(InboundMail, context_of(item).get("mail_id") or 0)
        return _mail_question(mail, locale) if mail and mail.hold_reason else str(item.question), options
    record = db.get(FileRecord, item.file_id) if item.file_id else None
    if item.kind == KIND_AGENT_QUESTION or record is None:
        return str(item.question), options
    values = {"title": document_name(record)}
    if item.kind == KIND_FACT_DUE:
        if fact is None:
            return str(item.question), options
        values["label"] = str(fact.label or "")[:80]
        if fact.due_date is not None:
            ask = _t("question.fact_paid" if to_pay else "question.fact_done", locale)
            when = format_date(fact.due_date, locale or "en")
            return f"{_t(f'question.fact_due_{_when(fact.due_date)}', locale, date=when, **values)} {ask}", options
    if item.kind == KIND_DUPLICATE:
        return _duplicate_question(record, context_of(item), locale), options
    if split:
        return _t(f"question.{split['question']}", locale, count=split["count"], **values), options
    if item.kind == KIND_MATTER:
        if context_of(item).get("matters"):
            return _t("question.matter_which", locale, **values), options
        other = db.get(FileRecord, context_of(item).get("other") or 0)
        if other is not None and not is_sensitive(other):
            return _t("question.matter_named", locale, **values, other=document_name(other)), options
    return _t(f"question.{item.kind}", locale, **values), options


def _duplicate_question(record: FileRecord, context: dict[str, Any], locale: str | None = None) -> str:
    arrived = context.get("arrived")
    when = format_date(dt.date.fromisoformat(arrived), locale or "en") if arrived else ""
    return _t(
        "question.duplicate" if arrived else "question.duplicate_undated",
        locale,
        title=document_name(record),
        percent=context.get("percent", 0),
        date=when,
    )


def _when(day: dt.date) -> str:
    """Whether *day* is ``over``, ``today`` or still to come (``soon``) where this instance is."""
    from app.utils.fact_reminders import instance_now

    today = instance_now().date()
    return "over" if day < today else "today" if day == today else "soon"


def _split_words(db: Session, item: AttentionItem) -> dict[str, Any]:
    """Return which words fit the proposal: how many letters it found, or that the scan is one document."""
    from app.utils.split_edit import load_data, ranges_of

    row = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == item.file_id).first()
    count = len(ranges_of(load_data(row))) if row is not None else 0
    if not count:
        return {}
    kind = "split_letters" if count > 1 else "split_one_piece"
    return {"count": count, "question": kind, "answers": {"correct": f"{kind}_yes", "wrong": f"{kind}_no"}}


def _name_matters(
    db: Session, item: AttentionItem, options: list[dict[str, str]], locale: str | None, *, hide_title: bool
) -> list[dict[str, str]]:
    """Put the titles of the matters on the answers; a matter with a sensitive letter only gets its number."""
    named = []
    for option in options:
        label = option["label"]
        matter = db.get(Matter, _chosen_matter(item, option["key"]) or 0)
        if matter is not None:
            label = _t("matter_number", locale, number=option["key"].removeprefix("matter_"))
            letters = db.query(FileRecord).join(MatterDocument, MatterDocument.file_id == FileRecord.id)
            letters = letters.options(defer(FileRecord.ocr_text)).filter(MatterDocument.matter_id == matter.id)
            if not hide_title and not any(is_sensitive(letter) for letter in letters):
                label = str(matter.title)[:80]
        named.append({**option, "label": label})
    return named


def _chosen_matter(item: AttentionItem, key: str) -> int | None:
    """Return the id of the matter behind an answer such as ``matter_2``."""
    number = key.removeprefix("matter_")
    matters = context_of(item).get("matters") or []
    return int(matters[int(number) - 1]) if number.isdigit() and 0 < int(number) <= len(matters) else None


def card_url(item: AttentionItem) -> str:
    """Return the page that asks *item* with all that is known; links in mails and messages lead there."""
    return f"/attention/cards?first={item.id}"


def web_url(item: AttentionItem) -> str:
    """Where a person fixes the item in DocuElevate."""
    if item.kind == KIND_ASSIGN and item.tribe_id:
        return f"/tribe/{item.tribe_id}/inbox"
    if item.kind == KIND_AGENT_QUESTION:
        return "/attention/questions"
    if item.kind == KIND_MAIL:
        return "/account/mail-address"
    if item.kind == KIND_EMERGENCY:
        return "/account/emergency-folder"
    if item.kind == KIND_LETTER:
        return f"/reply-drafts/{context_of(item).get('draft_id')}"
    if item.kind == KIND_SPLIT:
        return f"/files/splits?scan={item.file_id}"
    if item.file_id:
        return f"/files/{item.file_id}"
    return "/"


def item_to_dict(item: AttentionItem, locale: str | None = None) -> dict[str, Any]:
    """The item as channels see it; no document content."""
    return {
        "id": item.id,
        "kind": item.kind,
        "file_id": item.file_id,
        "question": item.question,
        "options": options_of(item),
        "agent_may_answer": bool(item.agent_may_answer),
        "due_at": item.due_at.isoformat() if item.due_at else None,
        "snooze_until": item.snooze_until.isoformat() if item.snooze_until else None,
        "later": later_options(locale),
        "still_open_since": item.created_at.isoformat() if item.resurface_count and item.created_at else None,
        "state": item.state,
        "answer_key": item.answer_key,
        "answered_via": item.answered_via,
        "url": web_url(item),
        "agent_name": item.agent_name,
        "answer_text": item.answer_text,
    }


# ---------------------------------------------------------------------------
# Writing items
# ---------------------------------------------------------------------------


def open_item(
    db: Session,
    *,
    kind: str,
    owner_id: str | None,
    file_id: int | None,
    question: str,
    options: list[dict[str, str]],
    tribe_id: str | None = None,
    answerable_by: str | list[str] = BY_OWNER,
    agent_may_answer: bool = True,
    context: dict[str, Any] | None = None,
    due_at: dt.datetime | None = None,
) -> AttentionItem:
    """Create the open item for ``kind`` + ``file_id`` + ``owner_id``, or refresh the one that exists.

    Idempotent: a producer that runs twice keeps one open item. The caller commits.
    """
    if kind not in KINDS:
        raise ValueError(f"Unknown kind {kind!r}")
    if not 2 <= len(options) <= 4:
        raise ValueError("An item needs 2 to 4 options")
    item = (
        db.query(AttentionItem)
        .filter(
            AttentionItem.kind == kind,
            AttentionItem.file_id == file_id if file_id is not None else AttentionItem.file_id.is_(None),
            AttentionItem.owner_id == owner_id if owner_id is not None else AttentionItem.owner_id.is_(None),
            AttentionItem.state == STATE_OPEN,
        )
        .first()
    )
    is_new = item is None
    if item is None:
        item = AttentionItem(kind=kind, owner_id=owner_id, file_id=file_id, state=STATE_OPEN)
        db.add(item)
    item.tribe_id = tribe_id
    item.question = question[:MAX_QUESTION]
    item.options = json.dumps(options)
    item.answerable_by = json.dumps(answerable_by)
    item.agent_may_answer = agent_may_answer
    item.context = json.dumps(context) if context else None
    item.due_at = due_at
    db.flush()  # a second producer call in the same session must find it
    if is_new:
        attention_events.announce_created(db, item)
    return item


def close_for_file(
    db: Session,
    kind: str,
    file_id: int,
    *,
    actor: str | None = None,
    channel: str | None = None,
    state: str = STATE_ANSWERED,
    match: dict[str, Any] | None = None,
) -> int:
    """Close the open items of *kind* for *file_id* because the source was resolved elsewhere.

    *match* limits it to items whose context holds these values (e.g. one fact). Never raises; the caller
    commits. Returns how many items it closed.
    """
    try:
        rows = (
            db.query(AttentionItem)
            .filter(AttentionItem.kind == kind, AttentionItem.file_id == file_id, AttentionItem.state == STATE_OPEN)
            .all()
        )
        closed = 0
        for item in rows:
            if match and any(context_of(item).get(k) != v for k, v in match.items()):
                continue
            item.state = state
            item.answered_by = actor
            item.answered_via = channel
            item.answered_at = _now()
            if state == STATE_ANSWERED:
                attention_events.announce_answered(db, item)
            closed += 1
        return closed
    except Exception as exc:  # noqa: BLE001 - the source's own change must stand
        logger.warning("Could not close attention items for file_id=%s: %s", file_id, type(exc).__name__)
        return 0


def reopen_fact_due(db: Session, fact: DocumentFact, channel: str) -> bool:
    """Ask the question about *fact* again that *channel* closed, unless one is open already; the caller commits."""
    rows = (
        db.query(AttentionItem)
        .filter(AttentionItem.kind == KIND_FACT_DUE, AttentionItem.file_id == fact.file_id)
        .order_by(AttentionItem.id.desc())
        .all()
    )
    mine = [item for item in rows if context_of(item).get("fact_id") == fact.id]
    closed = next((item for item in mine if item.state == STATE_ANSWERED and item.answered_via == channel), None)
    if closed is None or any(item.state == STATE_OPEN and item.owner_id == closed.owner_id for item in rows):
        return False
    closed.state = STATE_OPEN
    closed.answer_key = closed.answered_by = closed.answered_via = closed.answered_at = None
    attention_events.announce_created(db, closed)
    return True


# ---------------------------------------------------------------------------
# Producers (one per kind)
# ---------------------------------------------------------------------------


def produce_review(db: Session, record: FileRecord, review_item: DocumentReviewItem) -> AttentionItem:
    """A document waits for a check of its extracted data."""
    return open_item(
        db,
        kind=KIND_REVIEW,
        owner_id=record.owner_id,
        tribe_id=record.tribe_id,
        file_id=int(record.id),
        question=_t("question.review", title=document_name(record)),
        options=[_option("ok"), _option(OPEN_WEB)],
        context={"review_item_id": review_item.id} if review_item.id else None,
    )


def produce_pending_review(db: Session, record: FileRecord) -> AttentionItem | None:
    """Open the review item for *record* if it has a pending review; commits."""
    pending = (
        db.query(DocumentReviewItem)
        .filter(DocumentReviewItem.file_id == record.id, DocumentReviewItem.status == "pending")
        .order_by(DocumentReviewItem.id.asc())
        .first()
    )
    if pending is None:
        return None
    item = produce_review(db, record, pending)
    db.commit()
    return item


def produce_split(db: Session, file_id: int) -> AttentionItem | None:
    """A split proposal waits for a verdict."""
    record = db.get(FileRecord, file_id)
    if record is None:
        return None
    return open_item(
        db,
        kind=KIND_SPLIT,
        owner_id=record.owner_id,
        tribe_id=record.tribe_id,
        file_id=file_id,
        question=_t("question.split", title=document_name(record)),
        options=[_option("correct"), _option("wrong"), _option("later")],
    )


def _display_name(db: Session, user_id: str) -> str:
    profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
    name = (profile.display_name or "").strip() if profile else ""
    return (name or user_id)[:60]


def produce_assign(db: Session, record: FileRecord) -> AttentionItem | None:
    """A Tribe intake document waits for a Tribe admin to give it to someone."""
    from app.utils.learned_identifiers import suggest
    from app.utils.tribe_inbox import members

    if not record.tribe_intake or not record.assignment_pending or not record.tribe_id:
        return None
    people = members(db, record.tribe_id)
    suggestion = suggest(db, record)
    if suggestion in people:
        people = [suggestion, *[p for p in people if p != suggestion]]
    candidates = people[:MAX_CANDIDATES]
    if not candidates:
        return None
    options = [_option(f"person_{i}", label=_display_name(db, person)) for i, person in enumerate(candidates, start=1)]
    return open_item(
        db,
        kind=KIND_ASSIGN,
        owner_id=record.owner_id,
        tribe_id=record.tribe_id,
        file_id=int(record.id),
        question=_t("question.assign_person", title=document_name(record)),
        options=[*options, _option(OPEN_WEB)],
        answerable_by=BY_TRIBE_ADMIN,
        context={"candidates": candidates},
    )


def produce_delivery(db: Session, file_id: int, step_name: str) -> AttentionItem | None:
    """Delivering a document to a destination failed."""
    record = db.get(FileRecord, file_id)
    if record is None:
        return None
    existing = (
        db.query(AttentionItem)
        .filter(
            AttentionItem.kind == KIND_DELIVERY,
            AttentionItem.file_id == file_id,
            AttentionItem.owner_id == record.owner_id,
            AttentionItem.state == STATE_OPEN,
        )
        .first()
    )
    steps = context_of(existing).get("steps", []) if existing else []
    if step_name not in steps:
        steps = [*steps, step_name]
    return open_item(
        db,
        kind=KIND_DELIVERY,
        owner_id=record.owner_id,
        tribe_id=record.tribe_id,
        file_id=file_id,
        question=_t("question.delivery", title=document_name(record)),
        options=[_option("retry"), _option(OPEN_WEB)],
        context={"steps": steps},
    )


def _fact_options() -> list[dict[str, str]]:
    return [_option("done"), _option("remind_3d"), _option(DROP)]


def produce_fact_due(db: Session, fact: DocumentFact, record: FileRecord) -> AttentionItem:
    """A date or payment from a document is due soon."""
    due_at = dt.datetime.combine(fact.due_date, dt.time(9, 0), tzinfo=dt.timezone.utc) if fact.due_date else None
    label = str(fact.label or "")[:80]
    return open_item(
        db,
        kind=KIND_FACT_DUE,
        owner_id=fact.owner_id or record.owner_id,
        tribe_id=record.tribe_id,
        file_id=int(record.id),
        question=_t("question.fact_due", label=label, title=document_name(record)),
        options=_fact_options(),
        context={"fact_id": fact.id},
        due_at=due_at,
    )


def _mail_question(mail: InboundMail, locale: str | None = None) -> str:
    return _t(
        f"question.mail_{mail.hold_reason}",
        locale,
        sender=str(mail.sender or _t("mail_unknown_sender", locale))[:100],
        title=str(mail.subject or _t("mail_no_subject", locale))[:100],
    )[:MAX_QUESTION]


def produce_mail(db: Session, mail: InboundMail, address: InboundAddress) -> AttentionItem:
    """A mail from an unknown or suspicious sender waits (#1557). One item per mail; the caller commits.

    Assistants may not answer: letting a stranger's mail in is the person's decision.
    """
    allow = [_option("allow")] if mail.sender else []
    item = AttentionItem(
        kind=KIND_MAIL,
        owner_id=address.owner_id,
        tribe_id=address.tribe_id,
        question=_mail_question(mail),
        options=json.dumps([*allow, _option("once"), _option("reject")]),
        answerable_by=json.dumps(BY_TRIBE_ADMIN if address.tribe_id else BY_OWNER),
        agent_may_answer=False,
        context=json.dumps({"mail_id": mail.id}),
        state=STATE_OPEN,
    )
    db.add(item)
    db.flush()
    attention_events.announce_created(db, item)
    return item


def produce_emergency(db: Session, contact: EmergencyContact) -> AttentionItem:
    """A trusted person asked for the emergency folder (#1543). One item per request; the caller commits.

    The only answer besides the page is to refuse: opening the folder early needs a sign-in. Assistants may not answer.
    """
    item = AttentionItem(
        kind=KIND_EMERGENCY,
        owner_id=contact.owner_id,
        question=_t("question.emergency", name=contact.name)[:MAX_QUESTION],
        options=json.dumps([_option("emergency_refuse"), _option(OPEN_WEB)]),
        answerable_by=json.dumps(BY_OWNER),
        agent_may_answer=False,
        context=json.dumps({"contact_id": contact.id, "name": contact.name}),
        due_at=contact.opens_at,
        state=STATE_OPEN,
    )
    db.add(item)
    db.flush()
    attention_events.announce_created(db, item)
    return item


def produce_letter(db: Session, draft: LetterDraft, assistant: str) -> AttentionItem:
    """An assistant wrote a letter and wants it sent. One item per letter; the caller commits.

    Sending happens on the page of the letter, which shows it with its price. Assistants may not answer. The stored
    question names nobody, because it also goes to webhooks.
    """
    recipient = json.loads(str(draft.content))["recipient"]["name"]
    item = AttentionItem(
        kind=KIND_LETTER,
        owner_id=draft.owner_id,
        question=_t("question.letter"),
        options=json.dumps([_option(OPEN_WEB), _option("letter_refuse")]),
        answerable_by=json.dumps(BY_OWNER),
        agent_may_answer=False,
        agent_name=assistant[:100],
        context=json.dumps({"draft_id": draft.id, "recipient": recipient}),
        state=STATE_OPEN,
    )
    db.add(item)
    db.flush()
    attention_events.announce_created(db, item)
    return item


def produce_matter(db: Session, record: FileRecord, context: dict[str, Any]) -> AttentionItem:
    """A letter may belong to an earlier one (#1936). The caller commits.

    The stored question and answers do not name the earlier letter or its matter, because they also go to webhooks and
    may be sensitive although this letter is not. :func:`describe` adds the names where they may be shown.
    """
    matters = context.get("matters") or []
    if matters:
        options = [_option(f"matter_{n}", label=_t("matter_number", number=n)) for n in range(1, len(matters) + 1)]
    else:
        options = [_option("matter_yes")]
    return open_item(
        db,
        kind=KIND_MATTER,
        owner_id=record.owner_id,
        tribe_id=record.tribe_id,
        file_id=int(record.id),
        question=_t("question.matter_which" if matters else "question.matter", title=document_name(record)),
        options=[*options, _option("matter_no")],
        context=context,
    )


def produce_duplicate(db: Session, record: FileRecord, other: FileRecord, check: DuplicateCheck) -> AttentionItem:
    """A new document has the content of an earlier one and waits before it is filed. The caller commits.

    Assistants may not answer: it decides what is thrown away.
    """
    from app.services.duplicate_check import DROP_NEW, HELD, KEEP_BOTH, REPLACE_OLD, check_of

    waiting = check_of(db, int(other.id))
    keys = [DROP_NEW, REPLACE_OLD, KEEP_BOTH]
    if waiting is not None and waiting.state == HELD:
        keys.remove(REPLACE_OLD)  # that one waits for an answer itself
    context = {
        "other": int(other.id),
        "percent": int(check.percent),
        "arrived": other.created_at.date().isoformat() if other.created_at else None,
    }
    return open_item(
        db,
        kind=KIND_DUPLICATE,
        owner_id=record.owner_id,
        tribe_id=record.tribe_id,
        file_id=int(record.id),
        question=_duplicate_question(record, context),
        options=[_option(key) for key in keys],
        agent_may_answer=False,
        context=context,
    )


def produce_due_facts(db: Session, today: dt.date | None = None, *, announce: bool = True) -> int:
    """Open an item for every task due within the next week. Idempotent; commits. Returns the count.

    The same task in several letters is asked about once, and what is only good to know (the end of a contract, a new
    price) not at all: "Done?" is no question about it.

    Without *announce* webhooks hear nothing about them.
    """
    today = today or dt.date.today()
    from app.services.payment_reminders import replaced_payments
    from app.services.same_tasks import repeated
    from app.utils.upcoming import DUE_SOON_DAYS, INFO_KINDS

    replaced = replaced_payments(db)
    open_facts = (
        db.query(DocumentFact, FileRecord)
        .join(FileRecord, FileRecord.id == DocumentFact.file_id)
        .filter(DocumentFact.status == "open", FileRecord.deleted_at.is_(None))
    )
    asked = db.query(AttentionItem).filter(AttentionItem.kind == KIND_FACT_DUE, AttentionItem.state == STATE_OPEN).all()
    days = {item.due_at.date() for item in asked if item.due_at}
    last = today + dt.timedelta(days=DUE_SOON_DAYS)
    dated = open_facts.filter(
        DocumentFact.id.notin_(replaced),
        DocumentFact.due_date.isnot(None),
        DocumentFact.due_date >= min([today, *days]),
        DocumentFact.due_date <= max([last, *days]),
    )
    silent = replaced | repeated(db, dated)
    rows = (
        dated.filter(
            DocumentFact.due_date >= today, DocumentFact.due_date <= last, DocumentFact.kind.notin_(INFO_KINDS)
        )
        .order_by(DocumentFact.due_date.asc(), DocumentFact.id.asc())
        .all()
    )
    kinds = dict(
        db.query(DocumentFact.id, DocumentFact.kind)
        .filter(DocumentFact.id.in_([context_of(item).get("fact_id") for item in asked]))
        .all()
    )
    for item in asked:
        fact_id = context_of(item).get("fact_id")
        if fact_id in silent or kinds.get(fact_id) in INFO_KINDS:
            item.state, item.answered_at = STATE_OBSOLETE, _now()
        else:
            item.options = json.dumps(_fact_options())  # one that is overdue is not asked anew below
    seen: set[tuple[int, str | None]] = set()
    for fact, record in rows:
        if fact.id in silent:
            continue
        key = (int(record.id), fact.owner_id or record.owner_id)
        if key in seen:
            continue  # one item per document and owner: the soonest date
        seen.add(key)
        produce_fact_due(db, fact, record)
    if not announce:
        attention_events.forget(db)
    db.commit()
    return len(seen)


_DELIVERY_OPEN = ("failure", "in_progress", "pending")


def failed_steps(db: Session, item: AttentionItem) -> list[str]:
    """Return the deliveries *item* asks about that are failed right now; the others were settled since."""
    steps = [str(step) for step in context_of(item).get("steps") or []]
    rows = db.query(FileProcessingStep.step_name).filter(
        FileProcessingStep.file_id == item.file_id,
        FileProcessingStep.step_name.in_(steps),
        FileProcessingStep.status == "failure",
    )
    failed = {str(row.step_name) for row in rows}
    return [step for step in steps if step in failed]


def settle_delivery(db: Session, file_id: int | None = None) -> int:
    """Close the questions about failed deliveries, of one document or of all, when nothing failed any more.

    A document that got there on a later attempt, or that was left out there, needs nobody. The caller commits.
    """
    query = db.query(AttentionItem).filter(AttentionItem.kind == KIND_DELIVERY, AttentionItem.state == STATE_OPEN)
    if file_id is not None:
        query = query.filter(AttentionItem.file_id == file_id)
    closed = 0
    for item in query.all():
        steps = [str(step) for step in context_of(item).get("steps") or []]
        still_open = db.query(FileProcessingStep.id).filter(
            FileProcessingStep.file_id == item.file_id,
            FileProcessingStep.step_name.in_(steps),
            FileProcessingStep.status.in_(_DELIVERY_OPEN),
        )
        if still_open.first() is None:
            item.state, item.answered_at = STATE_OBSOLETE, _now()
            closed += 1
    return closed


def close_settled(db: Session) -> int:
    """Close the questions that nothing depends on any more; no answer is given for anybody. Commits.

    These are deliveries that worked in the meantime, and a letter that may belong to one that is deleted.
    """
    closed = settle_delivery(db)
    matters = db.query(AttentionItem).filter(AttentionItem.kind == KIND_MATTER, AttentionItem.state == STATE_OPEN).all()
    others = {int(context_of(item).get("other") or 0) for item in matters}
    known = {int(row.id) for row in db.query(FileRecord.id).filter(FileRecord.id.in_(others))} if others else set()
    for item in matters:
        other = int(context_of(item).get("other") or 0)
        if other and other not in known:
            item.state, item.answered_at = STATE_OBSOLETE, _now()
            closed += 1
    db.commit()
    return closed


def backfill(db: Session, batch: int = 500) -> dict[str, int]:
    """Open items for every source that is open now. Idempotent; commits per kind. Returns counts per kind.

    These questions are not new, so webhooks hear nothing about them.
    """
    from app.utils.tribe_inbox import pending_inbox_filter

    counts = dict.fromkeys((KIND_REVIEW, KIND_SPLIT, KIND_ASSIGN, KIND_DELIVERY, KIND_FACT_DUE), 0)
    reviews = (
        db.query(DocumentReviewItem, FileRecord)
        .join(FileRecord, FileRecord.id == DocumentReviewItem.file_id)
        .filter(DocumentReviewItem.status == "pending")
        .order_by(DocumentReviewItem.id.asc())
        .yield_per(batch)
    )
    seen: set[int] = set()
    for review, record in reviews:
        if record.id not in seen:
            seen.add(int(record.id))
            produce_review(db, record, review)
    counts[KIND_REVIEW] = len(seen)
    attention_events.forget(db)
    db.commit()
    split_ids = [
        row.file_id
        for row in db.query(DocumentSplitProposal.file_id).filter(
            DocumentSplitProposal.status == "needs_review", DocumentSplitProposal.review.is_(None)
        )
    ]
    for file_id in split_ids:
        if produce_split(db, int(file_id)) is not None:
            counts[KIND_SPLIT] += 1
    attention_events.forget(db)
    db.commit()
    for record in db.query(FileRecord).filter(*pending_inbox_filter()).yield_per(batch):
        if produce_assign(db, record) is not None:
            counts[KIND_ASSIGN] += 1
    attention_events.forget(db)
    db.commit()
    failed = (
        db.query(FileProcessingStep.file_id, FileProcessingStep.step_name)
        .filter(
            FileProcessingStep.step_name.startswith("upload_to_", autoescape=True),
            FileProcessingStep.status == "failure",
        )
        .order_by(FileProcessingStep.file_id, FileProcessingStep.step_name)
        .all()
    )
    files: set[int] = set()
    for file_id, step in failed:
        if produce_delivery(db, int(file_id), str(step)) is not None:
            files.add(int(file_id))
    counts[KIND_DELIVERY] = len(files)
    attention_events.forget(db)
    db.commit()
    counts[KIND_FACT_DUE] = produce_due_facts(db, announce=False)
    return counts


def safe_produce(name: str, fn: Any, *args: Any) -> None:
    """Run a producer and never let it break the source's own work."""
    try:
        fn(*args)
    except Exception as exc:  # noqa: BLE001 - a missing question must not stop processing
        logger.warning("Attention item producer %s failed: %s", name, type(exc).__name__)


# ---------------------------------------------------------------------------
# Answering
# ---------------------------------------------------------------------------


def _is_tribe_admin(db: Session, user_id: str | None, tribe_id: str | None) -> bool:
    if not user_id or not tribe_id:
        return False
    return (
        db.query(TribeMembership.id)
        .filter(
            TribeMembership.tribe_id == tribe_id,
            TribeMembership.user_id == user_id,
            TribeMembership.role == "admin",
        )
        .first()
        is not None
    )


def can_answer(db: Session, item: AttentionItem, actor: str | None) -> bool:
    """Whether *actor* may answer *item* according to its ``answerable_by``."""
    if not settings.multi_user_enabled:
        return True  # single-user mode: there is only one person
    if not actor:
        return False
    rule = _load(item.answerable_by, BY_OWNER)
    if rule == BY_OWNER:
        return item.owner_id == actor
    if rule == BY_TRIBE_ADMIN:
        return _is_tribe_admin(db, actor, item.tribe_id)
    if isinstance(rule, list):
        return actor in rule
    return False


def visible_items(
    db: Session, actor: str | None, *, now: dt.datetime | None = None, limit: int | None = MAX_VISIBLE
) -> list[AttentionItem]:
    """Open items *actor* may answer; snoozed items stay hidden until their date, items of trashed documents too.

    Soonest due first, then those that came back unanswered (#1635), then the newest. A page needs no more than
    *limit* of them; ``None`` returns all, for whoever says how many there are.
    """
    now = now or _now()
    # A document in the trash is not joined, so its questions have a file_id but no document.
    query = (
        db.query(AttentionItem)
        .outerjoin(FileRecord, FileRecord.id == AttentionItem.file_id)
        .filter(AttentionItem.state == STATE_OPEN, AttentionItem.file_id.is_(None) | FileRecord.id.isnot(None))
    )
    if settings.multi_user_enabled:
        admin_tribes = [
            row.tribe_id
            for row in db.query(TribeMembership.tribe_id)
            .filter(TribeMembership.user_id == actor, TribeMembership.role == "admin")
            .all()
        ]
        own = AttentionItem.owner_id == actor
        query = query.filter(own | AttentionItem.tribe_id.in_(admin_tribes)) if admin_tribes else query.filter(own)
    items = [
        i
        for i in query.order_by(AttentionItem.due_at.is_(None), AttentionItem.id.desc()).limit(limit)
        if can_answer(db, i, actor)
    ]
    items = [i for i in items if not i.snooze_until or _aware(i.snooze_until) <= now]
    return sorted(
        items,
        key=lambda i: (i.due_at is None, _aware(i.due_at) if i.due_at else now, not i.resurface_count, -int(i.id)),
    )


def waiting_mails_query(db: Session, owner_id: str | None) -> Query:
    """Open items about mails that wait for *owner_id*: at the own address and at those of administered Tribes."""
    query = db.query(AttentionItem).filter(AttentionItem.kind == KIND_MAIL, AttentionItem.state == STATE_OPEN)
    if not settings.multi_user_enabled:
        return query
    admin_tribes = select(TribeMembership.tribe_id).where(
        TribeMembership.user_id == owner_id, TribeMembership.role == "admin"
    )
    own = AttentionItem.tribe_id.is_(None) & (AttentionItem.owner_id == owner_id)
    return query.filter(own | AttentionItem.tribe_id.in_(admin_tribes))


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def answer_question(
    db: Session, item_id: int, answer_key: str, actor_owner_id: str | None, channel: str, text: str | None = None
) -> tuple[AttentionItem, dict[str, Any]]:
    """Answer one item and run its action; return the item and what the action reports (e.g. a URL).

    Checks, in order: the item exists and the actor may answer it (else :class:`NotFound` or
    :class:`NotAllowed`), it is open (:class:`AlreadyAnswered`), *answer_key* is one of its options
    (:class:`InvalidOption`) and, for ``channel == "mcp"``, that agents may answer it (:class:`NotAllowed`).
    A question of an assistant (#1563) also takes the user's own words as *text*, alone (:data:`OWN_WORDS`) or
    with an option, and can be dismissed (:data:`DISMISS`). Commits.
    """
    if channel not in CHANNELS:
        raise ValueError(f"Unknown channel {channel!r}")
    item = db.get(AttentionItem, item_id)
    if item is None:
        raise NotFound(item_id)
    if not can_answer(db, item, actor_owner_id):
        raise NotAllowed("not allowed to answer this item")
    if item.state != STATE_OPEN:
        raise AlreadyAnswered(item.state)
    text = (text or "").strip()[:MAX_ANSWER_TEXT] or None
    from_agent = item.kind == KIND_AGENT_QUESTION
    extra = {DISMISS} | ({OWN_WORDS} if text else set()) if from_agent else set()
    postponed = answer_key in LATER_DAYS
    if answer_key not in {o["key"] for o in options_of(item)} | extra | set(LATER_DAYS) or (
        text and (postponed or not from_agent)
    ):
        raise InvalidOption(answer_key)
    if channel == "mcp" and not item.agent_may_answer:
        raise NotAllowed("agents may not answer this item")

    if answer_key == OPEN_WEB:
        return item, {"url": web_url(item)}  # never changes anything

    item.answer_text = text
    if postponed:
        result = _postpone(item, LATER_DAYS[answer_key])
    else:
        result = _ACTIONS[item.kind](db, item, answer_key, actor_owner_id, channel)
    after_commit = result.pop("after_commit", None)
    if not result.get("keep_open"):
        item.state = STATE_DISMISSED if from_agent and answer_key == DISMISS else STATE_ANSWERED
    item.answer_key = answer_key
    item.answered_by = actor_owner_id
    item.answered_via = channel
    item.answered_at = _now()
    if item.state != STATE_OPEN:
        attention_events.announce_answered(db, item)
    db.commit()
    if after_commit is not None:
        after_commit()
    result.pop("keep_open", None)
    logger.info("Attention item %s (%s) answered via %s", item.id, item.kind, channel)
    return item, result


def _postpone(item: AttentionItem, days: int) -> dict[str, Any]:
    """Hide the question for *days* and keep it open; it comes back marked as still open."""
    until = _now() + dt.timedelta(days=days)
    if item.kind == KIND_EMERGENCY and item.due_at is not None:
        # The waiting period runs on, so the question is back while there is still a day to refuse.
        until = max(_now(), min(until, _aware(item.due_at) - dt.timedelta(days=1)))
    item.snooze_until = item.resurface_at = until
    return {"keep_open": True, "snooze_until": item.snooze_until.isoformat()}


def _file_of(db: Session, item: AttentionItem) -> FileRecord:
    record = db.get(FileRecord, item.file_id) if item.file_id else None
    if record is None:
        raise NotFound(item.id)
    return record


def _act_review(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """``ok``: resolve the pending review like the resolve endpoint without metadata changes."""
    from app.utils.start_page import invalidate_attention_counts

    record = _file_of(db, item)
    pending = (
        db.query(DocumentReviewItem)
        .filter(DocumentReviewItem.file_id == record.id, DocumentReviewItem.status == "pending")
        .all()
    )
    now = _now()
    for review in pending:
        review.status = "resolved"
        review.resolved_by = actor
        review.resolved_at = now
    item.context = json.dumps({**context_of(item), "resolved_reviews": [int(review.id) for review in pending]})
    invalidate_attention_counts(record.owner_id)
    return {"resolved": len(pending)}


def _act_split(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """Write the verdict on the split proposal; "correct" also splits the scan, a moment later (see split_start).

    An assistant only notes the verdict: that new documents are made and delivered takes the person's own answer.
    """
    from app.utils.signed_pdf import signed_file
    from app.utils.split_edit import LOCKED_STATUSES, load_data, ranges_of, recalc_pending
    from app.utils.split_start import queue_split, start_split

    query = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == item.file_id)
    row = query.with_for_update().first()
    record = db.query(FileRecord).filter(FileRecord.id == item.file_id).first()  # none for one in the trash
    if row is None or record is None:
        raise NotFound(item.id)
    if row.status in LOCKED_STATUSES:
        raise AlreadyAnswered("already being split")
    data = load_data(row)
    # A signed PDF stays in one piece: only the verdict is noted.
    if key == "correct" and channel != "mcp" and len(ranges_of(data)) > 1 and not signed_file(record):
        if record.owner_id != item.owner_id:
            raise NotAllowed("the scan belongs to somebody else by now")
        if recalc_pending(data):
            raise NotAllowed("this proposal is being recalculated")
        ingest = start_split(db, row, record, actor, hold=True)
        if ingest is None:
            raise AlreadyAnswered("already being split")
        item.context = json.dumps({**context_of(item), "split_at": ingest["hold_until"]})
        file_id, parts = int(record.id), len(ranges_of(data))
        return {"splitting": parts, "after_commit": lambda: queue_split(file_id, ingest)}
    row.review = key
    row.reviewed_by = actor
    row.reviewed_at = _now()
    return {}


def _act_assign(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """Give the document to the chosen candidate through the Tribe inbox's own path."""
    from app.api.tribe_inbox import hand_over
    from app.utils.tribe_inbox import members

    record = _file_of(db, item)
    if not record.assignment_pending:
        raise AlreadyAnswered("already assigned")
    candidates = context_of(item).get("candidates") or []
    try:
        person = candidates[int(key.removeprefix("person_")) - 1]
    except (ValueError, IndexError):
        raise InvalidOption(key) from None
    if person not in members(db, record.tribe_id):
        raise InvalidOption(key)  # left the Tribe since the question was asked
    result = hand_over(db, record, [person], everyone=False, actor=actor, channel=channel)
    return {"owner_id": result["owner_id"], "deliveries_queued": result["deliveries_queued"]}


def _act_delivery(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """``retry``: queue every step that is failed now again, like ``retry-subtask``."""
    from fastapi import HTTPException

    from app.api.files import _queue_upload_retry
    from app.utils.start_page import invalidate_attention_counts

    record = _file_of(db, item)
    queued, failed = [], []
    steps = failed_steps(db, item) or context_of(item).get("steps") or []
    # The card about one storage says "It is missing there: send again" when Notion did not confirm the page.
    checked = len(steps) == 1 and channel in ("web", "app")
    for step in steps:
        try:
            _queue_upload_retry(record, str(step), db, confirmed_missing=checked)
            queued.append(step)
        except HTTPException:
            failed.append(step)
    invalidate_attention_counts(record.owner_id)
    return {"queued": queued, "not_queued": failed}


def _act_fact(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """``done`` marks the fact done, ``drop`` takes it off the list; ``remind_3d`` hides the item for three days."""
    from app.services import same_tasks
    from app.utils.upcoming import invalidate_upcoming_counts

    if key == "remind_3d":
        return _postpone(item, SNOOZE_DAYS)
    fact = db.get(DocumentFact, context_of(item).get("fact_id"))
    if fact is None or fact.file_id != item.file_id:
        raise NotFound(item.id)
    status = "dismissed" if key == DROP else "done"
    if fact.status != status:
        others = same_tasks.twins(db, fact) if same_tasks.may_change_twins(fact, actor) else []
        fact.status = status
        fact.resolved_at = _now()
        same_tasks.follow(db, fact, others, actor, channel)
    invalidate_upcoming_counts(fact.owner_id)
    return {}


def _act_agent(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """Record the answer; one with a decision about a tax entry is stored there as well (#1563).

    Such a question is only answered on the web page, which shows what the answer does. An API token could belong
    to the assistant that asked, and only the user confirms a tax entry (#1581).
    """
    from app.utils.agent_questions import store_tax_decision

    if key == DISMISS or not context_of(item).get("tax_item_id"):
        return {}
    if channel != "web":
        raise NotAllowed("only the user can decide on a tax entry")
    return {"after_commit": store_tax_decision(db, item, key, item.answer_text, actor)}


def _act_mail(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """Let a waiting mail in (and its sender from now on), or turn it away."""
    from app.services.inbound_mail import decide, enqueue

    mail = db.get(InboundMail, context_of(item).get("mail_id") or 0)
    if mail is None:
        raise NotFound(item.id)
    if not decide(db, mail, key):
        return {}
    mail_id = int(mail.id)
    return {"after_commit": lambda: enqueue(mail_id)}


def _act_emergency(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """Refuse a trusted person's request."""
    from app.services.emergency_folder import WAITING_STATES, refuse, tell_refused

    contact = db.get(EmergencyContact, context_of(item).get("contact_id") or 0)
    if contact is None or contact.attention_item_id != item.id:
        raise NotFound(item.id)
    if not refuse(db, contact, from_states=WAITING_STATES):
        raise AlreadyAnswered("no longer waiting")
    return {"after_commit": lambda: tell_refused(db, contact)}


def _act_matter(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """Put the letter together with the earlier one or into the chosen matter, or remember the no."""
    from app.services.matters import bring_together, move, refuse

    record = _file_of(db, item)
    context = context_of(item)
    if record.owner_id != item.owner_id:
        raise NotFound(item.id)
    if key == "matter_no":
        refuse(db, record, context.get("keys") or [])
        return {}
    if key == "matter_yes":
        other = db.get(FileRecord, context.get("other") or 0)
        if other is None or other.owner_id != record.owner_id:
            raise NotFound(item.id)
        bring_together(db, record, other)
        return {}
    matter = db.get(Matter, _chosen_matter(item, key) or 0)
    if matter is None or matter.owner_id != record.owner_id:
        raise NotFound(item.id)
    move(db, record, matter)
    return {}


def _act_letter(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """The person does not want the letter of an assistant sent. The draft stays."""
    from app.services.letter_requests import refuse

    draft = db.get(LetterDraft, context_of(item).get("draft_id") or 0)
    if draft is not None and draft.owner_id == item.owner_id:
        refuse(db, draft)
    return {}


def _act_duplicate(db: Session, item: AttentionItem, key: str, actor: str | None, channel: str) -> dict[str, Any]:
    """Throw the second copy away, or file it, next to the earlier one or in its place."""
    from app.services.duplicate_check import DROP_NEW, HELD, check_of, decide

    record = _file_of(db, item)
    check = check_of(db, int(record.id))
    if record.owner_id != item.owner_id or check is None or check.state != HELD:
        raise NotFound(item.id)
    if key == DROP_NEW and record.legal_hold:
        raise NotAllowed("a document under legal hold cannot be thrown away")
    return {"after_commit": decide(db, check, key, actor)}


_ACTIONS = {
    KIND_REVIEW: _act_review,
    KIND_SPLIT: _act_split,
    KIND_ASSIGN: _act_assign,
    KIND_DELIVERY: _act_delivery,
    KIND_FACT_DUE: _act_fact,
    KIND_AGENT_QUESTION: _act_agent,
    KIND_MAIL: _act_mail,
    KIND_EMERGENCY: _act_emergency,
    KIND_MATTER: _act_matter,
    KIND_LETTER: _act_letter,
    KIND_DUPLICATE: _act_duplicate,
}


# ---------------------------------------------------------------------------
# Taking an answer back
# ---------------------------------------------------------------------------


def is_reversible(item: AttentionItem) -> bool:
    """Whether the last answer can be taken back: only where nothing was sent, copied or read by an assistant."""
    from app.utils.split_start import can_cancel

    if item.answer_key is None:
        return False
    if item.kind == KIND_SPLIT and item.answer_key == "correct" and (split_at := context_of(item).get("split_at")):
        return can_cancel(split_at)
    if item.kind == KIND_DUPLICATE and item.answer_key not in LATER_DAYS:
        return item.answer_key == "drop_new"  # anything else files and delivers the document
    return item.kind in _UNDO or item.answer_key in LATER_DAYS


def undo_answer(db: Session, item: AttentionItem, actor: str | None) -> bool:
    """Take the last answer to *item* back and open it again. Returns whether that was possible; commits."""
    if not is_reversible(item) or not can_answer(db, item, actor):
        return False
    if item.state != STATE_OPEN:
        again = (
            db.query(AttentionItem.id)
            .filter(
                AttentionItem.kind == item.kind,
                AttentionItem.file_id == item.file_id,
                AttentionItem.owner_id == item.owner_id,
                AttentionItem.state == STATE_OPEN,
            )
            .first()
        )
        if item.state != STATE_ANSWERED or again is not None:
            return False
    was_closed = item.state != STATE_OPEN
    if item.answer_key in _POSTPONING:
        item.snooze_until = item.resurface_at = None
    elif not _UNDO[item.kind](db, item):
        return False
    item.state = STATE_OPEN
    item.answer_key = item.answered_by = item.answered_via = item.answered_at = None
    if was_closed:
        attention_events.announce_created(db, item)  # whoever heard the answer hears that it is open again
    db.commit()
    logger.info("Attention item %s (%s) reopened", item.id, item.kind)
    return True


def _undo_review(db: Session, item: AttentionItem) -> bool:
    """Put the reviews that this answer resolved back into the queue."""
    from app.utils.start_page import invalidate_attention_counts

    reviews = (
        db.query(DocumentReviewItem)
        .filter(
            DocumentReviewItem.id.in_(context_of(item).get("resolved_reviews") or []),
            DocumentReviewItem.file_id == item.file_id,
            DocumentReviewItem.status == "resolved",
        )
        .all()
    )
    for review in reviews:
        review.status = "pending"
        review.resolved_by = review.resolved_at = None
    invalidate_attention_counts(item.owner_id)
    return bool(reviews)


def _undo_split(db: Session, item: AttentionItem) -> bool:
    """Clear the verdict, and call the split off while it still waits."""
    from app.utils.split_edit import LOCKED_STATUSES
    from app.utils.split_start import cancel_split

    query = db.query(DocumentSplitProposal).filter(DocumentSplitProposal.file_id == item.file_id)
    row = query.with_for_update().populate_existing().first()
    if row is None or row.review != item.answer_key or (row.status in LOCKED_STATUSES and not cancel_split(row)):
        return False
    context = context_of(item)
    if context.pop("split_at", None):
        item.context = json.dumps(context) if context else None
    row.review = row.reviewed_by = row.reviewed_at = None
    return True


def _undo_fact(db: Session, item: AttentionItem) -> bool:
    """Open a date again that was marked done or dropped, in every letter that was closed with it."""
    from app.services import same_tasks
    from app.utils.upcoming import invalidate_upcoming_counts

    fact = db.get(DocumentFact, context_of(item).get("fact_id"))
    if fact is None or fact.file_id != item.file_id or fact.status not in ("done", "dismissed"):
        return False
    others = same_tasks.twins(db, fact)
    fact.status = "open"
    fact.resolved_at = None
    same_tasks.follow(db, fact, others, None, "web")
    invalidate_upcoming_counts(fact.owner_id)
    return True


def _undo_duplicate(db: Session, item: AttentionItem) -> bool:
    """Take the document out of the trash and let it wait again."""
    from app.services.duplicate_check import check_of, take_back

    check = check_of(db, item.file_id)
    return check is not None and take_back(db, check)


_POSTPONING = frozenset({*LATER_DAYS, "remind_3d"})
_UNDO = {
    KIND_REVIEW: _undo_review,
    KIND_SPLIT: _undo_split,
    KIND_FACT_DUE: _undo_fact,
    KIND_DUPLICATE: _undo_duplicate,
}
#: Kinds whose every answer can be taken back, so that many may be answered at once (#1931).
REVERSIBLE_KINDS = frozenset(_UNDO) - {KIND_DUPLICATE}
