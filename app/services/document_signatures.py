"""Which documents are signed electronically, by whom, and how much each signature is worth.

A PDF names its signers, but not the level of the signature. DocuElevate derives it from the certificate and from the
trusted lists of the European Union (see :mod:`app.services.signed_letter`). Only "qualified" is a finding of its own; the
other levels are said to be likely, because only the protocol of the provider proves them. A picture of a signature
without a certificate is not recognised.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app import database
from app.models import FileRecord
from app.services import signed_letter as letters
from app.utils.signed_pdf import signed_file

logger = logging.getLogger(__name__)

QUALIFIED, SEAL, LIKELY, ADVANCED = "qualified", "seal", "likely", "advanced"
SERVICE, SIMPLE = "service", "simple"
UNCLEAR, EXTENDED, CHANGED = "unclear", "extended", "changed"
#: From the weakest to the strongest. The weakest signature decides what a document is called.
LEVELS = (CHANGED, EXTENDED, UNCLEAR, SIMPLE, SERVICE, ADVANCED, LIKELY, SEAL, QUALIFIED)
#: Entries of a certificate that only a person has.
_PERSON = {"given_name", "surname", "pseudonym"}


#: Why a signature says less than its certificate.
EXPIRED, ADDED, INVALID, CLAIMED = "expired", "added", "invalid", "claimed"


def _level(certificate: Any, state: str) -> str:
    if state in (letters.QUALIFIED, letters.SEAL):
        return state
    if certificate.subject == certificate.issuer:
        return SIMPLE
    if state == letters.UNCHECKED:
        return UNCLEAR
    if _PERSON & set(certificate.subject.native):
        return UNCLEAR if state == letters.EXPIRED else ADVANCED
    return SERVICE


def _signer(signature: Any, registry: Any, last: bool) -> dict[str, Any]:
    """Return what one signature says. *registry* is missing when no trusted list could be read."""
    status = letters._status(signature)
    certificate = status.signing_cert
    when, stamped = letters._time(status)
    organisation = certificate.subject.native.get("organization_name")
    entry = {
        "name": letters._name(certificate.subject),
        "organisation": str(organisation)[:200] if isinstance(organisation, str) else "",
        "issuer": letters._name(certificate.issuer),
        "time": when.isoformat() if when else None,
        "stamped": stamped,
    }
    untouched = letters._untouched(status)
    if not status.intact:
        return entry | {"level": CHANGED, "note": None}
    if not status.valid:
        return entry | {"level": UNCLEAR, "note": INVALID}
    if last and not untouched:
        # What was signed is all still there. Many providers append check data at the end, but it can be more than that.
        return entry | {"level": EXTENDED, "note": None}
    if letters.country_of(certificate) not in letters.COUNTRIES:
        state = letters.OTHER  # only the European Union has qualified signatures
    elif registry is None:
        state = letters.UNCHECKED
    else:
        state = letters.issuer_state(signature, registry)
    level = _level(certificate, state)
    if registry is not None and level != SIMPLE and state in (letters.EXPIRED, letters.OTHER):
        stated = letters.state_as_stated(signature, registry)
        if stated == letters.UNLISTED:
            return entry | {"level": UNCLEAR, "note": CLAIMED}
        if level == UNCLEAR:
            level = {letters.QUALIFIED: LIKELY, letters.OTHER: ADVANCED}.get(stated, UNCLEAR)
    # Something was added before the next person signed. The later signatures cover it, this one does not.
    note = EXPIRED if level == UNCLEAR and state == letters.EXPIRED else None if untouched else ADDED
    return entry | {"level": level, "note": note}


def _weakest(signers: list[dict[str, Any]]) -> str:
    levels = [UNCLEAR if one["note"] == ADDED else one["level"] for one in signers]
    return min(levels, key=LEVELS.index, default=UNCLEAR)


def read(data: bytes, lists: Callable[[frozenset[str]], Any] | None = None) -> list[dict[str, Any]] | None:
    """Return the signatures of a PDF in the order they were made, or ``None`` when they cannot be read.

    Args:
        data: The PDF.
        lists: Returns the trust services of some countries. A bulk run passes one that remembers them.
    """
    try:
        signatures = letters._signatures(data)[: letters.MAX_SIGNATURES]
        countries = frozenset(letters.country_of(one.signer_cert) for one in signatures) & letters.COUNTRIES
        registry = None
        if countries:
            try:
                registry = (lists or letters.trusted_lists)(countries)
                if not any(True for _ in registry.known_certificate_authorities):
                    registry = None
            except Exception as exc:  # noqa: BLE001 - an unreachable list is no verdict on the signature
                logger.warning("The trusted lists could not be read (%s)", type(exc).__name__)
        return [_signer(one, registry, one is signatures[-1]) for one in signatures]
    except Exception as exc:  # noqa: BLE001 - the file comes from outside and may be broken in any way
        logger.info("The signatures of a document could not be read (%s)", type(exc).__name__)
        return None


def note(db: Session, file_id: int, lists: Callable[[frozenset[str]], Any] | None = None) -> str | None:
    """Read the signatures of a document and store them. Returns the level, or ``None`` without a signature."""
    record = db.get(FileRecord, file_id)
    if record is None:
        return None
    path = signed_file(record)
    data = Path(path).read_bytes() if path else b""
    signers = read(data, lists) if path else []
    level = None if signers == [] else _weakest(signers or [])
    db.refresh(record)
    if signed_file(record) != path:
        return None  # replaced while the lists were read; the next task looks at the new file
    record.signature_level = level
    record.signature_report = (
        json.dumps({"sha256": hashlib.sha256(data).hexdigest(), "signers": signers or []}, ensure_ascii=False)
        if level
        else None
    )
    db.commit()
    return level


def unread(owner_id: str, file_ids: list[int]) -> Iterator[int]:
    """Yield the signed documents of *owner_id* nobody has looked at yet, newest first, or those of *file_ids*."""
    before: int | None = None
    while True:
        with database.SessionLocal() as db:
            query = db.query(FileRecord).filter(FileRecord.owner_id == owner_id, FileRecord.deleted_at.is_(None))
            query = query.filter(FileRecord.id.in_(file_ids) if file_ids else FileRecord.signature_level.is_(None))
            if before is not None:
                query = query.filter(FileRecord.id < before)
            rows = query.order_by(FileRecord.id.desc()).limit(500).all()
            db.expunge_all()
        if not rows:
            return
        before = int(rows[-1].id)
        yield from (int(record.id) for record in rows if signed_file(record))


def report_of(record: FileRecord) -> dict[str, Any] | None:
    """Return the level and the signers of a document for its page, or ``None`` without a signature."""
    if not record.signature_level:
        return None
    signers = json.loads(str(record.signature_report))["signers"]
    for one in signers:
        one["time"] = datetime.fromisoformat(one["time"]) if one["time"] else None
    return {"level": record.signature_level, "signers": signers}
