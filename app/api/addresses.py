"""The person's own address book (#2063): suggestions while typing, and a page to correct it.

Only the person sees the entries, also within a Tribe. Sending and writing letters use them.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.reply_drafts import DbSession, PartyAddress, author
from app.auth import require_login
from app.models import LetterAddress
from app.services import address_book as service
from app.services import address_check

router = APIRouter(prefix="/letters/addresses", tags=["letters"])

Needed = Annotated[str, Field(min_length=1, max_length=80)]


class BookAddress(PartyAddress):
    """An entry needs at least a name, a street and a town."""

    name: Needed
    street: Needed
    city: Needed


def _entry(request: Request, db: DbSession, entry_id: int) -> LetterAddress:
    row = (
        db.query(LetterAddress)
        .filter_by(id=entry_id, owner_id=author(request), hidden=False)
        .filter(LetterAddress.party_key != "")
        .one_or_none()
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Address not found")
    return row


def _kept(row: LetterAddress | None) -> LetterAddress:
    if row is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The name needs letters or digits")
    return row


@router.get("/suggest", summary="Addresses that fit what was typed")
@require_login
def suggest_addresses(
    request: Request, db: DbSession, q: Annotated[str, Query(max_length=80)] = ""
) -> list[dict[str, Any]]:
    """Return at most six addresses. Those the person wrote or used come first; two characters are needed."""
    return [service.as_dict(row) for row in service.suggest(db, author(request), q)]


@router.get("", summary="The address book")
@require_login
def list_addresses(
    request: Request,
    db: DbSession,
    q: Annotated[str, Query(max_length=80)] = "",
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """Return 50 entries by name and the number of all that fit."""
    rows, total = service.entries(db, author(request), q, offset)
    return {"entries": [service.as_dict(row) for row in rows], "total": total}


@router.post("", status_code=status.HTTP_201_CREATED, summary="Add an address")
@require_login
def add_address(request: Request, body: BookAddress, db: DbSession) -> dict[str, Any]:
    """Add an address. An entry with the same name is replaced."""
    row = _kept(service.keep(db, author(request), body.model_dump()))
    db.commit()
    return service.as_dict(row)


class Place(BaseModel):
    """What is checked. A name is refused, so that none goes to Google."""

    model_config = ConfigDict(extra="forbid")

    street: str = Field(max_length=80)
    zip: str = Field(default="", max_length=12)
    city: str = Field(max_length=80)
    country: str = Field(default="", max_length=80)


class CheckChoice(BaseModel):
    """Whether Google may check the addresses of this person."""

    enabled: bool


@router.post("/check", summary="Check an address")
@require_login
def check_address(request: Request, body: Place, db: DbSession) -> dict[str, Any]:
    """Ask Google whether a German address exists. The answer is not stored.

    ``result`` is ``ok``, ``corrected`` (with a ``suggestion``), ``unknown``, or ``skipped`` when nobody was asked.
    """
    result, suggestion = address_check.check(db, author(request), body.model_dump())
    return {"result": result, "suggestion": suggestion}


@router.put("/check", summary="Switch the address check on or off")
@require_login
def switch_check(request: Request, body: CheckChoice, db: DbSession) -> dict[str, bool]:
    """Choose for the own account whether Google checks addresses."""
    address_check.switch(db, author(request), body.enabled)
    db.commit()
    return {"enabled": body.enabled}


@router.put("/{entry_id}", summary="Correct an address")
@require_login
def change_address(request: Request, entry_id: int, body: BookAddress, db: DbSession) -> dict[str, Any]:
    """Correct an address. Later letters no longer change it."""
    row = _kept(service.change(db, _entry(request, db, entry_id), body.model_dump()))
    db.commit()
    return service.as_dict(row)


@router.delete("/{entry_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Remove an address")
@require_login
def remove_address(request: Request, entry_id: int, db: DbSession) -> None:
    """Remove an address. Later letters do not bring it back."""
    service.remove(db, _entry(request, db, entry_id))
    db.commit()
