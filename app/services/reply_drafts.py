"""Drafts of cancellations, objections, free replies (#1943) and letters without an occasion (#2057).

Fill them in, change them, and file them as a document.

The details come from the contract, the letter and the account, each with its source. What is not known stays a visible
gap. Nothing is sent from here: a filed letter is an ordinary document that the person may send as a letter afterwards.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import shutil
import uuid
from collections.abc import Iterable
from dataclasses import asdict
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Contract,
    ContractDocument,
    FileRecord,
    LetterAccount,
    LetterAddress,
    LetterDraft,
    UserProfile,
)
from app.services import address_book, letter_enclosures, letter_fonts, letter_proxy, letter_senders, matters, signature
from app.services.letter_layout import Look, look_of
from app.services.letter_pdf import Address
from app.services.reply_letter import (
    CANCELLATION,
    CLOSING,
    LETTER,
    OBJECTION,
    REPLY,
    as_text,
    compose,
    look_in,
    missing,
    render_pdf,
    rewrite,
)
from app.utils import document_versions
from app.utils import letter_reading as reading
from app.utils.contracts import HIDDEN_STATUSES, provider_key
from app.utils.file_operations import hash_file
from app.utils.filename_utils import get_unique_filepath_with_counter, sanitize_filename
from app.utils.logging import log_task_progress
from app.utils.paperless_fields import document_date
from app.utils.protection import clean_value, inherit_protection, metadata_of
from app.utils.tribe_inbox import document_scope

logger = logging.getLogger(__name__)

#: Below this many days a letter by post may arrive too late.
SHORT_DAYS = 7
#: How many letters of the other side are searched for its address.
MAX_LETTERS = 12
_EMPTY = asdict(Address(name="", street="", zip="", city=""))
_SENDER_KEYS = ("name", "street", "zip", "city")


class ReplyError(Exception):
    """A draft cannot be changed or filed. ``key`` names the text ``reply.error_<key>``."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------


def _stored(db: Session, owner_id: str, party_key: str) -> LetterAddress | None:
    return db.query(LetterAddress).filter_by(owner_id=owner_id, party_key=party_key[:200]).one_or_none()


def _as_dict(row: LetterAddress) -> dict[str, str]:
    return {key: str(getattr(row, key) or "") for key in _EMPTY}


def own_address(db: Session, owner_id: str) -> tuple[dict[str, str], str]:
    """Return the person's own address and where it comes from: ``account``, ``letterxpress`` or ``none``."""
    row = letter_senders.default(db, owner_id)
    if row is not None:
        return letter_senders.for_letter(db, row)["sender"], "account"
    access = db.query(LetterAccount).filter_by(owner_id=owner_id).one_or_none()
    if access is not None:
        return {**_EMPTY, **{key: str(getattr(access, f"sender_{key}")) for key in _SENDER_KEYS}}, "letterxpress"
    profile = db.query(UserProfile.display_name).filter(UserProfile.user_id == owner_id).scalar()
    return {**_EMPTY, "name": str(profile or "")[:80]}, "none"


def _starting_sender(db: Session, owner_id: str) -> tuple[dict[str, Any], str]:
    """Return what a new letter takes from the default sender, and where the address comes from."""
    row = letter_senders.default(db, owner_id)
    if row is not None:
        values = letter_senders.for_letter(db, row)
        proof = letter_proxy.with_proof(db, owner_id, row, [])
        return {**values, **({"enclosures": proof} if proof else {})}, "account"
    address, source = own_address(db, owner_id)
    return {"sender": address}, source


def keep_sender(db: Session, owner_id: str, address: dict[str, str], sender_id: int | None = None) -> int | None:
    """Keep the address a person wrote for a sender, or else for the default one. Returns its id. Caller commits."""
    row = letter_senders.find(db, owner_id, sender_id) or letter_senders.default(db, owner_id)
    saved = letter_senders.save(db, owner_id, address, row)
    return int(saved.id) if saved is not None else None


def _same_owner(column: Any, owner_id: str | None) -> Any:
    return column.is_(None) if owner_id is None else column == owner_id


