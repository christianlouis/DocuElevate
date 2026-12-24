"""Tribe sources without a fixed user and the Tribe inbox (#1487, #1431).

A source whose config says ``"scope": "tribe"`` is the shared intake of one
Tribe, for example the family scanner. Its documents belong to the Tribe, not
to the admin who set the source up:

* Behind a separator sheet for people, the first person becomes the owner and
  the others get a copy in their own destinations.
* Behind a sheet for the whole Tribe, every member can see the document and
  gets a copy.
* Without a sheet the document waits in the Tribe inbox. Tribe admins assign
  it, and until then it goes to the Tribe admins' own destinations.

Documents from a Tribe source are private while they wait or belong to people,
because every member of a Tribe can read the Tribe's non-private documents.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import exists, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app.models import DocumentRecipient, FileRecord, Tribe, TribeMembership, UserIntegration
from app.utils.tribe_scope import ensure_document_scope

logger = logging.getLogger(__name__)

AUDIENCE_PERSON = "person"
AUDIENCE_TRIBE = "tribe"
REASON_TRIBE_ASSIGNMENT = "tribe_assignment"


def _load(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def members(db: Session, tribe_id: str) -> list[str]:
    """Return the members of *tribe_id*, oldest membership first."""
    rows = (
        db.query(TribeMembership.user_id)
        .filter(TribeMembership.tribe_id == tribe_id)
        .order_by(TribeMembership.created_at.asc(), TribeMembership.user_id.asc())
        .all()
    )
    return [str(row.user_id) for row in rows]


def admins(db: Session, tribe_id: str) -> list[str]:
    """Return the admins of *tribe_id*."""
    rows = (
        db.query(TribeMembership.user_id)
        .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.role == "admin")
        .order_by(TribeMembership.created_at.asc(), TribeMembership.user_id.asc())
        .all()
    )
    return [str(row.user_id) for row in rows]


def pending_inbox_filter() -> list[Any]:
    """Filter clauses for documents that wait in a Tribe inbox (split parents are left out)."""
    child = aliased(FileRecord)
    has_parts = exists().where(child.split_parent_id == FileRecord.id)
    return [FileRecord.tribe_intake.is_(True), FileRecord.assignment_pending.is_(True), ~has_parts]


def pending_inbox_counts(db: Session, tribe_ids: list[str]) -> dict[str, int]:
    """Count the waiting inbox documents of each Tribe in *tribe_ids* with one query.

    The caller must have checked that the current user administers these Tribes.
    """
    if not tribe_ids:
        return {}
    rows = (
        db.query(FileRecord.tribe_id, func.count(FileRecord.id))
        .filter(FileRecord.tribe_id.in_(tribe_ids), *pending_inbox_filter())
        .group_by(FileRecord.tribe_id)
        .all()
    )
    return {str(tribe_id): int(count) for tribe_id, count in rows}


def tribe_of_source(db: Session, source_integration_id: int | None, owner_id: str | None) -> Tribe | None:
    """Return the Tribe whose shared intake *source_integration_id* is, else ``None``.

    Checked again on every document: the source's owner must still be an admin
    of that Tribe, otherwise the source falls back to a normal user source.
    """
    if source_integration_id is None or not owner_id:
        return None
    raw = (
        db.query(UserIntegration.config)
        .filter(UserIntegration.id == source_integration_id, UserIntegration.owner_id == owner_id)
        .scalar()
    )
    config = _load(raw)
    tribe_id = config.get("tribe_id")
    if config.get("scope") != "tribe" or not isinstance(tribe_id, str) or not tribe_id:
        return None
    if owner_id not in admins(db, tribe_id):
        logger.info("Tribe source ignored: its owner is no longer an admin of the Tribe")
        return None
    return db.get(Tribe, tribe_id)


def inbox_fields(tribe: Tribe) -> dict[str, Any]:
    """FileRecord fields of a new document that waits in *tribe*'s inbox."""
    return {
        "tenant_id": tribe.tenant_id,
        "tribe_id": tribe.id,
        "tribe_intake": True,
        "assignment_pending": True,
        "is_private": True,
    }


