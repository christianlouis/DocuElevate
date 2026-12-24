"""Connections of scan apps and scanners (#1737): upload-only passwords for ``/dav`` and ``/paperless``.

A password is an API token with the scope ``scan``. It opens the two inboxes and nothing else, so a lost phone or a
scanner in the hallway cannot read a single document.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.database import get_db
from app.models import ApiToken, DocumentIntake
from app.utils.token_scopes import SCAN, parse_scopes, token_allows
from app.utils.user_scope import get_current_owner_id

#: Active connections one person can have.
MAX_CONNECTIONS = 20
#: How long an app can see what it has sent.
RECENT = timedelta(hours=24)
MAX_RECENT = 200


@dataclass(frozen=True)
class ScanCaller:
    """The program behind a request.

    Attributes:
        principal_id: Who sends the document, for the intake ledger.
        owner_id: Owner of new documents; ``None`` on a single-user installation.
        token_id: The connection, or ``None`` while sign-in is switched off.
    """

    principal_id: str
    owner_id: str | None
    token_id: int | None

    def source(self, kind: str) -> str:
        """Return the ledger source, which keeps the uploads of two connections apart."""
        return f"{kind}:{self.token_id or 0}"


def require_enabled() -> None:
    """Raise 404 while the operator has switched the inboxes for scan apps off."""
    if not settings.scan_app_intake_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")


def scan_caller(request: Request) -> ScanCaller:
    """Return who sends this request. Only a token counts, never a browser session.

    Raises:
        HTTPException: 404 while switched off, 401 without a valid token, 403 when the token may not upload.
    """
    require_enabled()
    if not settings.auth_enabled:
        return ScanCaller("single-user", None, None)
    owner = get_current_owner_id(request)
    token = getattr(request.state, "api_token_user", None)
    if not owner or not isinstance(token, dict) or "_api_token_id" not in token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token.")
    return ScanCaller(owner, owner if settings.multi_user_enabled else None, int(token["_api_token_id"]))


Caller = Annotated[ScanCaller, Depends(scan_caller)]
DbSession = Annotated[Session, Depends(get_db)]


def recent_uploads(db: Session, caller: ScanCaller, kind: str) -> Query[DocumentIntake]:
    """Return what this connection sent as *kind* in the last 24 hours, newest first."""
    return (
        db.query(DocumentIntake)
        .filter(
            DocumentIntake.principal_id == caller.principal_id,
            DocumentIntake.source == caller.source(kind),
            DocumentIntake.state == "queued",
            DocumentIntake.created_at >= datetime.now(timezone.utc) - RECENT,
        )
        .order_by(DocumentIntake.id.desc())
    )


def connections(db: Session, owner_id: str) -> list[ApiToken]:
    """Return the active scan app connections of *owner_id*, oldest first."""
    rows = (
        db.query(ApiToken)
        .filter(ApiToken.owner_id == owner_id, ApiToken.is_active.is_(True), ApiToken.scopes == json.dumps([SCAN]))
        .order_by(ApiToken.id)
    )
    return rows.all()


def create_connection(db: Session, owner_id: str, name: str) -> tuple[ApiToken, str]:
    """Create a connection and return it with its password, which is stored only as a hash."""
    from app.api.api_tokens import generate_api_token, hash_token

    password = generate_api_token()
    row = ApiToken(
        owner_id=owner_id,
        name=name,
        token_hash=hash_token(password),
        token_prefix=password[:12],
        scopes=json.dumps([SCAN]),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, password


def remove_connection(db: Session, owner_id: str, connection_id: int) -> bool:
    """Switch a connection of *owner_id* off at once. Return ``False`` when there is none with this id."""
    row = next((one for one in connections(db, owner_id) if one.id == connection_id), None)
    if row is None:
        return False
    row.is_active = False
    row.revoked_at = datetime.now(timezone.utc)
    db.commit()
    return True


def password_opens_inbox(db: Session, password: str) -> bool:
    """Return whether *password* may upload at ``/paperless`` right now."""
    from app.api.api_tokens import hash_token

    row = db.query(ApiToken).filter(ApiToken.token_hash == hash_token(password), ApiToken.is_active.is_(True)).first()
    if row is None:
        return False
    expires = row.expires_at
    if expires is not None:
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires < datetime.now(timezone.utc):
            return False
    return token_allows(parse_scopes(row.scopes), "POST", "/paperless/api/documents/post_document")
