"""Who sees which duplicates (#1567): your own documents, plus every document of a Tribe you administer."""

from fastapi import Request
from sqlalchemy import or_, select
from sqlalchemy.orm import Query

from app.config import settings
from app.models import FileRecord, TribeMembership
from app.utils.user_scope import apply_owner_filter, get_current_owner_id


def apply_duplicate_scope(query: Query, request: Request) -> Query:
    """Limit a ``FileRecord`` query to the duplicates this user may see and handle.

    The normal owner and privacy rules still apply first, so nobody sees a document that someone else marked
    private.  On top of that a user only sees their own documents, and a Tribe admin also sees the documents of
    the Tribes they administer.  A system admin gets no extra view of other people's duplicates.
    """
    query = apply_owner_filter(query, request)
    if not settings.multi_user_enabled:
        return query
    owner = get_current_owner_id(request)
    if not owner:
        return query
    admin_tribes = select(TribeMembership.tribe_id).where(
        TribeMembership.user_id == owner, TribeMembership.role == "admin"
    )
    return query.filter(or_(FileRecord.owner_id == owner, FileRecord.tribe_id.in_(admin_tribes)))
