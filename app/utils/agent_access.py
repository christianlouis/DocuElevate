"""Protection levels (#1577) for requests made with a limited API token, i.e. by agents and scripts.

Session logins and tokens with every permission (``*``) act as the person and are not restricted.  A limited token
never sees a document of level E (:func:`app.utils.user_scope.apply_owner_filter` leaves it out) and gets header
data only for D2 and for documents not classified yet, unless it holds the scope ``read_sensitive``.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request

from app.utils.protection import CONTENT_LIMIT, LEVEL_E, SENSITIVE_LIMIT, content_allowed, effective_level
from app.utils.token_scopes import ALL, READ_SENSITIVE, is_limited_token, request_token_scopes

#: Values of a fact that repeat what the document says.
_FACT_CONTENT = ("label", "evidence", "payee", "payment_reference", "iban")


def token_withholds_content(request: Request, record: Any) -> bool:
    """Return whether the token behind *request* may not see the contents of *record*."""
    scopes = request_token_scopes(request)
    if scopes is None or ALL in scopes:
        return False
    return not content_allowed(record, SENSITIVE_LIMIT if READ_SENSITIVE in scopes else CONTENT_LIMIT)


def require_content(request: Request, record: Any) -> None:
    """Refuse when the token behind *request* may only see header data (403) or nothing (404) of *record*."""
    if is_limited_token(request) and effective_level(record) == LEVEL_E:
        raise HTTPException(status_code=404, detail="File not found")
    if token_withholds_content(request, record):
        raise HTTPException(
            status_code=403,
            detail=f"This document's protection level needs the token scope '{READ_SENSITIVE}'",
        )


def tax_item_for_token(request: Request, record: Any, item: dict[str, Any]) -> dict[str, Any]:
    """Return a tax entry without its free text, which can repeat the document, when the token may not see that."""
    if not token_withholds_content(request, record):
        return item
    return {key: None if key in ("note", "reason") else value for key, value in item.items()}


def fact_for_token(request: Request, record: Any, fact: dict[str, Any]) -> dict[str, Any]:
    """Return *fact* without the values that repeat the document's contents when the token may not see them."""
    if not token_withholds_content(request, record):
        return fact
    return {key: None if key in _FACT_CONTENT else value for key, value in fact.items()}
