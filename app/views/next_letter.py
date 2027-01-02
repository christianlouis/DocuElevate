"""Page of one letter in the new interface: read it, and correct what was read from it (#1757)."""

from datetime import date, datetime, timezone
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.api.document_splits import _reviewable
from app.config import settings
from app.models import DocumentFact, DocumentRecipient, FileRecord
from app.services import letter_proofs, price_increase, purchases, utility_statement
from app.services.document_history import history_of
from app.services.document_signatures import report_of
from app.services.letters import sent_as
from app.services.matters import direction_of
from app.services.paper_originals import known_places, paper_of
from app.services.payment_reminders import replaced_payments
from app.services.pdf_damage import damage_of
from app.tasks.document_split import _is_pdf
from app.utils import pass_on
from app.utils.arrival_stamp import stamp_of
from app.utils.assignment_rules import targets_now, targets_of
from app.utils.deadline_rules import steps
from app.utils.document_facts import only_payment, paid_by_bank
from app.utils.document_summary import build_document_summary, label_destinations
from app.utils.features import feature_enabled, sending_enabled
from app.utils.file_metadata import stored_metadata
from app.utils.file_status import get_files_processing_status
from app.utils.i18n import detect_language, format_date
from app.utils.letter_questions import incomplete_letters, letters_without_person
from app.utils.money import parse_money, plain_money, shown_money
from app.utils.page_completeness import completeness_detail
from app.utils.paper_keep import hint_for
from app.utils.protection import LEVEL_E
from app.utils.split_edit import is_split
from app.utils.topic_folders import FALLBACK_TOPIC, topic_of, topics_for_file
from app.utils.trash import retention_days
from app.utils.tribe_people import Person, tribe_people
from app.utils.ui_interface import NEXT, resolve_interface
from app.utils.upcoming import group_for
from app.utils.user_scope import apply_owner_filter, get_current_owner_id, get_file_role
from app.views.base import render_next_page
from app.views.next_ask import ASK_PATH
from app.views.next_matters import matter_of_letter


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _fields(db: Session, record: FileRecord, language: str) -> dict[str, dict[str, Any]]:
    """Return what was read from the letter: ``shown`` in the page, ``edit`` in the form, ``stored`` for undo."""
    metadata = stored_metadata(record)
    summary = build_document_summary(record)
    payment = only_payment(db, int(record.id))
    day = _day(summary["date"])
    fields: dict[str, dict[str, Any]] = {
        "title": {
            "shown": record.document_title or record.original_filename or "",
            "stored": str(metadata.get("title") or ""),
        },
        "sender": {"shown": summary["sender"] or "", "stored": str(metadata.get("absender") or "")},
        "date": {
            "shown": day,
            "edit": day.isoformat() if day else "",
            "stored": str(metadata.get("date") or ""),
        },
    }
    fields["title"]["edit"], fields["sender"]["edit"] = fields["title"]["shown"], fields["sender"]["shown"]
    # The open payment is what "what is coming up" shows, so the letter shows the same amount.
    if payment and payment.amount_cents is not None:
        money: tuple[int, str] | None = (int(payment.amount_cents), str(payment.currency or "EUR"))
        stored = plain_money(*money)  # type: ignore[misc]
    else:
        money = parse_money(summary["amount"] or "")
        stored = str(metadata.get("betrag") or "")
    shown = shown_money(*money, language) if money else (summary["amount"] or "")
    fields["amount"] = {"shown": shown, "edit": shown, "stored": stored}
    if payment:
        due = payment.due_date
        iso = due.isoformat() if due else ""
        fields["due"] = {"shown": due, "edit": iso, "stored": iso, "fact": payment.id}
    return fields


def _tasks(
    db: Session, record: FileRecord, matter: dict[str, Any] | None, language: str, is_owner: bool
) -> list[dict[str, Any]]:
    """Return what is still to do because of this letter: the same entries as in "what is coming up", soonest first.

    A payment that a later reminder asks for again is left out here as well. Only the owner gets to the payment code.
    """
    if not feature_enabled("tax_and_deadlines"):
        return []
    facts = (
        db.query(DocumentFact)
        .filter(DocumentFact.file_id == record.id, DocumentFact.status == "open")
        .order_by(DocumentFact.due_date.is_(None), DocumentFact.due_date, DocumentFact.id)
        .all()
    )
    replaced = replaced_payments(db, matter_ids=[int(matter["id"])]) if facts and matter else frozenset()
    today = date.today()
    return [
        {
            "id": fact.id,
            "label": fact.label,
            "amount": ""
            if fact.amount_cents is None
            else shown_money(int(fact.amount_cents), str(fact.currency or "EUR"), language),
            "due": fact.due_date,
            "steps": [
                {
                    "key": key,
                    "values": {
                        name: format_date(value, language) if isinstance(value, date) else value
                        for name, value in values.items()
                    },
                }
                for key, values in steps(fact.basis)
            ],
            "evidence": fact.evidence if fact.basis else None,
            "late": group_for(fact.due_date, today, str(fact.kind)) == "overdue",
            "is_payment": fact.kind == "payment_due",
            "can_pay": is_owner and fact.kind == "payment_due" and bool(fact.iban),
        }
        for fact in facts
        if fact.id not in replaced
    ]