def _letters_of_party(db: Session, owner_id: str | None, party: str) -> list[FileRecord]:
    """Return the newest letters of the owner that came from *party*."""
    word = max(party.split(), key=len, default="")
    key = provider_key(party)
    if len(word) < 3 or not key:
        return []
    pattern = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = (
        db.query(FileRecord)
        .filter(_same_owner(FileRecord.owner_id, owner_id), FileRecord.is_duplicate.is_(False))
        .filter(FileRecord.ai_metadata.ilike(f"%{pattern}%", escape="\\"))
        .order_by(FileRecord.id.desc())
        .limit(MAX_LETTERS * 3)
        .all()
    )
    same = [row for row in rows if provider_key(matters.counterparty_of(metadata_of(row))) == key]
    return same[:MAX_LETTERS]


def _party_address(
    db: Session, owner_id: str, party: str, letters: Iterable[FileRecord], own: dict[str, str]
) -> tuple[dict[str, str], str, int | None]:
    """Return the address of the other side, its source and the letter it stands in."""
    row = _stored(db, owner_id, provider_key(party)) if provider_key(party) else None
    if row is not None and row.source == address_book.PERSON and not row.hidden:
        return _as_dict(row), "remembered", None
    for letter in letters:
        found = reading.find_address(str(letter.ocr_text or ""), party, [Address(**own)])
        if found is not None:
            return asdict(found), "letter", int(letter.id)
    return {**_EMPTY, "name": party[:80]}, "none", None


# ---------------------------------------------------------------------------
# A new draft
# ---------------------------------------------------------------------------


def contract_of(db: Session, record: FileRecord) -> Contract | None:
    """Return the contract a letter belongs to."""
    return (
        db.query(Contract)
        .join(ContractDocument, ContractDocument.contract_id == Contract.id)
        .filter(ContractDocument.file_id == record.id, _same_owner(Contract.owner_id, record.owner_id))
        .filter(Contract.status.notin_(HIDDEN_STATUSES))
        .order_by(Contract.id.desc())
        .first()
    )


def contract_letters(db: Session, contract: Contract) -> list[FileRecord]:
    """Return the newest letters of a contract that belong to the same person."""
    return (
        db.query(FileRecord)
        .join(ContractDocument, ContractDocument.file_id == FileRecord.id)
        .filter(ContractDocument.contract_id == contract.id, _same_owner(FileRecord.owner_id, contract.owner_id))
        .order_by(FileRecord.created_at.desc(), FileRecord.id.desc())
        .limit(MAX_LETTERS)
        .all()
    )


def _end_of(contract: Contract | None, today: dt.date) -> dt.date | None:
    """Return the day the contract ends, unless it is over or the last day to cancel for it has passed."""
    if contract is None or contract.renews_on is None or contract.renews_on < today:
        return None
    return None if contract.cancel_by and contract.cancel_by < today else contract.renews_on


def _cancellation(contract: Contract | None, letters: list[FileRecord], today: dt.date) -> dict[str, Any]:
    end = _end_of(contract, today)
    content: dict[str, Any] = {
        "end": end.isoformat() if end else None,
        # Whoever pays by standing order or transfer has given no direct debit mandate.
        "debit": not (contract and contract.payment_kind in ("standing_order", "transfer")),
        "number": "",
        "number_label": "Vertragsnummer",
    }
    sources: dict[str, Any] = {"end": "contract" if end else "none", "number": "none"}
    texts = [(int(letter.id), str(letter.ocr_text or "")) for letter in letters]
    if contract is not None and contract.reference:
        labels = (reading.label_of(text, str(contract.reference)) for _, text in texts)
        content["number"] = str(contract.reference)[:80]
        content["number_label"] = next((label for label in labels if label), "Vertragsnummer")
        sources["number"] = "contract"
    else:
        for file_id, text in texts:
            number = reading.find_number(text, objection=False)
            if number is not None:
                content.update(number=number.value, number_label=number.label)
                sources.update(number="letter", number_file=file_id)
                break
    return {**content, "sources": sources}


