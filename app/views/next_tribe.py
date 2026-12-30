"""Tribe page of the new interface: one compartment per person, and one free for an invitation (#1756)."""

from typing import Any

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.api.tribes import list_invitations, pending_invitations
from app.models import IntegrationDirection, Tribe, TribeMembership, UserIntegration
from app.utils.project_delivery import everyday_destinations
from app.utils.reading_grants import readers_of
from app.utils.tribe_colors import TRIBE_COLORS
from app.utils.tribe_people import Person, tribe_people
from app.utils.tribe_scope import personal_tribe_id
from app.utils.user_scope import get_current_owner_id
from app.views.base import render_next_page

OWN_PARAMETERS = {"tribe", "person", "invitation"}


def _shared_tribes(db: Session, owner_id: str) -> list[Tribe]:
    """Return the Tribes *owner_id* shares with others, without the personal one."""
    rows = (
        db.query(Tribe)
        .join(TribeMembership, TribeMembership.tribe_id == Tribe.id)
        .filter(TribeMembership.user_id == owner_id)
        .order_by(Tribe.name.asc(), Tribe.id.asc())
    )
    return [tribe for tribe in rows if tribe.id != personal_tribe_id(owner_id, str(tribe.tenant_id))]


def _storages(db: Session, user_ids: list[str]) -> dict[str, list[str]]:
    """Return the names of the storages the post of each person goes to."""
    rows = (
        db.query(UserIntegration.owner_id, UserIntegration.name)
        .filter(
            UserIntegration.owner_id.in_(user_ids),
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.is_active.is_(True),
            everyday_destinations(),
        )
        .order_by(UserIntegration.id.asc())
    )
    found: dict[str, list[str]] = {}
    for user_id, name in rows:
        found.setdefault(str(user_id), []).append(str(name))
    return found


def _colors(cells: list[dict[str, Any]], chosen: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every colour with the other person who has it. A taken colour is only free when none is left."""
    owners = {cell["color"]: cell["person"].name for cell in cells if cell is not chosen}
    full = len(owners) >= len(TRIBE_COLORS)
    return [
        {"key": key, "taken_by": "" if full else owners.get(key, ""), "chosen": key == chosen["color"]}
        for key in TRIBE_COLORS
    ]


def tribe_context(db: Session, request: Request) -> dict[str, Any]:
    """Return the compartments. The iPhone app gets the same through ``/api/mobile/tribe``."""
    owner_id = str(get_current_owner_id(request))
    people = {str(one.user_id): one for one in tribe_people(db, owner_id)}
    tribes = _shared_tribes(db, owner_id)
    wanted = request.query_params.get("tribe")
    tribe = next((one for one in tribes if one.id == wanted), tribes[0] if tribes else None)
    invited = pending_invitations(request, db)
    if tribe is None:
        return {"me": people[owner_id], "tribe": None, "invited": invited}

    members = (
        db.query(TribeMembership)
        .filter(TribeMembership.tribe_id == tribe.id)
        .order_by(TribeMembership.created_at.asc(), TribeMembership.id.asc())
        .all()
    )
    is_admin = any(row.user_id == owner_id and row.role == "admin" for row in members)
    # Where somebody's post goes is their own business and that of the Tribe's admins.
    storages = _storages(db, [str(row.user_id) for row in members] if is_admin else [owner_id])
    cells = []
    for row in members:
        person: Person = people[str(row.user_id)]
        visible = is_admin or person.is_self
        cells.append(
            {
                "id": row.id,
                "person": person,
                "color": row.color if row.color in TRIBE_COLORS else person.color,
                "shows_storage": visible,
                "storages": storages.get(str(row.user_id), []) if visible else [],
                "is_admin": row.role == "admin",
            }
        )
    invitations = []
    if is_admin:
        invitations = [
            one
            for one in list_invitations(request, str(tribe.id), db)
            if not (one["accepted_at"] or one["revoked_at"] or one["expired"])
        ]
    asked = request.query_params.get("person", "")
    chosen = next((cell for cell in cells if str(cell["id"]) == asked), None)
    opened = request.query_params.get("invitation", "")
    invitation = next((one for one in invitations if str(one["id"]) == opened), None)
    if chosen is None and not is_admin:
        chosen = next(cell for cell in cells if cell["person"].is_self)
    return {
        "me": people[owner_id],
        "tribe": tribe,
        "tribes": tribes if len(tribes) > 1 else [],
        "cells": cells,
        "is_admin": is_admin,
        "invitations": invitations,
        "invitation": invitation,
        "chosen": None if invitation else chosen,
        "readers": readers_of(db, owner_id),
        "colors": _colors(cells, chosen) if chosen and (is_admin or chosen["person"].is_self) else [],
        "invited": invited,
    }


def next_tribe_page(request: Request, db: Session) -> Response | None:
    """Return the page, or ``None`` for the classic interface and for an installation without accounts."""
    if get_current_owner_id(request) is None or set(request.query_params) - OWN_PARAMETERS:
        return None
    return render_next_page(request, "tribe.html", lambda: tribe_context(db, request), db)