def _helps(db: Session, record: FileRecord) -> list[dict[str, str]]:
    """Return the pages that help with exactly this kind of letter (#2147), for its owner."""
    found = []
    if feature_enabled("tax_and_deadlines"):
        if price_increase.of_letter(db, record) is not None:
            found.append({"path": f"/files/{record.id}/price", "key": "price"})
        if utility_statement.is_statement(record):
            found.append({"path": f"/files/{record.id}/statement", "key": "statement"})
    if purchases.is_receipt(record):
        found.append({"path": f"/purchases?file={record.id}", "key": "receipt"})
    return found


def _receivers(record: FileRecord, people: list[Person]) -> list[dict[str, Any]]:
    """Return who the letter can be given to, in which Tribe, and whether the giver may still read it afterwards."""
    receivers = []
    for person in people:
        if person.is_self or not person.tribe_ids:
            continue
        same = record.tribe_id in person.tribe_ids
        receivers.append(
            {
                "id": person.user_id,
                "name": person.name,
                "color": person.color,
                "tribe": record.tribe_id if same else min(person.tribe_ids),
                # Never widens who may read the letter: only what the whole Tribe could already see stays visible.
                "visibility": "tribe" if same and not record.is_private else "private",
            }
        )
    return receivers


def _place(
    db: Session, request: Request, record: FileRecord, destinations: list[dict[str, Any]], can_edit: bool
) -> dict[str, Any]:
    """Return the topic folder and the copies in the owner's storage."""
    topics = topics_for_file(db, record) if can_edit else []
    delivered = [entry for entry in destinations if entry["status"] == "success"]
    failed = [entry for entry in destinations if entry["status"] == "failure"]
    edited = str(stored_metadata(record).get("edited_at") or "")
    names = {"viewer_id": get_current_owner_id(request), "locale": detect_language(request)}
    newest = max((str(entry["updated_at"] or "") for entry in delivered), default="")
    return {
        "topic": topic_of(record) if topics else "",
        "topics": list(dict.fromkeys([*topics, FALLBACK_TOPIC])) if topics else [],
        "copies": label_destinations(db, record, delivered, **names) if can_edit else [],
        "failed": label_destinations(db, record, failed, **names) if can_edit else [],
        "outdated": bool(can_edit and newest and edited and _instant(edited) > _instant(newest)),
    }


def _copies(
    db: Session, record: FileRecord, people: list[Person], is_owner: bool, addressed: list[Person]
) -> dict[str, Any]:
    """Return who else has the letter, and for its owner whom it can be passed on to."""
    delivered = {str(row.user_id) for row in db.query(DocumentRecipient.user_id).filter_by(file_id=record.id)}
    passed_on = set() if record.is_private else pass_on.holders(db, int(record.id))
    # Somebody the letter is addressed to stands under "For". Then its owner is the one who has it as well.
    has = (delivered | passed_on | ({record.owner_id} if addressed else set())) - {one.user_id for one in addressed}
    having = [one for one in people if one.user_id in has and (addressed or one.user_id != record.owner_id)]
    may_pass_on = is_owner and settings.multi_user_enabled and feature_enabled("sharing")
    takers = [one for one in pass_on.takers(db, record, people) if one not in addressed] if may_pass_on else []
    return {
        "having": having,
        "takers": takers,
        "passed_on": passed_on,
        "filed": delivered,
        "refusal": pass_on.refusal(record),
        "visible": bool(takers) and all(record.tribe_id in one.tribe_ids for one in takers),
    }


def _about(db: Session, owner_id: str | None, record: FileRecord) -> list[str] | None:
    """Return whom or what the letter is about, or ``None`` for somebody whose letters can only be about themselves."""
    if not owner_id or record.owner_id != owner_id:
        return None
    names = {one.key: one.name for one in targets_of(db, owner_id)}
    keys = targets_now(db, owner_id, [int(record.id)]).get(int(record.id), [])
    return [names[key] for key in keys if key in names] if len(names) > 1 else None


def _instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _scan(db: Session, request: Request, record: FileRecord) -> dict[str, Any] | None:
    """Return the stack scan this letter was cut from, or the letters this scan became, for those who may open it."""
    whole = record.split_parent_id is None
    if whole and not is_split(db, int(record.id)):
        return None
    try:
        row, scan, _ = _reviewable(db, request, int(record.id if whole else record.split_parent_id))
    except HTTPException:  # the scan is gone, or somebody else's
        return None
    title = str(scan.document_title or scan.original_filename or "")
    return {"id": int(scan.id), "whole": whole, "title": title, "letters": int(row.part_count or 0)}