def _about_letter(record: FileRecord, party: str, kind: str) -> dict[str, Any]:
    """Return the details of an objection to a letter or of a free reply to it."""
    text, metadata = str(record.ocr_text or ""), metadata_of(record)
    number = reading.find_number(text, objection=True)
    if number is None and kind == REPLY:
        number = reading.find_number(text, objection=False)
    stored = clean_value(metadata.get("reference_number"))
    if number is None and stored:
        number = reading.Number(reading.label_of(text, stored) or "Aktenzeichen", stored[:80])
    try:
        day = dt.date.fromisoformat(document_date(metadata) or "").isoformat()
    except ValueError:
        day = None  # a gap, never the day it came in
    word = {}
    if kind == OBJECTION:
        title = f"{record.document_title or ''} {clean_value(metadata.get('document_type')) or ''}"
        word = {"word": reading.objection_word(party, title, reading.find_objection_note(text))}
    source = int(record.id)
    return {
        **word,
        "notice_day": day,
        "number": number.value if number else "",
        "number_label": number.label if number else "Aktenzeichen",
        "sources": {
            "notice_day": "letter" if day else "none",
            "notice_day_file": source,
            "number": "letter" if number else "none",
            "number_file": source,
        },
    }


def open_draft(
    db: Session, owner_id: str, kind: str, record: FileRecord | None, contract: Contract | None
) -> LetterDraft | None:
    """Return the draft of this kind that is not filed yet for a letter or contract, or ``None``."""
    query = db.query(LetterDraft).filter_by(owner_id=owner_id, kind=kind).filter(LetterDraft.filed_at.is_(None))
    if contract is not None:
        query = query.filter(LetterDraft.contract_id == contract.id)
    else:
        query = query.filter(LetterDraft.file_id == (record.id if record else None))
    return query.order_by(LetterDraft.id.desc()).first()


def _last_look(db: Session, owner_id: str) -> Look:
    """Return the look of the letter the person changed last."""
    row = (
        db.query(LetterDraft.content)
        .filter(LetterDraft.owner_id == owner_id)
        .order_by(LetterDraft.updated_at.desc(), LetterDraft.id.desc())
        .first()
    )
    return look_in(json.loads(row[0])) if row else look_of({})


def create_letter(db: Session, owner_id: str, assistant: str = "") -> LetterDraft:
    """Return a new letter about anything, with the own address and nothing else filled in. The caller commits.

    *assistant* names who writes it when that is not the person. Several of them may be open side by side. One that was never touched is taken again instead of a second empty one.
    """
    sender, source = _starting_sender(db, owner_id)
    subject, body = compose(LETTER, {})
    content = {
        "free": True,
        "marks": True,
        "recipient": dict(_EMPTY),
        "party": "",
        "number": "",
        "number_label": "Ihr Zeichen",
        "no_number": True,
        "subject": subject,
        "body": body,
        "closing": CLOSING,
        "look": _last_look(db, owner_id),
        "edited": False,
        "sources": {"sender": source, "recipient": "none", "recipient_file": None, "number": "none"},
        **sender,
        **({"assistant": assistant} if assistant else {}),
    }
    text = json.dumps(content, ensure_ascii=False)
    known = db.query(LetterDraft).filter_by(owner_id=owner_id, kind=LETTER, filed_at=None, content=text).first()
    if known is not None:
        return known
    draft = LetterDraft(owner_id=owner_id, kind=LETTER, content=text)
    db.add(draft)
    db.flush()
    return draft


