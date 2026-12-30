"""
User-scoping utilities for multi-user document isolation.

When ``multi_user_enabled`` is ``True`` in settings, every document query
is filtered by the authenticated user's identifier so that each user sees
only their own documents.  When the flag is ``False`` (default), all
documents are visible to all users (single-user / shared mode).
"""

import logging

from fastapi import HTTPException, Request, status
from sqlalchemy import and_, exists, func, or_, select, tuple_
from sqlalchemy.orm import Query, Session, aliased
from sqlalchemy.sql import Select, false

from app.config import settings
from app.models import (
    FILE_SHARE_ROLE_EDITOR,
    FILE_SHARE_ROLE_VIEWER,
    DocumentRecipient,
    DocumentSplitProposal,
    FileRecord,
    FileShare,
    ReadingGrant,
    TribeMembership,
)
from app.utils.token_scopes import TokenScopeDenied, is_limited_token

logger = logging.getLogger(__name__)

# Stack scans that may hold letters of several people: cut already, or waiting for somebody to decide about it.
_STACK_STATUSES = ("checking", "proposed", "needs_review", "applying", "applied")

# Role hierarchy: higher index = more rights
_ROLE_RANK: dict[str, int] = {
    FILE_SHARE_ROLE_VIEWER: 1,
    FILE_SHARE_ROLE_EDITOR: 2,
    "owner": 3,
}


def _owner_id_from_user(user: dict) -> str | None:
    """Extract the owner identifier from a user dict.

    Priority: ``sub`` (OAuth subject) → ``preferred_username`` → ``email`` → ``id``.
    """
    return user.get("sub") or user.get("preferred_username") or user.get("email") or user.get("id")


def get_current_owner_id(request: Request) -> str | None:
    """Extract the owner identifier for the current authenticated user.

    The owner ID is derived from the user's session data or, when no session
    is present, from a valid Bearer API token in the ``Authorization`` header.
    This ensures that both browser-based (session cookie) and mobile/API
    (Bearer token) requests are correctly identified.

    Priority for user resolution:

    1. Session ``user`` dict (set by OAuth or local login).
    2. ``request.state.api_token_user`` (set by ``require_login`` or an
       earlier call to this function during the same request).
    3. Direct Bearer token look-up against the database.

    Within the resolved user dict the owner ID is chosen as:
    ``sub`` → ``preferred_username`` → ``email`` → ``id``.

    Args:
        request: The current FastAPI request with session data.

    Returns:
        A stable string identifier for the user, or ``None``.
    """
    # 1. Resolve through the central auth helper so revoked/expired
    # server-side sessions cannot continue to pass owner-scoped dependencies.
    from app.auth import get_current_user

    user = get_current_user(request)
    if user and isinstance(user, dict):
        return _owner_id_from_user(user)

    # 2. Already-resolved API token user (cached by require_login or a
    #    prior dependency call during this request)
    api_user = getattr(request.state, "api_token_user", None)
    if isinstance(api_user, dict):
        from app.auth import _deletion_fenced

        if not _deletion_fenced(request, api_user):
            return _owner_id_from_user(api_user)

    # 3. Direct Bearer token resolution – necessary when this function is
    #    invoked as a FastAPI dependency (via Depends) which runs *before*
    #    the @require_login decorator wrapper has had a chance to resolve
    #    the token and populate request.state.api_token_user.
    auth_header = request.headers.get("authorization", "")
    if isinstance(auth_header, str) and auth_header.startswith("Bearer "):
        try:
            from app.auth import _resolve_bearer_user
            from app.database import SessionLocal

            db = SessionLocal()
            try:
                resolved = _resolve_bearer_user(request, db)
            finally:
                db.close()

            if resolved:
                # Cache so subsequent calls (and require_login) skip the DB
                request.state.api_token_user = resolved
                return _owner_id_from_user(resolved)
        except TokenScopeDenied:
            raise
        except Exception:
            logger.debug("Bearer token resolution failed in get_current_owner_id", exc_info=True)

    return None


def get_document_upload_owner_id(request: Request) -> str | None:
    """Return the owner that must be attached to a user-initiated upload.

    Single-user installations intentionally keep the historic ``NULL`` owner.
    In multi-user mode an upload without a stable authenticated owner would
    create an inaccessible, cross-tenant quarantine record.  Reject that state
    before any bytes are written or background work is queued.
    """
    if not settings.multi_user_enabled:
        return None

    owner_id = get_current_owner_id(request)
    if not owner_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A stable authenticated user is required to upload documents",
        )
    return owner_id


