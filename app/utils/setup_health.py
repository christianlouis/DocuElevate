"""Health of a person's sources and destinations for the setup overview (#1412).

Each count says how many are set up and how many need attention (switched on but paused or failing), so the
setup overview can point at the one page that fixes them. Only the person's own integrations are counted.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.models import UserImapAccount, UserIntegration

#: Card key on the setup overview -> where its "fix it" link goes.
FIX_LINKS: dict[str, str] = {
    "sources": "/integrations#sources",
    "destinations": "/integrations#destinations",
    "imap": "/imap-accounts",
}


def _needs_attention(active: bool, paused: Any, last_error: Any) -> bool:
    return bool(active) and (paused is not None or bool(last_error))


def setup_health(db: Session, owner_id: str | None) -> dict[str, dict[str, Any]]:
    """Return ``{card key: {"count", "attention", "href"}}`` for sources, destinations and mailboxes."""
    result = {key: {"count": 0, "attention": 0, "href": href} for key, href in FIX_LINKS.items()}
    if not owner_id:
        return result
    rows = (
        db.query(
            UserIntegration.direction,
            UserIntegration.is_active,
            UserIntegration.paused_at,
            UserIntegration.last_error,
        )
        .filter(UserIntegration.owner_id == owner_id)
        .all()
    )
    for direction, active, paused, last_error in rows:
        key = "sources" if str(getattr(direction, "value", direction)).upper() == "SOURCE" else "destinations"
        result[key]["count"] += 1
        result[key]["attention"] += int(_needs_attention(active, paused, last_error))
    boxes = (
        db.query(UserImapAccount.is_active, UserImapAccount.last_error)
        .filter(UserImapAccount.owner_id == owner_id)
        .all()
    )
    for active, last_error in boxes:
        result["imap"]["count"] += 1
        result["imap"]["attention"] += int(_needs_attention(active, None, last_error))
    return result