def create(
    db: Session,
    owner_id: str,
    kind: str,
    *,
    record: FileRecord | None = None,
    contract: Contract | None = None,
    today: dt.date | None = None,
) -> LetterDraft:
    """Return a filled-in draft, or the one that is already there. The caller commits.

    Args:
        db: Database session.
        owner_id: The author; nobody else sees the draft.
        kind: ``cancellation``, ``objection`` or ``reply``.
        record: The letter it answers. A cancellation finds its contract by itself.
        contract: The contract to cancel.
        today: For tests.
    """
    if kind == CANCELLATION and contract is None and record is not None:
        contract = contract_of(db, record)
    if kind != CANCELLATION:
        contract = None
    known = open_draft(db, owner_id, kind, record, contract)
    if known is not None:
        return known
    letters = [record] if record is not None else []
    if contract is not None:
        letters += [one for one in contract_letters(db, contract) if record is None or one.id != record.id]
    if record is None and letters:
        record = letters[0]
    if contract is not None:
        party = str(contract.provider)
    else:
        party = matters.counterparty_of(metadata_of(record)) if record is not None else ""
    day = today or dt.date.today()
    content = _cancellation(contract, letters, day) if kind == CANCELLATION else _about_letter(record, party, kind)  # type: ignore[arg-type]
    file_owner = record.owner_id if record is not None else contract.owner_id if contract is not None else None
    have = {int(one.id) for one in letters}
    letters += [one for one in _letters_of_party(db, file_owner, party) if int(one.id) not in have]
    sender, sender_source = _starting_sender(db, owner_id)
    recipient, recipient_source, recipient_file = _party_address(db, owner_id, party, letters, sender["sender"])
    content["sources"].update(sender=sender_source, recipient=recipient_source, recipient_file=recipient_file)
    content.update(**sender, recipient=recipient, party=party, no_number=False, edited=False)
    content["subject"], content["body"] = compose(kind, content)
    draft = LetterDraft(
        owner_id=owner_id,
        kind=kind,
        file_id=record.id if record is not None else None,
        contract_id=contract.id if contract is not None else None,
        content=json.dumps(content, ensure_ascii=False),
    )
    db.add(draft)
    db.flush()
    return draft


# ---------------------------------------------------------------------------
# Changing it
# ---------------------------------------------------------------------------


def content_of(draft: LetterDraft) -> dict[str, Any]:
    """Return the stored content."""
    return json.loads(str(draft.content))


def day_of(draft: LetterDraft) -> dt.date:
    """Return the date on the letter: the day it was filed, until then today."""
    return draft.filed_at.date() if draft.filed_at else dt.date.today()


def pdf_of(db: Session, draft: LetterDraft, content: dict[str, Any] | None = None, day: dt.date | None = None) -> bytes:
    """Return the draft as a PDF, with the picture of the signature when the person chose it.

    Raises:
        LetterError: The PDF cannot be made.
    """
    content = content or content_of(draft)
    chosen = content.get("signature") == signature.PICTURE
    owner_id = str(draft.owner_id)
    picture = signature.load(db, owner_id) if chosen else None
    return render_pdf(content, day or day_of(draft), picture, letter_fonts.load(db, owner_id, look_in(content)["font"]))


def printed(
    db: Session, draft: LetterDraft, content: dict[str, Any] | None = None, day: dt.date | None = None
) -> bytes:
    """Return the letter with its enclosures behind it, as it is filed and sent.

    Raises:
        LetterError: The PDF cannot be made, or an enclosure is gone.
    """
    content = content or content_of(draft)
    enclosed = letter_enclosures.records(db, str(draft.owner_id), content.get("enclosures") or [])
    return letter_enclosures.put_behind(db, pdf_of(db, draft, content, day), enclosed)


def gaps_of(db: Session, draft: LetterDraft, content: dict[str, Any] | None = None) -> list[str]:
    """Return what keeps the draft from being filed, see :func:`app.services.reply_letter.missing`."""
    content = content or content_of(draft)
    owner_id, enclosed = str(draft.owner_id), content.get("enclosures") or []
    gone = letter_enclosures.lost(db, owner_id, enclosed)
    row = letter_senders.find(db, owner_id, content.get("sender_id"))
    over = any(letter_proxy.expired(row, one) for one in enclosed)
    return missing(content) + ["enclosure"] * bool(gone) + ["proof"] * over