def apply_owner_filter(query: Query, request: Request) -> Query:
    """Conditionally filter a ``FileRecord`` query by the current user.

    In multi-user mode users see their own documents and non-private
    documents in their Tribes. Explicit shares grant access to non-private
    documents within the same tenant, and so does a member who lets the user
    read all their letters (:func:`granted_file_ids`). An absent owner never widens access.

    When multi-user mode is disabled the query is returned unchanged.

    Args:
        query: A SQLAlchemy query selecting ``FileRecord`` rows.
        request: The current FastAPI request (for session inspection).

    Returns:
        The (possibly filtered) query.
    """
    if is_limited_token(request):
        # Level E is never handed to agents and scripts (#1577), whatever else the token may do.
        query = query.filter(func.coalesce(FileRecord.protection_level, "") != "E")
    if not settings.multi_user_enabled:
        return query

    owner_id = get_current_owner_id(request)
    if owner_id is None:
        # No authenticated user — return empty result set
        return query.filter(false())

    # Tenant/Tribe membership is evaluated before visibility.  Platform or
    # Tribe administration never widens this boundary and never overrides an
    # owner's private flag.
    member_scopes = select(TribeMembership.tenant_id, TribeMembership.tribe_id).where(
        TribeMembership.user_id == owner_id
    )
    member_tenants = select(TribeMembership.tenant_id).where(TribeMembership.user_id == owner_id)
    in_member_tribe = tuple_(FileRecord.tenant_id, FileRecord.tribe_id).in_(member_scopes)
    in_member_tenant = FileRecord.tenant_id.in_(member_tenants)

    # The owner can read their document only inside a current membership; any
    # member of the same Tribe can read a non-private document.
    conditions = [
        and_(in_member_tribe, FileRecord.owner_id == owner_id),
        and_(in_member_tribe, FileRecord.is_private.is_(False)),
    ]

    # Include files explicitly shared with this user
    from sqlalchemy import select as sa_select

    conditions.append(
        and_(
            in_member_tenant,
            FileRecord.is_private.is_(False),
            FileRecord.id.in_(sa_select(FileShare.file_id).where(FileShare.shared_with_user_id == owner_id)),
        )
    )

    # Letters of people who let this user read everything of theirs
    conditions.append(FileRecord.id.in_(granted_file_ids(owner_id)))

    # Optionally include unclaimed (owner_id IS NULL) documents, but only for
    # members of the document's quarantine Tribe. Tenant membership alone must
    # not make shared intake visible across otherwise isolated Tribes.
    if settings.unowned_docs_visible_to_all:
        conditions.append(and_(in_member_tribe, FileRecord.is_private.is_(False), FileRecord.owner_id.is_(None)))

    return query.filter(or_(*conditions))


def tribe_peer_user_ids(user_id: str) -> Select[tuple[str]]:
    """Return a SQL subquery of users sharing an exact tenant/Tribe scope.

    Tenant membership by itself is intentionally insufficient: two Tribes in
    one SaaS tenant must not disclose their member directory to each other.
    """
    member_scopes = select(TribeMembership.tenant_id, TribeMembership.tribe_id).where(
        TribeMembership.user_id == user_id
    )
    return (
        select(TribeMembership.user_id)
        .where(tuple_(TribeMembership.tenant_id, TribeMembership.tribe_id).in_(member_scopes))
        .distinct()
    )


