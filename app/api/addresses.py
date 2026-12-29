"""The person's own address book (#2063): suggestions while typing, and a page to correct it.

Only the person sees the entries, also within a Tribe. Sending and writing letters use them.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import Field

from app.api.reply_drafts import DbSession, PartyAddress, author
from app.auth import require_login
from app.models import LetterAddress
from app.services import address_book as service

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
