"""Destinations that use someone else's cloud account (#1596).

A Tribe admin can set up a destination for a member with the admin's own credentials (for example a folder
``/Julia`` in the admin's Dropbox). ``UserIntegration.credentials_owner_id`` then names the admin. The member may
use the destination and change harmless options, but not where it writes or which credentials it uses: otherwise
the member could write into any folder of the admin's account. A Tribe admin of a Tribe both share may change it.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

# Config keys that decide where a destination writes or whom it reaches. Matched by word, so ``folder_prefix``,
# ``remote_path`` or ``endpoint_url`` count as well.
_LOCATION_WORDS = frozenset(
    {
        "account",
        "folder",
        "path",
        "prefix",
        "bucket",
        "root",
        "host",
        "url",
        "endpoint",
        "drive",
        "site",
        "container",
        "share",
        "library",
        "region",
        "server",
        "port",
        "username",
        "user",
        "email",
        "recipient",
        "recipients",
        "to",
        "address",
        "id",
        "database",
        "page",
        "source",
        "type",
    }
)


def is_location_key(key: str) -> bool:
    """Return whether a config key says where the destination writes or whom it reaches."""
    words = [w for w in re.split(r"[^a-z0-9]+", str(key).lower()) if w]
    return any(word in _LOCATION_WORDS for word in words)


def changed_location_keys(old: dict[str, Any] | None, new: dict[str, Any] | None) -> list[str]:
    """Return the location keys whose value differs between *old* and *new* config (added or removed count too)."""
    old, new = old or {}, new or {}
    keys = set(old) | set(new)
    return sorted(k for k in keys if is_location_key(k) and old.get(k) != new.get(k))


def shares_tribe_as_admin(db: Session, admin_id: str, member_id: str) -> bool:
    """Return whether *admin_id* is an admin of a Tribe that *member_id* also belongs to."""
    from app.models import TribeMembership

    admin_tribes = [
        row.tribe_id
        for row in db.query(TribeMembership.tribe_id)
        .filter(TribeMembership.user_id == admin_id, TribeMembership.role == "admin")
        .all()
    ]
    if not admin_tribes:
        return False
    return (
        db.query(TribeMembership.id)
        .filter(TribeMembership.user_id == member_id, TribeMembership.tribe_id.in_(admin_tribes))
        .first()
        is not None
    )


def is_borrowed_for(db: Session, integration: Any, caller_id: str | None) -> bool:
    """Return whether *caller_id* uses this integration with someone else's credentials and may not redirect it.

    The credentials' owner may change it, and so may a Tribe admin of a Tribe the caller and that owner share.
    """
    lender = getattr(integration, "credentials_owner_id", None)
    if not lender or lender == caller_id:
        return False
    if caller_id and shares_tribe_as_admin(db, caller_id, lender):
        return False
    return True


def lender_name(db: Session, integration: Any) -> str | None:
    """Return the display name of the person whose credentials the integration uses, if known."""
    from app.models import UserProfile

    lender = getattr(integration, "credentials_owner_id", None)
    if not lender:
        return None
    profile = db.query(UserProfile).filter(UserProfile.user_id == lender).first()
    return (profile.display_name or None) if profile else None