def granted_file_ids(reader_id: str) -> Select[tuple[int]]:
    """Return a SQL subquery of the letters others let *reader_id* read with a ``ReadingGrant``.

    A giver opens the letters they own, and those that lie with them because the owner's scan was addressed to them.
    A letter that concerns several people opens only when each of them besides the reader has agreed. Never opened:
    private letters, protection level E, post that waits for a person, and stack scans that hold several letters.
    It counts only while giver and reader share a Tribe.
    """
    from app.utils.pass_on import REASON_ADDRESSEE, REASON_PASSED_ON

    letter = aliased(FileRecord)
    givers = select(ReadingGrant.giver_id).where(
        ReadingGrant.reader_id == reader_id,
        ReadingGrant.giver_id != reader_id,
        ReadingGrant.giver_id.in_(tribe_peer_user_ids(reader_id)),
    )
    tenants = select(TribeMembership.tenant_id).where(TribeMembership.user_id == reader_id)
    # Like the owner's own access: only inside a current membership of the letter's Tribe.
    owned = and_(
        letter.owner_id.in_(givers),
        exists().where(
            TribeMembership.user_id == letter.owner_id,
            TribeMembership.tenant_id == letter.tenant_id,
            TribeMembership.tribe_id == letter.tribe_id,
        ),
    )
    # Nobody passes on what they cannot open themselves, so the owner's share must still be there.
    addressed = letter.id.in_(
        select(DocumentRecipient.file_id)
        .join(
            FileShare,
            and_(
                FileShare.file_id == DocumentRecipient.file_id,
                FileShare.shared_with_user_id == DocumentRecipient.user_id,
            ),
        )
        .where(DocumentRecipient.reason == REASON_ADDRESSEE, DocumentRecipient.user_id.in_(givers))
    )
    # Passing a letter on does not make it that person's letter; every other entry says that it is for them.
    concerns_somebody_else = exists().where(
        DocumentRecipient.file_id == letter.id,
        DocumentRecipient.reason != REASON_PASSED_ON,
        DocumentRecipient.user_id != reader_id,
        DocumentRecipient.user_id.notin_(givers),
    )
    part = aliased(FileRecord)
    is_stack = or_(
        exists().where(part.split_parent_id == letter.id),
        exists().where(DocumentSplitProposal.file_id == letter.id, DocumentSplitProposal.status.in_(_STACK_STATUSES)),
    )
    return select(letter.id).where(
        or_(owned, addressed),
        letter.tenant_id.in_(tenants),
        letter.is_private.is_(False),
        letter.assignment_pending.is_(False),
        func.coalesce(letter.protection_level, "") != "E",
        ~concerns_somebody_else,
        ~is_stack,
    )


def get_file_role(file_record: FileRecord, user_id: str | None, db: Session) -> str | None:
    """Return the effective role a user has on a ``FileRecord``.

    Roles (in descending order of privilege):

    ``"owner"``   — the user's ``owner_id`` matches ``file_record.owner_id``,
                    or multi-user mode is disabled (everyone is effectively an
                    owner in single-user mode).
    ``"editor"``  — the user has an explicit ``FileShare`` with role=editor.
    ``"viewer"``  — a non-private file in the user's Tribe, an explicit
                    viewer share of a non-private file in the same tenant, or
                    a letter covered by :func:`granted_file_ids`.
    ``None``      — no access.

    Args:
        file_record: The ``FileRecord`` to check.
        user_id: The stable identifier of the requesting user.
        db: An active SQLAlchemy session.

    Returns:
        One of ``"owner"``, ``"editor"``, ``"viewer"``, or ``None``.
    """
    if not settings.multi_user_enabled:
        # Single-user mode: full access for everyone
        return "owner"

    if user_id is None:
        return None

    tenant_membership = (
        db.query(TribeMembership.id)
        .filter(
            TribeMembership.user_id == user_id,
            TribeMembership.tenant_id == file_record.tenant_id,
        )
        .first()
    )
    if tenant_membership is None:
        return None

    tribe_membership = (
        db.query(TribeMembership.id)
        .filter(
            TribeMembership.user_id == user_id,
            TribeMembership.tenant_id == file_record.tenant_id,
            TribeMembership.tribe_id == file_record.tribe_id,
        )
        .first()
    )

    if tribe_membership is not None and file_record.owner_id == user_id:
        return "owner"

    # Privacy is an owner-only boundary and wins over named shares and
    # unclaimed-document discovery.
    if file_record.is_private:
        return None

    # Check for an explicit share
    share = (
        db.query(FileShare)
        .filter(FileShare.file_id == file_record.id, FileShare.shared_with_user_id == user_id)
        .first()
    )
    if share:
        return share.role

    # Match apply_owner_filter: even unclaimed documents require membership
    # in the exact Tribe unless explicitly shared above.
    if tribe_membership is not None:
        return FILE_SHARE_ROLE_VIEWER

    granted = select(FileRecord.id).where(FileRecord.id == file_record.id, FileRecord.id.in_(granted_file_ids(user_id)))
    if db.execute(granted).first() is not None:
        return FILE_SHARE_ROLE_VIEWER

    return None


def has_file_role(
    file_record: FileRecord,
    user_id: str | None,
    db: Session,
    minimum_role: str = FILE_SHARE_ROLE_VIEWER,
) -> bool:
    """Return ``True`` if the user's effective role meets the minimum required.

    Args:
        file_record: The document to check.
        user_id: Requesting user's stable identifier.
        db: Active SQLAlchemy session.
        minimum_role: The minimum role required (``"viewer"``, ``"editor"``,
            or ``"owner"``).

    Returns:
        ``True`` when the user's role rank is >= the minimum rank.
    """
    role = get_file_role(file_record, user_id, db)
    if role is None:
        return False
    return _ROLE_RANK.get(role, 0) >= _ROLE_RANK.get(minimum_role, 0)
