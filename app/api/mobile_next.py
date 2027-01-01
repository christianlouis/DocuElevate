"""Data for the new screens of the iPhone app (#1759).

The screens show the same as the new web pages, so the data comes from the same functions. All of it answers 404 while
``UI_INTERFACE_MODE`` is ``off``: together with ``/mobile/whoami`` that is the remote off switch for released apps.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_login
from app.database import get_db
from app.models import UserProfile
from app.utils.features import feature_enabled, require_feature
from app.utils.letter_search import find_letters
from app.utils.tribe_people import Person, tribe_people
from app.utils.ui_interface import MODE_OFF, interface_mode
from app.utils.user_scope import get_current_owner_id

DbSession = Annotated[Session, Depends(get_db)]


def _owner(request: Request) -> str:
    """Return the caller's id; 401 for strangers, 404 while the new interface is off."""
    owner_id = get_current_owner_id(request)
    if not owner_id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    if interface_mode() == MODE_OFF:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The new interface is off")
    return owner_id


CurrentOwner = Annotated[str, Depends(_owner)]
router = APIRouter(prefix="/mobile", tags=["mobile"])


def _person(person: Person) -> dict[str, Any]:
    return {"id": person.user_id, "name": person.name, "color": person.color, "is_self": person.is_self}


def _first_name(db: Session, request: Request, owner_id: str) -> str:
    """Return the name to greet with, or nothing.

    The app signs in with a token, which knows only the account's id. The name is in the profile, and an id is no name.
    """
    from app.views.general import _greeting_name

    profile = db.query(UserProfile.display_name).filter(UserProfile.user_id == owner_id).first()
    name = str(profile.display_name or "").strip() if profile else ""
    if name and "@" not in name and name != owner_id:
        return name.split()[0]
    name = _greeting_name(get_current_user(request))
    return "" if name == owner_id else name


@router.get("/start", summary="Compartments and open questions for the start screen")
@require_login
def start(request: Request, owner_id: CurrentOwner, db: DbSession) -> dict[str, Any]:
    """Return one compartment per person with the newest letters, and one card per kind of open question.

    ``new_letters`` and ``new`` count letters by the date in them, ``added`` counts what else came in this week.
    ``lead`` is what to do first: the heading, the words on its button and the card (``key``) it opens. It is ``null``
    when nothing is left. ``upcoming`` says whether there are pages for dates and contracts. ``open_total`` also counts what is no question; it stays for apps that do not know ``lead``.
    """
    from app.views.next_start import start_context

    page = start_context(db, request, _first_name(db, request, owner_id), mobile_app=True)
    return {
        "greeting_name": page["greeting_name"],
        "letters": page["letters"],
        "new_letters": page["new_letters"],
        "added": page["added"],
        "open_total": page["open_total"],
        "lead": page["lead"],
        "compartments": [
            {
                "person": _person(one.person),
                "new": one.new,
                "added": one.added,
                "total": one.total,
                "letters": [{"file_id": letter.file_id, "is_new": letter.is_new} for letter in one.letters],
            }
            for one in page["shelf"]
        ],
        "cards": [{"count": 0, **card} for card in page["cards"]],
        "upcoming": feature_enabled("tax_and_deadlines"),
    }


@router.get("/upcoming", summary="What is coming up", dependencies=[Depends(require_feature("tax_and_deadlines"))])
@require_login
def upcoming(request: Request, owner_id: CurrentOwner, db: DbSession) -> dict[str, Any]:
    """Return the open tasks of the web page "What is coming up", soonest first, at most the first page of them.

    A task is changed with ``PATCH /api/own-dates/{own}`` when it has ``own``, else with ``PATCH /api/facts/{id}``.
    """
    from app.views.next_tax import upcoming_context

    page = upcoming_context(request, db, done=False, offset=0)
    return {
        "contracts": page["contracts"],
        "more": page["next_offset"] is not None,
        "groups": [
            {
                "key": group["key"],
                "items": [
                    {
                        "id": None if item.get("own") else item["id"],
                        "own": item.get("own"),
                        "label": item["label"],
                        "day": item["due_date"],
                        "amount": item["amount"],
                        "payment": item["kind"] == "payment_due",
                        "note": item["note"]
                        if item.get("own")
                        else item["document"]["correspondent"] or item["document"]["title"] or "",
                        "file_id": None if item.get("own") else item["document"]["id"],
                        "path": item.get("path"),
                    }
                    for item in group["items"]
                ],
            }
            for group in page["groups"]
        ],
    }


@router.get("/questions", summary="Open questions, one letter each")
@require_login
def questions(request: Request, owner_id: CurrentOwner, db: DbSession) -> dict[str, Any]:
    """Return who letters of a shared intake are for, and which letters lack a page. ``kind=page`` puts those first."""
    from app.views.next_ask import ask_context

    page = ask_context(db, request)
    return {key: page[key] for key in ("questions", "total", "rescan_replaces")}


@router.get("/tribe", summary="Compartments of a Tribe")
@require_login
def tribe(request: Request, owner_id: CurrentOwner, db: DbSession) -> dict[str, Any]:
    """Return the members of one shared Tribe. ``tribe=<id>`` chooses another one of the caller's own Tribes.

    Where the post of others goes is only visible to an admin of the Tribe.
    """
    from app.views.next_tribe import tribe_context

    page = tribe_context(db, request)
    chosen = page["tribe"]
    if chosen is None:
        return {"id": None, "name": "", "is_admin": False, "tribes": [], "compartments": []}
    return {
        "id": chosen.id,
        "name": chosen.name,
        "is_admin": page["is_admin"],
        "tribes": [{"id": one.id, "name": one.name} for one in page["tribes"]],
        "compartments": [
            {
                "person": {**_person(cell["person"]), "color": cell["color"]},
                "is_admin": cell["is_admin"],
                "shows_storage": cell["shows_storage"],
                "storages": cell["storages"],
            }
            for cell in page["cells"]
        ],
    }


@router.get("/letters", summary="Letters in one person's compartment")
@require_login
def letters(
    request: Request,
    owner_id: CurrentOwner,
    db: DbSession,
    person: str,
    page: Annotated[int, Query(ge=1)] = 1,
    show: Annotated[str, Query(max_length=20)] = "",
) -> dict[str, Any]:
    """Return the letters of *person* that the caller may see, newest first; 404 for somebody outside their Tribes.

    ``show`` limits them to ``new`` (dated this week), ``added`` (what else came in this week), ``open`` (the caller is
    asked something about them), ``shared`` (they also lie with somebody else) or ``signed`` (electronically signed). ``counts`` says how many there are of each.
    """
    people = tribe_people(db, owner_id)
    chosen = next((one for one in people if one.user_id == person), None)
    if chosen is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This person is not in your Tribe")
    found = find_letters(db, request, people, person=chosen, page=page, show=show)
    return {
        "person": _person(chosen),
        "total": found.total,
        "page": found.page,
        "pages": found.pages,
        "counts": found.counts,
        "letters": [
            {
                "file_id": one.file_id,
                "title": one.title,
                "sender": one.sender,
                "arrived": one.arrived,
                "is_new": one.is_new,
                "signature": one.signature,
                "people": [_person(holder) for holder in one.people],
                "question": {"kind": one.question.kind, "item_id": one.question.item_id} if one.question else None,
            }
            for one in found.letters
        ],
    }
