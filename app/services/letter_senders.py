"""Senders of own letters (#2058): as a private person, as the administrator of a building, or for a relative.

A letter keeps a copy of its sender. A change of the sender reaches the next letters, never one that is written already.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from sqlalchemy.orm import Session

from app.models import FileRecord, LetterSender
from app.services import letter_proxy, signature
from app.services.letter_layout import look_of
from app.services.reply_letter import CLOSING

MAX_SENDERS = 50
#: The parts of the address, as :class:`app.services.letter_pdf.Address` names them. Germany only, like the services.
ADDRESS = ("name", "extra", "street", "zip", "city")
_TEXTS = ("label", *ADDRESS, "phone", "email", "closing", "under_name", "on_behalf_of")


def senders_of(db: Session, owner_id: str) -> list[LetterSender]:
    """Return the senders of a person, the default first."""
    rows = db.query(LetterSender).filter_by(owner_id=owner_id)
    return rows.order_by(LetterSender.is_default.desc(), LetterSender.label, LetterSender.name, LetterSender.id).all()


def find(db: Session, owner_id: str, sender_id: int | None) -> LetterSender | None:
    """Return one sender of this person."""
    if sender_id is None:
        return None
    return db.query(LetterSender).filter_by(id=sender_id, owner_id=owner_id).one_or_none()


def default(db: Session, owner_id: str) -> LetterSender | None:
    """Return the sender a new letter starts with."""
    return next(iter(senders_of(db, owner_id)), None)


def as_dict(db: Session, row: LetterSender) -> dict[str, Any]:
    """Return one sender for the API."""
    proof = db.get(FileRecord, row.proof_file_id) if row.proof_file_id else None
    if proof is not None and proof.deleted_at is not None:
        proof = None
    return {
        "id": row.id,
        **{key: str(getattr(row, key) or "") for key in _TEXTS},
        "signature": row.signature,
        "look": look_of(json.loads(str(row.look))) if row.look else None,
        "is_default": row.is_default,
        "manner": row.manner,
        "proof_file_id": proof.id if proof else None,
        "proof_title": str(proof.document_title or proof.original_filename or "") if proof else "",
        "proof_until": row.proof_until.isoformat() if row.proof_until else None,
        "proof_expired": bool(row.proof_until and row.proof_until < dt.date.today()),
    }


def save(db: Session, owner_id: str, values: dict[str, Any], row: LetterSender | None = None) -> LetterSender | None:
    """Keep a new sender, or change *row*. Returns ``None`` when there are too many. The caller commits."""
    others = [one for one in senders_of(db, owner_id) if row is None or one.id != row.id]
    if row is None:
        if len(others) >= MAX_SENDERS:
            return None
        row = LetterSender(owner_id=owner_id, is_default=False)
        db.add(row)
    for key in _TEXTS:
        if key in values:
            setattr(row, key, values[key])
    for key in ("signature", "manner", "proof_file_id", "proof_until"):
        if key in values:
            setattr(row, key, values[key])
    if "look" in values:
        row.look = json.dumps(look_of(values["look"]), ensure_ascii=False) if values["look"] else None
    # There is always exactly one default. It changes by making another one the default.
    if values.get("is_default") or not any(one.is_default for one in others):
        row.is_default = True
        for one in others:
            one.is_default = False
    db.flush()
    return row


def remove(db: Session, row: LetterSender) -> None:
    """Forget a sender. Its letters stay as they are, and another one becomes the default. The caller commits."""
    owner_id, was_default = str(row.owner_id), row.is_default
    db.delete(row)
    db.flush()
    if was_default and (following := default(db, owner_id)) is not None:
        following.is_default = True
        db.flush()


def for_letter(db: Session, row: LetterSender) -> dict[str, Any]:
    """Return what a letter copies from its sender. The look is only there when the sender has one."""
    values: dict[str, Any] = {
        "sender_id": row.id,
        "sender": {**{key: str(getattr(row, key) or "") for key in ADDRESS}, "country": ""},
        "contact": {key: str(getattr(row, key)) for key in ("phone", "email") if getattr(row, key)},
        "under_name": str(row.under_name or ""),
        "closing": str(row.closing or "") or CLOSING,
        "signature": row.signature,
        "behalf": letter_proxy.behalf_of(row),
    }
    if row.signature == signature.PICTURE and not signature.exists(db, str(row.owner_id)):
        values["signature"] = signature.NONE
    if row.look:
        values["look"] = look_of(json.loads(str(row.look)))
    return values
