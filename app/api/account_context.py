"""Context profile of the signed-in user for agents (#1579): ``GET/PUT /api/account/context``.

Only the caller's own profile. The calendar address is write-only: the API says whether one is stored, never
which one. Returning it needs the token scope ``profile:read_secrets`` from #1580, which does not exist yet.
"""

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import UserContextProfile
from app.utils.context_profile import ContextProfileError, apply_update, clean_objects, context_view, get_profile
from app.utils.projects import ProjectError, replace_property_objects
from app.utils.tax_places import check_people, replace_people
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/account/context", tags=["context-profile"])
DbSession = Annotated[Session, Depends(get_db)]


class ContextObject(BaseModel):
    """A property such as a rented flat; stored as a project of the kind rental, own_use or association (#1564).

    ``id`` keeps a renamed property the same one. ``tax_person_id`` is whose tax return it belongs to.
    """

    id: int | None = None
    name: str = Field(..., max_length=120)
    address: str = Field(default="", max_length=300)
    kind: Literal["rental", "own_use", "association"] = "rental"
    tax_person_id: int | None = None


class TaxPersonBody(BaseModel):
    """Somebody without an account whose tax return the user also does, and how letters write the name."""

    id: int | None = None
    name: str = Field(..., max_length=120)
    names: list[Annotated[str, Field(max_length=200)]] = Field(default_factory=list, max_length=10)


class ContextProfileBody(BaseModel):
    """Fields to change; a field left out keeps its value. An empty calendar address removes it."""

    calendar_ics_url: str | None = Field(default=None, max_length=2000)
    employer: str | None = Field(default=None, max_length=200)
    employer_reimburses: list[Literal["travel", "overnight", "meals"]] | None = None
    has_business: bool | None = None
    business_profit_method: Literal["euer", "balance", "none"] | None = None
    objects: list[ContextObject] | None = Field(default=None, max_length=20)
    notes_for_agents: str | None = Field(default=None, max_length=2000)
    tax_people: list[TaxPersonBody] | None = Field(default=None, max_length=10)


def _owner(request: Request) -> str:
    owner = get_current_owner_id(request)
    if not owner:
        raise HTTPException(status_code=401, detail="Not signed in")
    return owner


@router.get("")
@require_login
def get_context(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the caller's context profile (empty values when none is stored)."""
    return context_view(db, _owner(request))


@router.put("")
@require_login
def put_context(request: Request, body: ContextProfileBody, db: DbSession) -> dict[str, Any]:
    """Change the caller's context profile and refresh ``Kontext.md`` in destinations with companion files."""
    return save_context(db, _owner(request), body)


def save_context(db: Session, owner: str, body: ContextProfileBody) -> dict[str, Any]:
    """Store the fields set in *body* and return the profile. Also used by the MCP server."""
    data = body.model_dump(exclude_unset=True)
    people = data.pop("tax_people", None)
    if "objects" in data and data["objects"] is not None:
        data["objects"] = [dict(o) for o in data["objects"]]
    for key in ("employer_reimburses", "objects"):
        if key in data and data[key] is None:
            data[key] = []
    if data.get("has_business") is None:
        data.pop("has_business", None)
    profile = get_profile(db, owner)
    if profile is None:
        profile = UserContextProfile(owner_id=owner)
        db.add(profile)
    try:
        apply_update(profile, data)
        if people is not None:
            replace_people(db, owner, people)
        if "objects" in data:
            check_people(db, owner, data["objects"])
            replace_property_objects(db, owner, clean_objects(data["objects"]))
    except (ContextProfileError, ProjectError) as exc:
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from None
    db.commit()
    from app.tasks.agent_sidecar import queue_context_mirror
    from app.tasks.tax_review import queue_tax_sorting

    queue_context_mirror(owner)
    if people is not None or "objects" in data:
        queue_tax_sorting(owner)
    return context_view(db, owner)