def change(db: Session, draft: LetterDraft, values: dict[str, Any], *, remember: bool = True) -> None:
    """Take over what the person changed. The caller commits.

    Addresses are kept for the next letter, unless *remember* is off because an assistant wrote them. ``subject`` and ``body`` make the text the person's own; ``reset`` goes
    back to the template, ``undo`` to the text before the last one of the AI.
    """
    if draft.filed_at is not None:
        raise ReplyError("filed")
    before = content_of(draft)
    after = {**before, "sources": dict(before["sources"])}
    owner_id = str(draft.owner_id)
    if "sender_id" in values:
        chosen = letter_senders.find(db, owner_id, values["sender_id"])
        if chosen is None:
            raise ReplyError("no_sender")
        after.update(letter_senders.for_letter(db, chosen))
        after["enclosures"] = letter_proxy.with_proof(db, owner_id, chosen, before.get("enclosures") or [])
        after["sources"]["sender"] = "account"
    if "sender" in values:
        after["sender"] = {**_EMPTY, "extra": after["sender"].get("extra", ""), **values["sender"]}
        after["sources"]["sender"] = "account"
        address = {key: after["sender"][key] for key in letter_senders.ADDRESS}
        after["sender_id"] = keep_sender(db, owner_id, address, after.get("sender_id"))
    if "recipient" in values:
        after["recipient"] = {**_EMPTY, **values["recipient"]}
        after["sources"].update(recipient="person", recipient_file=None)
        key = provider_key(before.get("party") or after["recipient"]["name"])
        if remember and key and draft.kind != LETTER:  # that one is saved while the person still types, see file_draft
            address_book.keep(db, owner_id, after["recipient"], key)
    details = [name for name in ("number", "end", "notice_day", "word") if name in values and name in before]
    for name in details:
        after[name] = values[name]
        after["sources"][name] = "person"
    if "number" in details:
        after["no_number"] = not values["number"]
        after["number_label"] = values.get("number_label") or before["number_label"]
    if values.get("signature") == signature.PICTURE and not signature.exists(db, owner_id):
        raise ReplyError("no_signature")
    if "look" in values:
        font = str(values["look"].get("font") or "")
        if font.startswith(letter_fonts.PREFIX) and letter_fonts.find(db, owner_id, font) is None:
            raise ReplyError("no_font")
        after["look"] = look_of(values["look"])
    if "enclosures" in values:
        chosen_files = [(one["file_id"], one.get("title")) for one in values["enclosures"]]
        sender = letter_senders.find(db, owner_id, after.get("sender_id"))
        after["enclosures"] = letter_proxy.mark(sender, letter_enclosures.take(db, owner_id, chosen_files))
    for name in ("closing", "signature"):
        if name in values:
            after[name] = values[name]
    if values.get("reset"):
        after["edited"] = False
    other_name = before.get("behalf") != after.get("behalf") and not after["edited"]
    if (details or other_name or values.get("reset")) and draft.kind != LETTER:
        rewrite(str(draft.kind), before, after)
    for name in ("subject", "body"):
        if name in values:
            text = values[name].strip()
            if name == "body" and text != after[name]:
                after["marks"] = True
            after["edited"] = after["edited"] or text != after[name]
            after[name] = text
    if values.get("undo") and before.get("body_before") is not None:
        for name in ("body", "subject", "closing"):
            if before.get(f"{name}_before") is not None:
                after.update({name: before[f"{name}_before"], f"{name}_before": before[name]})
        after["edited"] = True
    draft.content = json.dumps(after, ensure_ascii=False)
    db.flush()


def replace_text(db: Session, draft: LetterDraft, parts: dict[str, str], **more: Any) -> None:
    """Put another ``body``, ``subject`` or ``closing`` into the draft and keep the ones before. The caller commits."""
    if draft.filed_at is not None:
        raise ReplyError("filed")
    content = content_of(draft)
    before = {f"{name}_before": content.get(name) if name in parts else None for name in ("body", "subject", "closing")}
    content.update(**before, **parts, edited=True, marks=True, **more)
    draft.content = json.dumps(content, ensure_ascii=False)
    db.flush()


def keep_asked(db: Session, draft: LetterDraft, asked: list[dict[str, Any]]) -> None:
    """Keep the list of documents that the letter asks for (#1944). The caller commits."""
    if draft.filed_at is not None:
        raise ReplyError("filed")
    draft.content = json.dumps({**content_of(draft), "asked": asked}, ensure_ascii=False)
    db.flush()