def document_scope(
    db: Session, owner_id: str | None, source_integration_id: int | None, filing_tribe_id: str | None = None
) -> dict[str, Any]:
    """Return the FileRecord fields that place a new document in its Tribe.

    A document from a Tribe source lands in that Tribe's inbox; everything
    else keeps the owner's personal scope. ``billing_tribe_id`` only names the
    Tribe whose package the document counts against (#1503). An upload to a chosen
    Tribe (*filing_tribe_id*) also starts in the personal scope and moves after its
    privacy checks, see ``app.utils.active_tribe``.
    """
    from app.utils.tribe_subscriptions import billing_tribe_id

    counted_for = billing_tribe_id(db, owner_id, source_integration_id, filing_tribe_id)
    tribe = tribe_of_source(db, source_integration_id, owner_id)
    if tribe is not None:
        return {**inbox_fields(tribe), "billing_tribe_id": counted_for}
    tenant_id, tribe_id = ensure_document_scope(db, owner_id)
    scope = {"tenant_id": tenant_id, "tribe_id": tribe_id, "billing_tribe_id": counted_for}
    return {**scope, "filing_tribe_id": filing_tribe_id} if filing_tribe_id else scope


def add_recipient(db: Session, file_id: int, user_id: str, tribe_id: str, reason: str, sheet_id: str | None) -> None:
    """Record *user_id* as a recipient of *file_id* once. The caller commits."""
    exists = (
        db.query(DocumentRecipient.id)
        .filter(DocumentRecipient.file_id == file_id, DocumentRecipient.user_id == user_id)
        .first()
    )
    if exists is not None:
        return
    try:
        with db.begin_nested():
            db.add(
                DocumentRecipient(file_id=file_id, user_id=user_id, tribe_id=tribe_id, reason=reason, sheet_id=sheet_id)
            )
    except IntegrityError:
        pass  # recorded by a parallel run


def assign(
    db: Session,
    record: FileRecord,
    *,
    audience: str,
    people: list[str],
    reason: str,
    sheet_id: str | None = None,
    actor: str | None = None,
    evidence: list[str] | None = None,
) -> list[str]:
    """Give *record* to *people* (or the whole Tribe) and return everyone who now gets it.

    Only for documents of the Tribe intake; *people* must be members of the
    record's Tribe (the caller checks). For ``audience == "tribe"`` *people* is
    ignored. *actor* is the person who decided (``None``: DocuElevate did) and
    *evidence* says what it rests on; both go to the Tribe's history (#1146).
    The caller commits.
    """
    from app.services.matters import follow_owner
    from app.utils.tribe_history import record_assignment

    tribe_members = members(db, record.tribe_id)
    if audience == AUDIENCE_TRIBE:
        record.is_private = record.protection_level == "E"  # never shared (#1577)
        record.privacy_manual_override = None
        targets = tribe_members
    else:
        targets = [p for p in dict.fromkeys(people) if p in tribe_members]
        if not targets:
            return []
        record.owner_id = targets[0]
        record.is_private = True
    record.assignment_pending = False
    if record.protection_level == "E":
        # Never shared (#1577): only the owner gets it, whoever else was picked.
        targets = [str(record.owner_id)] if record.owner_id else []
    record_assignment(db, record, targets, reason=reason, actor=actor, evidence=evidence)
    for person in targets:
        if person != record.owner_id:
            add_recipient(db, record.id, person, record.tribe_id, reason, sheet_id)
    follow_owner(db, record)  # its person is known now
    return targets


def is_tribe_intake(record: FileRecord | None) -> bool:
    """True for a document that came in through the shared intake of its Tribe."""
    return bool(record is not None and getattr(record, "tribe_intake", False))


def pending_admins(db: Session, record: FileRecord | None) -> list[str]:
    """Return the Tribe admins who get a copy of a document that waits in the inbox."""
    if record is None or not getattr(record, "assignment_pending", False):
        return []
    return [a for a in admins(db, record.tribe_id) if a != record.owner_id]
