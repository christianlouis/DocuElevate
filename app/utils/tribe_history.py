"""History of what decides who gets a Tribe's shared post, with undo (#1146).

Every change of an identity profile, of the AI rule for shared sources, of a role and of the learned numbers
is recorded, and so is every document that leaves the Tribe inbox: who got it, why, and which state of the
rules applied (``rules_version``, the id of the newest rule change at that moment).

Rules can be taken back. A handed-over document cannot: it belongs to its new owner, who alone may pass it on.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models import (
    FileRecord,
    LearnedIdentifier,
    RecipientProfile,
    TribeMembership,
    TribeRoutingChange,
    TribeSettings,
)

PROFILE_CREATED = "profile_created"
PROFILE_UPDATED = "profile_updated"
PROFILE_DELETED = "profile_deleted"
AI_POLICY = "ai_policy"
NUMBER_FORGOTTEN = "number_forgotten"
NUMBER_RESTORED = "number_restored"
ROLE = "role"
ASSIGNED = "assigned"

PROFILE_ACTIONS = frozenset({PROFILE_CREATED, PROFILE_UPDATED, PROFILE_DELETED})
RULE_ACTIONS = PROFILE_ACTIONS | {AI_POLICY, NUMBER_FORGOTTEN, NUMBER_RESTORED}
UNDOABLE = PROFILE_ACTIONS | {AI_POLICY, NUMBER_FORGOTTEN}
#: What only a Tribe admin decides, so only they can take it back.
ADMIN_ONLY = frozenset({AI_POLICY, ROLE})

LIST_FIELDS = ("names", "aliases", "emails", "identifiers", "addresses", "member_ids")
_NUMBER_FIELDS = ("user_id", "kind", "digest", "hint", "source_file_id", "hits")
DEFAULT_POLICY = "default_on"


class CannotUndo(Exception):
    """The change cannot be taken back; the message is the reason (``final``, ``done`` or ``changed``)."""


def _load(raw: Any) -> dict[str, Any]:
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def record_change(
    db: Session,
    tribe_id: str,
    action: str,
    *,
    actor: str | None,
    target: Any = None,
    person: str | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    undoes: int | None = None,
) -> TribeRoutingChange:
    """Add one entry. The caller commits it together with the change itself."""
    row = TribeRoutingChange(
        tribe_id=tribe_id,
        action=action,
        target_id=None if target is None else str(target),
        user_id=person,
        actor_id=actor,
        before=None if before is None else json.dumps(before, ensure_ascii=False),
        after=None if after is None else json.dumps(after, ensure_ascii=False),
        undoes=undoes,
    )
    db.add(row)
    return row


def rules_version(db: Session, tribe_id: str) -> int:
    """Return the id of the Tribe's newest rule change, or 0 when there is none."""
    newest = (
        db.query(func.max(TribeRoutingChange.id))
        .filter(TribeRoutingChange.tribe_id == tribe_id, TribeRoutingChange.action.in_(RULE_ACTIONS))
        .scalar()
    )
    return int(newest or 0)


def record_assignment(
    db: Session,
    record: FileRecord,
    recipients: list[str],
    *,
    reason: str,
    actor: str | None,
    evidence: list[str] | None = None,
) -> None:
    """Record that a document left the Tribe inbox. Neither its title nor its contents are stored."""
    record_change(
        db,
        str(record.tribe_id),
        ASSIGNED,
        actor=actor,
        target=record.id,
        person=str(record.owner_id) if record.owner_id else None,
        after={
            "owner": record.owner_id,
            "recipients": recipients,
            "private": bool(record.is_private),
            "reason": reason,
            "evidence": evidence or [],
            "rules_version": rules_version(db, str(record.tribe_id)),
        },
    )


def profile_state(row: RecipientProfile) -> dict[str, Any]:
    """Return everything an identity profile says."""
    data: dict[str, Any] = {"kind": row.kind, "label": row.label, "user_id": row.user_id}
    for name in LIST_FIELDS:
        try:
            data[name] = json.loads(getattr(row, name) or "[]")
        except ValueError:
            data[name] = []
    return data


def apply_profile_state(row: RecipientProfile, state: dict[str, Any], actor: str) -> None:
    """Write *state* (see :func:`profile_state`) to *row*."""
    row.kind = state["kind"]
    row.label = state["label"]
    row.user_id = state["user_id"]
    for name in LIST_FIELDS:
        setattr(row, name, json.dumps(state.get(name) or [], ensure_ascii=False))
    row.updated_by = actor


def number_state(row: LearnedIdentifier) -> dict[str, Any]:
    """Return a learned number as stored: a keyed hash and its last characters, never the number."""
    return {name: getattr(row, name) for name in _NUMBER_FIELDS}