# ---------------------------------------------------------------------------
# What to know about it
# ---------------------------------------------------------------------------


def deadline(db: Session, draft: LetterDraft, today: dt.date | None = None) -> tuple[dt.date, str] | None:
    """Return the last day to cancel and whether it is ``over``, ``short`` or ``fine``."""
    contract = db.get(Contract, draft.contract_id) if draft.contract_id else None
    if contract is None or contract.cancel_by is None:
        return None
    days = (contract.cancel_by - (today or dt.date.today())).days
    return contract.cancel_by, "over" if days < 0 else "short" if days < SHORT_DAYS else "fine"


def way_of(db: Session, draft: LetterDraft) -> str:
    """Return how the letter has to arrive, see :func:`app.utils.letter_reading.way_to_send`."""
    content = content_of(draft)
    if draft.kind in (REPLY, LETTER):
        return "reply"
    if draft.kind == OBJECTION:
        office = "finanzamt" in f"{content.get('party')} {content['recipient']['name']}".lower()
        return reading.way_to_send(objection=content["word"], tax_office=office)
    contract = db.get(Contract, draft.contract_id) if draft.contract_id else None
    words = [content.get("party") or ""]
    if contract is not None:
        words.append(str(contract.kind or ""))
    record = db.get(FileRecord, draft.file_id) if draft.file_id else None
    if record is not None:
        words += [str(record.document_title or ""), str(metadata_of(record).get("document_type") or "")]
    return reading.way_to_send(contract=" ".join(words), since=contract.start_date if contract is not None else None)


# ---------------------------------------------------------------------------
# Filing it
# ---------------------------------------------------------------------------


def _word(draft: LetterDraft, content: dict[str, Any]) -> str:
    """Return the kind of letter, as it stands in title and type of the document."""
    return {CANCELLATION: "Kündigung", REPLY: "Antwort", LETTER: "Brief"}.get(str(draft.kind)) or content["word"]


def _metadata(draft: LetterDraft, content: dict[str, Any], day: dt.date) -> dict[str, Any]:
    """Return what the AI would otherwise read from the letter; nobody has to, because it was written here."""
    word, recipient = _word(draft, content), content["recipient"]["name"]
    title = f"{content['subject']} ({recipient})" if draft.kind == LETTER else f"{word} {recipient}"
    return {
        "filename": f"{day.isoformat()}_{sanitize_filename(title).replace(' ', '_')}",
        "title": title,
        "date": day.isoformat(),
        "absender": content["sender"]["name"],
        "empfaenger": recipient,
        "correspondent": recipient,
        "document_type": word,
        "reference_number": content.get("number") or "",
        "tags": [word],
        "language": "de",
        "summary": f"{content['subject']}. Selbst geschriebener Brief an {recipient}.",
        "confidence_score": 100,
    }


def _store(
    db: Session, draft: LetterDraft, source: FileRecord | None, content: dict[str, Any], day: dt.date
) -> tuple[FileRecord, str, str, dict[str, Any]]:
    """Create the document; return it with its working copy, text and details."""
    pdf = printed(db, draft, content, day)
    enclosed = letter_enclosures.records(db, str(draft.owner_id), content.get("enclosures") or [])
    text, metadata = as_text(content, day), _metadata(draft, content, day)
    base = str(uuid.uuid4())
    folders = [os.path.join(settings.workdir, name) for name in ("original", "tmp")]
    for folder in folders:
        os.makedirs(folder, exist_ok=True)
    original, working = (get_unique_filepath_with_counter(folder, base, ".pdf") for folder in folders)
    with open(original, "wb") as target:
        target.write(pdf)
    shutil.copy(original, working)
    owner_id = source.owner_id if source is not None else None if draft.owner_id == "default" else draft.owner_id
    scope = document_scope(db, owner_id, None)
    if source is not None and source.tribe_id:
        # The answer is seen by those who see the letter; otherwise their matter would fall apart.
        scope.update(tenant_id=source.tenant_id, tribe_id=source.tribe_id)
    record = FileRecord(
        owner_id=owner_id,
        filehash=hash_file(original),
        original_filename=f"{metadata['filename']}.pdf",
        local_filename=working,
        original_file_path=original,
        file_size=len(pdf),
        mime_type="application/pdf",
        is_duplicate=False,
        ocr_text=text,
        ai_metadata=json.dumps(metadata, ensure_ascii=False),
        document_title=metadata["title"],
        ai_source_locked=any(one.ai_source_locked for one in (source, *enclosed) if one is not None),
        # Nobody else knows about a letter that answers nothing, or that is written for somebody else. Its author may
        # share it later.
        is_private=(draft.kind == LETTER or bool(content.get("behalf"))) and owner_id is not None,
        **scope,
    )
    inherit_protection(record, [one for one in (source, *enclosed) if one is not None])
    if any((one.tenant_id, one.tribe_id) != (record.tenant_id, record.tribe_id) for one in enclosed):
        # Its pages now stand in this letter. Whoever could not see them before must not see them here.
        record.is_private = owner_id is not None
    db.add(record)
    db.flush()
    document_versions.keep_received(db, record)
    return record, working, text, metadata


