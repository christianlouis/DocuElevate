"""The people a user shares post with, each with a name and one colour (#1750).

The new interface shows one compartment per person. Every page takes the people from here, so that a person has
the same name and colour everywhere.
"""

from dataclasses import dataclass

from sqlalchemy import case
from sqlalchemy.orm import Session

from app.models import TribeMembership, UserProfile
from app.utils.tribe_colors import DEFAULT_COLOR, TRIBE_COLORS
from app.utils.tribe_scope import personal_tribe_id


@dataclass(frozen=True)
class Person:
    """One person as the new interface shows them.

    Attributes:
        user_id: Stable owner id, or ``None`` for the only person of an installation without accounts.
        name: Name to show; never empty.
        color: A key of ``TRIBE_COLORS``.
        is_self: The signed-in user.
        tribe_ids: Tribes this person shares with the signed-in user.
        administers: Shared Tribes in which this person is an admin.
    """

    user_id: str | None
    name: str
    color: str = DEFAULT_COLOR
    is_self: bool = False
    tribe_ids: frozenset[str] = frozenset()
    administers: frozenset[str] = frozenset()


def readable_name(display_name: str | None, user_id: str | None) -> str:
    """Return a name for people: the profile's, else the part of an address before the ``@``, else the id."""
    name = (display_name or "").strip()
    return name or str(user_id or "").split("@")[0].strip() or "?"


def tribe_people(db: Session, owner_id: str | None, own_name: str = "") -> list[Person]:
    """Return the signed-in user first, then everyone in their Tribes in joining order. One query.

    Only members of the user's own Tribes are returned. Someone in several of these Tribes appears once, with the
    colour from the shared Tribe that comes first by id; a personal Tribe counts last.

    Args:
        db: Database session.
        owner_id: The result of ``get_current_owner_id(request)``.
        own_name: Shown for the user when their profile has no name.
    """
    if owner_id is None:
        return [Person(None, own_name or "?", is_self=True)]
    mine = db.query(TribeMembership.tribe_id).filter(TribeMembership.user_id == owner_id)
    rows = (
        db.query(TribeMembership, UserProfile.display_name)
        .outerjoin(UserProfile, UserProfile.user_id == TribeMembership.user_id)
        .filter(TribeMembership.tribe_id.in_(mine))
        .order_by(
            case((TribeMembership.user_id == owner_id, 0), else_=1),
            TribeMembership.created_at.asc(),
            TribeMembership.id.asc(),
        )
        .all()
    )
    names: dict[str, str] = {}
    memberships: dict[str, list[TribeMembership]] = {owner_id: []}
    for membership, display_name in rows:
        user_id = str(membership.user_id)
        memberships.setdefault(user_id, []).append(membership)
        fallback = own_name if user_id == owner_id else ""
        names[user_id] = readable_name(display_name or fallback, user_id)

    def is_personal(membership: TribeMembership) -> bool:
        return bool(membership.tribe_id == personal_tribe_id(owner_id, str(membership.tenant_id)))

    def rank(membership: TribeMembership) -> tuple[bool, str]:
        return is_personal(membership), str(membership.tribe_id)

    people = []
    for user_id, entries in memberships.items():
        color = str(min(entries, key=rank).color) if entries else DEFAULT_COLOR
        people.append(
            Person(
                user_id=user_id,
                name=names.get(user_id) or readable_name(own_name, user_id),
                color=color if color in TRIBE_COLORS else DEFAULT_COLOR,
                is_self=user_id == owner_id,
                tribe_ids=frozenset(str(entry.tribe_id) for entry in entries),
                administers=frozenset(
                    str(entry.tribe_id) for entry in entries if entry.role == "admin" and not is_personal(entry)
                ),
            )
        )
    return people