def list_changes(db: Session, tribe_id: str, *, admin: bool, limit: int, offset: int) -> dict[str, Any]:
    """Return the newest entries first. Someone who only distributes post does not see roles."""
    query = db.query(TribeRoutingChange).filter(TribeRoutingChange.tribe_id == tribe_id)
    if not admin:
        query = query.filter(TribeRoutingChange.action != ROLE)
    total = query.count()
    rows = query.order_by(TribeRoutingChange.id.desc()).offset(offset).limit(limit).all()
    ids = [row.id for row in rows]
    undone = {
        value for (value,) in db.query(TribeRoutingChange.undoes).filter(TribeRoutingChange.undoes.in_(ids)).all()
    }
    items = []
    for row in rows:
        before, after = _load(row.before), _load(row.after)
        for state in (before, after):
            state.pop("digest", None)
        items.append(
            {
                "id": row.id,
                "action": row.action,
                "target_id": row.target_id,
                "actor": row.actor_id,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "before": before or None,
                "after": after or None,
                "undoes": row.undoes,
                "undone": row.id in undone,
                "can_undo": row.action in UNDOABLE and row.id not in undone and (admin or row.action not in ADMIN_ONLY),
            }
        )
    return {"total": total, "items": items}


def undo(db: Session, change: TribeRoutingChange, actor: str) -> TribeRoutingChange:
    """Take *change* back and record that. The caller checked *actor*'s rights and commits.

    Raises:
        CannotUndo: It is final, was taken back already, or somebody changed the same thing since.
    """
    if change.action not in UNDOABLE:
        raise CannotUndo("final")
    if db.query(TribeRoutingChange.id).filter(TribeRoutingChange.undoes == change.id).first() is not None:
        raise CannotUndo("done")
    tribe_id = str(change.tribe_id)
    before, after = _load(change.before), _load(change.after)
    if change.action == AI_POLICY:
        return _undo_policy(db, change, before, after, actor)
    if change.action == NUMBER_FORGOTTEN:
        return _undo_forgotten(db, change, before, actor)

    row = db.get(RecipientProfile, int(str(change.target_id)))
    if row is not None and row.tribe_id != tribe_id:
        row = None
    if (profile_state(row) if row is not None else {}) != after:
        raise CannotUndo("changed")
    if row is not None and not before:
        db.delete(row)
        return record_change(
            db,
            tribe_id,
            PROFILE_DELETED,
            actor=actor,
            target=change.target_id,
            person=after.get("user_id"),
            before=after,
            undoes=int(change.id),
        )
    people = {p for p in [before.get("user_id"), *(before.get("member_ids") or [])] if p}
    if not people <= _members(db, tribe_id):
        raise CannotUndo("changed")  # somebody named in it left the Tribe
    action = PROFILE_UPDATED
    if row is None:
        action = PROFILE_CREATED
        row = RecipientProfile(tribe_id=tribe_id)
        db.add(row)
    apply_profile_state(row, before, actor)
    db.flush()
    return record_change(
        db,
        tribe_id,
        action,
        actor=actor,
        target=row.id,
        person=before.get("user_id"),
        before=after or None,
        after=before,
        undoes=int(change.id),
    )


def _members(db: Session, tribe_id: str) -> set[str]:
    return {u for (u,) in db.query(TribeMembership.user_id).filter(TribeMembership.tribe_id == tribe_id)}


def _undo_policy(
    db: Session, change: TribeRoutingChange, before: dict[str, Any], after: dict[str, Any], actor: str
) -> TribeRoutingChange:
    row = db.query(TribeSettings).filter(TribeSettings.tribe_id == change.tribe_id).first()
    if row is None or (row.tribe_source_ai_policy or DEFAULT_POLICY) != after.get("policy"):
        raise CannotUndo("changed")
    row.tribe_source_ai_policy = before["policy"]
    row.updated_by = actor
    return record_change(
        db, str(change.tribe_id), AI_POLICY, actor=actor, before=after, after=before, undoes=int(change.id)
    )


def _undo_forgotten(db: Session, change: TribeRoutingChange, before: dict[str, Any], actor: str) -> TribeRoutingChange:
    tribe_id = str(change.tribe_id)
    learned_again = (
        db.query(LearnedIdentifier.id)
        .filter(
            LearnedIdentifier.tribe_id == tribe_id,
            LearnedIdentifier.kind == before.get("kind"),
            LearnedIdentifier.digest == before.get("digest"),
            LearnedIdentifier.user_id == before.get("user_id"),
        )
        .first()
    )
    if learned_again is not None or before.get("user_id") not in _members(db, tribe_id):
        raise CannotUndo("changed")
    row = LearnedIdentifier(tribe_id=tribe_id, **{name: before.get(name) for name in _NUMBER_FIELDS})
    db.add(row)
    db.flush()
    return record_change(
        db,
        tribe_id,
        NUMBER_RESTORED,
        actor=actor,
        target=row.id,
        person=before["user_id"],
        after=before,
        undoes=int(change.id),
    )


def forget_person(db: Session, user_id: str) -> int:
    """Remove a deleted account from the history: entries about it go, its name as the acting person too."""
    quoted = json.dumps(user_id, ensure_ascii=False).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    mentions = [
        column.like(f"%{quoted}%", escape="\\") for column in (TribeRoutingChange.before, TribeRoutingChange.after)
    ]
    removed = (
        db.query(TribeRoutingChange)
        .filter(or_(TribeRoutingChange.user_id == user_id, *mentions))
        .delete(synchronize_session=False)
    )
    db.query(TribeRoutingChange).filter(TribeRoutingChange.actor_id == user_id).update(
        {TribeRoutingChange.actor_id: None}, synchronize_session=False
    )
    return int(removed)