def _put_in_matter(db: Session, record: FileRecord, source: FileRecord | None) -> None:
    """Put the filed letter next to the one it answers; the two start a matter when there is none."""
    if source is None or source.owner_id != record.owner_id or not matters.takes_part(db, source):
        return
    matters.lock_owner(db, record.owner_id)
    known = matters.linked_matter(db, int(source.id))
    matter = matters.bring_together(db, record, source)
    if known is None:
        matter.title = str(record.document_title)[: matters.MAX_TITLE]


def file_draft(db: Session, draft: LetterDraft, day: dt.date | None = None) -> FileRecord:
    """Make a document out of the draft, once, and put it into the matter of the letter it answers. Commits.

    Raises:
        ReplyError: Something is missing, or it is filed already.
        LetterError: The PDF cannot be made, or an enclosure is gone.
    """
    from app.tasks.embed_metadata_into_pdf import embed_metadata_into_pdf

    content = content_of(draft)
    if draft.filed_at is not None:
        raise ReplyError("filed")
    if gaps_of(db, draft, content):
        raise ReplyError("gaps")
    day = day or dt.date.today()
    # Whoever sets the time first files it. A second click finds it taken.
    now = dt.datetime.now(dt.timezone.utc)
    taken = (
        db.query(LetterDraft)
        .filter(LetterDraft.id == draft.id, LetterDraft.filed_at.is_(None))
        .update({LetterDraft.filed_at: now}, synchronize_session=False)
    )
    if not taken:
        db.rollback()
        raise ReplyError("filed")
    source = db.get(FileRecord, draft.file_id) if draft.file_id else None
    paths: list[str] = []
    try:
        record, working, text, metadata = _store(db, draft, source, content, day)
        paths = [str(record.original_file_path), working]
        draft.filed_file_id = record.id
        db.flush()
        _put_in_matter(db, record, source)
        if draft.kind == LETTER:
            address_book.keep(db, str(draft.owner_id), content["recipient"])
        db.commit()
    except Exception:
        db.rollback()
        for path in paths:
            if os.path.exists(path):
                os.remove(path)
        raise
    db.refresh(record)
    task_id = f"letter-draft-{draft.id}"
    file_id = int(record.id)
    log_task_progress(task_id, "create_file_record", "success", "Written in DocuElevate", file_id=file_id)
    log_task_progress(task_id, "extract_text", "success", "Text of the draft", file_id=file_id)
    log_task_progress(task_id, "extract_metadata_with_gpt", "success", "Details of the draft", file_id=file_id)
    embed_metadata_into_pdf.delay(working, text, metadata, file_id)
    return record


def recipient_for_letter(db: Session, owner_id: str, file_id: int) -> dict[str, str] | None:
    """Return the address on a letter that was written here, for sending it. It already stands in the window."""
    draft = db.query(LetterDraft).filter_by(owner_id=owner_id, filed_file_id=file_id).first()
    return content_of(draft)["recipient"] if draft is not None else None