def _can_split(record: FileRecord, can_edit: bool, state: str, scan: dict[str, Any] | None) -> bool:
    """Whether to offer cutting the document into letters. An unknown number of pages is checked after the tap."""
    pdf = _is_pdf(record) or str(record.processed_file_path or "").lower().endswith(".pdf")
    split = bool(scan and scan["whole"])
    return (
        can_edit
        and pdf
        and not split
        and state in ("", "failed")
        and completeness_detail(record).get("page_count") != 1
    )


def _question(db: Session, request: Request, record: FileRecord, owner_id: str | None) -> str:
    """Return the open question about this letter that the user can answer: ``who``, ``page`` or nothing."""
    if record.assignment_pending:
        return "who" if any(one.id == record.id for one in letters_without_person(db, owner_id)) else ""
    if record.page_completeness != "incomplete":
        return ""
    return "page" if any(one.id == record.id for one in incomplete_letters(db, request, owner_id)) else ""


def _context(db: Session, request: Request, record: FileRecord) -> dict[str, Any]:
    owner_id = get_current_owner_id(request)
    role = get_file_role(record, owner_id, db)
    can_edit = role in ("owner", "editor")
    people = tribe_people(db, owner_id)
    by_id = {person.user_id: person for person in people}
    for_ids = [] if record.assignment_pending else pass_on.addressees(db, int(record.id))
    addressed = [by_id[user_id] for user_id in for_ids if user_id in by_id]
    owner = None if record.assignment_pending else by_id.get(record.owner_id)
    status = get_files_processing_status(db, [int(record.id)])[int(record.id)]
    may_give = settings.multi_user_enabled and role == "owner" and not record.legal_hold
    pages = completeness_detail(record).get("page_count")
    paid = paid_by_bank(db, int(record.id)) if role == "owner" else None
    state = ""
    if record.superseded_by_id is not None:
        state = "replaced"
    elif status["status"] == "processing" or (status["status"] == "pending" and not record.ai_metadata):
        state = "reading"
    elif status["status"] == "failed":
        state = "failed"
    scan = _scan(db, request, record)
    matter = matter_of_letter(db, request, record)
    language = detect_language(request)
    out = direction_of(db, int(record.id)) == "out"
    posted = letter_proofs.proofs_of(db, owner_id or "default", [int(record.id)]) if role == "owner" else {}
    return {
        "me": people[0],
        "file": record,
        "fields": _fields(db, record, language),
        "tasks": _tasks(db, record, matter["current"], language, role == "owner"),
        "helps": _helps(db, record) if role == "owner" else [],
        "can_edit": can_edit,
        "can_reply": role == "owner" and not out,
        "can_delete": role == "owner" and settings.allow_file_delete and not record.legal_hold,
        "trash_days": retention_days(),
        "can_send": role == "owner" and record.protection_level != LEVEL_E and sending_enabled(),
        "can_send_letter": role == "owner" and bool(record.processed_file_path),
        "persons": addressed or [one for one in (owner,) if one],
        "can_bring_back": role == "owner" and any(user_id != record.owner_id for user_id in for_ids),
        "about": _about(db, owner_id, record) if role == "owner" else None,
        "copies": _copies(db, record, people, role == "owner", addressed),
        "receivers": _receivers(record, people) if may_give and not record.assignment_pending else [],
        "place": _place(db, request, record, status["destinations"], can_edit),
        "pages": pages if isinstance(pages, int) and pages > 0 else 1,
        "question": _question(db, request, record, owner_id),
        "scan": scan,
        "can_split": _can_split(record, can_edit, state, scan),
        "matter": matter,
        "ask_path": ASK_PATH,
        "state": state,
        "signatures": report_of(record),
        "pdf_damage": damage_of(db, record),
        "sent_letters": sent_as(db, owner_id or "default", [int(record.id)]).get(int(record.id), [])
        if role == "owner"
        else [],
        "posted_letters": posted.get(int(record.id), []),
        "can_post": out and role == "owner",
        "today": date.today(),
        "paid_on": paid.paid_on if paid else None,
        "arrival_stamp": stamp_of(db, record),
        "paper": paper_of(db, int(record.id)),
        "paper_places": known_places(db, request) if can_edit else [],
        "paper_keep": hint_for(db, record),
        "history": history_of(db, record, owner_id, language, can_edit=can_edit),
    }


def next_letter_page(request: Request, file_id: int, db: Session) -> Response | None:
    """Return the page, or ``None`` for the classic interface and for a letter the user may not see."""

    if resolve_interface(request) != NEXT:
        return None
    record = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id == file_id), request).first()
    if record is None:
        return None  # the classic page says so, with the right status
    return render_next_page(request, "letter.html", lambda: _context(db, request, record), db)
