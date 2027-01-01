"""The Tribe a person has chosen to work in: where their own uploads go and what lists and search show (#1844).

Nothing here decides who may see a document. ``apply_owner_filter`` does that first; the view only leaves out more.

An upload is not put into a Tribe at once. It starts in the owner's personal space with ``filing_tribe_id`` set and
moves when the privacy rules and the protection level have been applied, so members never see a document in between
that turns out to be private. When processing fails, it stays where only the owner sees it.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Request
from sqlalchemy import and_, or_
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import QUARANTINE_TRIBE_ID, FileRecord, Tribe, TribeMembership, UserProfile
from app.utils.i18n import translate
from app.utils.token_scopes import is_limited_token
from app.utils.tribe_scope import ensure_personal_scope, personal_tribe_id, tribe_display_name
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)

#: Sent by apps that show the chosen Tribe on their screens: the id of the Tribe shown, nothing for "all Tribes".
SHOWN_TRIBE_HEADER = "X-DocuElevate-Tribe"


def is_member(db: Session, tribe_id: str | None, user_id: str | None) -> bool:
    """Return whether *user_id* is a member of *tribe_id* right now."""
    if not tribe_id or not user_id or tribe_id == QUARANTINE_TRIBE_ID:
        return False
    row = db.query(TribeMembership.id).filter(TribeMembership.tribe_id == tribe_id, TribeMembership.user_id == user_id)
    return row.first() is not None


def chosen_tribe_id(db: Session, owner_id: str | None) -> str | None:
    """Return the Tribe *owner_id* works in, or ``None`` for "all Tribes". A Tribe they left no longer counts."""
    if not settings.multi_user_enabled or not owner_id:
        return None
    # One query, because every list and the start page ask for it.
    membership = and_(
        TribeMembership.tribe_id == UserProfile.active_tribe_id, TribeMembership.user_id == UserProfile.user_id
    )
    chosen = (
        db.query(UserProfile.active_tribe_id)
        .join(TribeMembership, membership)
        .filter(UserProfile.user_id == owner_id, UserProfile.active_tribe_id != QUARANTINE_TRIBE_ID)
        .first()
    )
    return str(chosen[0]) if chosen else None


def _has_token(request: Request) -> bool:
    """Return whether an app or a script calls with a token."""
    if getattr(request.state, "api_token_user", None):
        return True
    return request.headers.get("authorization", "").lower().startswith("bearer ")


def _shown_tribe(db: Session, request: Request) -> str | None:
    """Return the Tribe the calling app shows on its screens (#1843), or ``None`` for all.

    The app names the Tribe it shows instead of relying on the stored choice. That choice may have changed on the web
    a moment ago, and an upload must never go to other people than the label says. Scripts and older apps show nothing
    and send nothing, so for them nothing is left out and nothing is shared unseen. A token with limited scopes was
    not made for sharing with a Tribe, so the header changes nothing for it.
    """
    shown = request.headers.get(SHOWN_TRIBE_HEADER)
    if not shown or is_limited_token(request):
        return None
    owner_id = get_current_owner_id(request)
    if owner_id and (shown == personal_tribe_id(owner_id) or is_member(db, shown, owner_id)):
        return shown
    return None


def tribe_in_view(db: Session, request: Request) -> str | None:
    """Return the Tribe that lists, search and uploads of this request are limited to, or ``None`` for all."""
    if not settings.multi_user_enabled:
        return None
    if _has_token(request):
        return _shown_tribe(db, request)
    return choice_of_request(db, request, get_current_owner_id(request))


def choice_of_request(db: Session, request: Request, owner_id: str | None) -> str | None:
    """Return :func:`chosen_tribe_id`, asked once per request: a page needs it for its list and for the menu."""
    known = getattr(request.state, "chosen_tribe", None)
    if isinstance(known, tuple) and known[0] == owner_id:
        return known[1]
    chosen = chosen_tribe_id(db, owner_id)
    request.state.chosen_tribe = (owner_id, chosen)
    return chosen


def apply_tribe_view(query: Query, request: Request) -> Query:
    """Limit a ``FileRecord`` query to the chosen Tribe. Use it together with ``apply_owner_filter``, never instead."""
    tribe_id = tribe_in_view(query.session, request)
    if tribe_id is None:
        return query
    on_its_way = and_(FileRecord.filing_tribe_id == tribe_id, FileRecord.owner_id == get_current_owner_id(request))
    return query.filter(or_(FileRecord.tribe_id == tribe_id, on_its_way))


def upload_target(db: Session, request: Request, owner_id: str | None) -> dict[str, str]:
    """Return the task argument that files an upload into the chosen Tribe; empty when it stays personal.

    Taken when the person uploads, not when the worker starts: switching the Tribe afterwards must not move a
    document that is still waiting.
    """
    tribe_id = tribe_in_view(db, request)
    if tribe_id is None or not owner_id or tribe_id == personal_tribe_id(owner_id):
        return {}
    return {"filing_tribe_id": tribe_id}


def tribe_for_part(parent: FileRecord | None, owner_id: str | None) -> str | None:
    """Return the Tribe a document made from *parent* belongs in, or ``None`` for the owner's personal space."""
    if parent is None or not owner_id or parent.owner_id != owner_id or parent.tribe_intake:
        return None
    target = parent.filing_tribe_id or parent.tribe_id
    if target in (None, QUARANTINE_TRIBE_ID, personal_tribe_id(owner_id, str(parent.tenant_id))):
        return None
    return str(target)


def file_into_tribe(db: Session, record: FileRecord) -> bool:
    """Move a checked document into the Tribe its owner uploaded it to. Commits; returns whether it moved."""
    target = record.filing_tribe_id
    if not isinstance(target, str) or not target:
        return False
    tribe = db.get(Tribe, target)
    moved = tribe is not None and is_member(db, target, record.owner_id)
    if moved:
        record.tenant_id = tribe.tenant_id
        record.tribe_id = tribe.id
    else:
        logger.info("File %s stays in the personal space: its owner is no longer a member of the Tribe", record.id)
    record.filing_tribe_id = None
    if moved:
        from app.services.paper_originals import follow_letter

        follow_letter(db, record)
    db.commit()
    return moved


def choose_tribe(db: Session, owner_id: str, tribe_id: str | None) -> None:
    """Remember the Tribe to work in, ``None`` for all. The caller checked the membership and commits."""
    if tribe_id == personal_tribe_id(owner_id):
        ensure_personal_scope(db, owner_id)
    profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
    if profile is None:
        profile = UserProfile(user_id=owner_id)
        db.add(profile)
    profile.active_tribe_id = tribe_id


def working_tribes(
    db: Session, owner_id: str | None, locale: str, request: Request | None = None
) -> list[dict[str, Any]]:
    """Return the Tribes a person can work in, the chosen one marked. No mark means all Tribes.

    Empty for somebody who only has their personal space. Pass *request* to reuse the choice it already looked up.
    """
    if not settings.multi_user_enabled or not owner_id:
        return []
    rows = (
        db.query(Tribe)
        .join(TribeMembership, TribeMembership.tribe_id == Tribe.id)
        .filter(TribeMembership.user_id == owner_id, Tribe.id != QUARANTINE_TRIBE_ID)
        .all()
    )
    own = personal_tribe_id(owner_id)
    names = {str(row.id): tribe_display_name(row, owner_id, locale) for row in rows}
    if not set(names) - {own}:
        return []
    # Invited people get their personal space with the first document; it can be chosen before.
    names.setdefault(own, translate("tribes.personal_space", locale))
    chosen = choice_of_request(db, request, owner_id) if request is not None else chosen_tribe_id(db, owner_id)
    tribes = [
        {"tribe_id": key, "name": name, "active": key == chosen, "personal": key == own} for key, name in names.items()
    ]
    return sorted(tribes, key=lambda tribe: str(tribe["name"]).casefold())
