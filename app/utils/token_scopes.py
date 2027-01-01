"""Scopes for API tokens (#1580).

A token with ``*`` may do everything its owner may do (all tokens created before scopes existed). Any other token
may only call the routes listed in :data:`ROUTE_SCOPES`, and only when it holds the scope named there: everything
not listed is refused (403). Session logins are never affected.
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import HTTPException, Request, status

ALL = "*"
#: Contents of especially sensitive documents (level D2) and of documents not classified yet (#1577).
READ_SENSITIVE = "read_sensitive"
#: Answer open questions for the token's owner, e.g. from a home-made channel (#1589).
QUESTIONS_ANSWER = "questions:answer"
QUESTIONS_WRITE = "questions:write"
#: Date, amount and payee of business payments that lack a receipt, nothing else of the bank lines (#1805).
PAYMENTS_READ = "payments:read"
SCOPES = (
    "read",
    "read_fulltext",
    READ_SENSITIVE,
    "tax:read",
    "tax:write",
    "profile:read",
    "profile:write",
    "profile:read_secrets",
    PAYMENTS_READ,
    QUESTIONS_WRITE,
    QUESTIONS_ANSWER,
    "upload",
    ALL,
)
#: Preset "Agent (read only)" offered when a token is created in the UI.
AGENT_READ_ONLY = ("read", "tax:read", "profile:read", "questions:write")
#: The app of a Tribe member without a login (#1626). Nobody can choose it when creating a token, so it is not in
#: SCOPES; see :data:`APP_ROUTES` for what it opens.
APP = "app"
#: A scan app or scanner that only brings documents (#1737). Created on the page "Scan apps", so not in SCOPES. It
#: opens :data:`SCAN_PATH` and nothing else, which is why it needs no lifetime.
SCAN = "scan"
#: The WebDAV inbox and the Paperless-compatible interface. Neither gives access to existing documents.
SCAN_PATH = re.compile(r"/(dav|paperless/api)(/.*)?", re.DOTALL)
#: Longest lifetime of a token with limited scopes.
MAX_SCOPED_DAYS = 365
#: Marker for routes every token may call (e.g. "which scopes do I have").
ANY_TOKEN = ""

_FILE = r"/api/files/\d+"
#: (methods, path pattern, scope). The first matching row wins. Paths are matched as full strings.
ROUTE_SCOPES: tuple[tuple[frozenset[str], re.Pattern[str], str], ...] = tuple(
    (frozenset(methods.split(",")), re.compile(pattern), scope)
    for methods, pattern, scope in (
        ("GET", r"/api/api-tokens/current", ANY_TOKEN),
        # read: lists, metadata, the PDF itself and search results
        ("GET", r"/api/files", "read"),
        ("GET", _FILE, "read"),
        ("GET", _FILE + r"/(download|preview|facts|duplicates|similar|embedding-status|split-proposal)", "read"),
        ("GET", _FILE + r"/pages/\d+/thumbnail", "read"),
        ("GET", r"/api/search", "read"),
        ("POST", r"/api/knowledge/search", "read"),
        ("GET", r"/api/facts", "read"),
        ("GET", r"/api/facts/\d+/payment", "read"),
        ("GET", r"/api/contracts", "read"),
        ("GET", r"/api/projects", "read"),
        ("GET", r"/api/projects/\d+/documents", "read"),
        ("GET", _FILE + r"/projects", "read"),
        # read_fulltext: the OCR text of a document
        ("GET", r"/api/knowledge/documents/\d+", "read_fulltext"),
        # tax
        ("GET", r"/api/tax-items", "tax:read"),
        ("GET", _FILE + r"/tax-items", "tax:read"),
        ("GET", r"/api/tax-folder", "tax:read"),
        ("POST", _FILE + r"/tax-items", "tax:write"),
        ("PATCH", r"/api/tax-items/\d+", "tax:write"),
        # payments without a receipt; the other lists and everything that changes something stay closed
        ("GET", r"/api/payments/\d{4}/missing", PAYMENTS_READ),
        # Everything that is missing, with titles of letters (browser extension, #1951). Payments are listed only for a
        # token that may read them.
        ("GET", r"/api/missing", "read"),
        # profile
        ("GET", r"/api/account/context", "profile:read"),
        ("GET", r"/api/financial-accounts", "profile:read"),
        # The month's account checklist, without documents or amounts (browser extension, #1631)
        ("GET", r"/api/receipt-months/\d{4}-\d{2}/statements", "profile:read"),
        ("PUT", r"/api/account/context", "profile:write"),
        # The guided setup (#1611); confirming the folders stays with the person
        ("GET", r"/api/onboarding/interview", "profile:read"),
        ("PUT", r"/api/onboarding/interview", "profile:write"),
        # questions to the user
        ("GET,POST", r"/api/agent-questions", "questions:write"),
        ("POST", r"/api/attention/items/\d+/answer", QUESTIONS_ANSWER),
        # upload
        ("POST", r"/api/ui-upload", "upload"),
        ("PUT", r"/api/receipt-months/\d{4}-\d{2}/accounts/\d+", "upload"),
        ("PUT", r"/api/missing/file", "upload"),
        ("POST", r"/api/uploads/(batches|files|preflight)", "upload"),
        ("GET", r"/api/uploads/(capacity|batches/[^/]+)", "upload"),
        ("POST", r"/api/automation/actions/upload", "upload"),
    )
)

#: Everything the app does with the member's own documents. Not listed, so refused: settings, profile, plan, tokens,
#: Tribe management, integrations and deleting the account.
APP_ROUTES: tuple[tuple[frozenset[str], re.Pattern[str]], ...] = tuple(
    (frozenset(methods.split(",")), re.compile(pattern))
    for methods, pattern in (
        ("GET", r"/api/mobile/whoami"),
        ("GET", r"/api/branding"),
        ("POST", r"/api/mobile/register-device"),
        ("DELETE", r"/api/mobile/devices/\d+"),
        ("GET", r"/api/onboarding/status"),
        ("POST", r"/api/onboarding/complete"),
        ("GET", r"/api/files"),
        ("GET", _FILE),
        ("GET", _FILE + r"/(download|preview)"),
        ("GET", _FILE + r"/pages/\d+/thumbnail"),
        ("GET", r"/api/search"),
        ("POST", r"/api/ui-upload"),
        ("POST", r"/api/uploads/(batches|files|preflight)"),
        ("GET", r"/api/uploads/(capacity|batches/[^/]+)"),
        ("GET", r"/api/attention/(summary|failed|delivery|items)"),
        ("POST", r"/api/attention/items/\d+/answer"),
        ("GET", r"/api/review-queue"),
        ("POST", r"/api/review-queue/\d+/resolve"),
        ("PATCH", _FILE + r"/metadata"),
        ("POST", _FILE + r"/(reprocess|unlock|redeliver)"),
        ("POST", r"/api/files/skip-delivery"),
    )
)


class TokenScopeDenied(HTTPException):
    """The API token lacks the scope this route needs (403)."""

    def __init__(self, required: str | None) -> None:
        self.required = required
        detail = (
            f"This API token lacks the scope '{required}'"
            if required
            else "This API token's scopes do not allow this request"
        )
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def parse_scopes(raw: Any) -> list[str]:
    """Return the stored scope list.

    A missing value means ``["*"]`` (tokens from before #1580).  A value that cannot be read fails closed: it
    yields an empty list, which allows nothing but ``GET /api/api-tokens/current``.
    """
    if raw is None or raw == "":
        return [ALL]
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if not isinstance(raw, list):
        return []
    return [s for s in raw if isinstance(s, str)]


def validate_scopes(scopes: list[str]) -> list[str]:
    """Return the scopes sorted and without duplicates; raise ValueError for unknown or empty lists."""
    cleaned = sorted({str(s).strip() for s in scopes if str(s).strip()})
    if not cleaned:
        raise ValueError("At least one scope is required")
    unknown = [s for s in cleaned if s not in SCOPES]
    if unknown:
        raise ValueError(f"Unknown scope: {', '.join(unknown)}")
    return [ALL] if ALL in cleaned else cleaned


def required_scope(method: str, path: str) -> str | None:
    """Return the scope a route needs, ``""`` when any token may call it, or ``None`` when it is not listed."""
    method = method.upper()
    if method == "HEAD":
        method = "GET"
    path = path.rstrip("/") or "/"
    for methods, pattern, scope in ROUTE_SCOPES:
        if method in methods and pattern.fullmatch(path):
            return scope
    return None


def _app_allows(method: str, path: str) -> bool:
    """Return whether the scope ``app`` opens *method* *path*."""
    method = "GET" if method.upper() == "HEAD" else method.upper()
    path = path.rstrip("/") or "/"
    return any(method in methods and pattern.fullmatch(path) for methods, pattern in APP_ROUTES)


def token_allows(scopes: list[str], method: str, path: str) -> bool:
    """Return whether a token with *scopes* may call *method* *path*."""
    if ALL in scopes or (APP in scopes and _app_allows(method, path)):
        return True
    if SCAN_PATH.fullmatch(path):
        return SCAN in scopes or "upload" in scopes
    needed = required_scope(method, path)
    if needed is None:
        return False
    return needed == ANY_TOKEN or needed in scopes


def check_request(scopes: list[str], request: Request) -> None:
    """Raise :class:`TokenScopeDenied` when the token may not make this request."""
    if not token_allows(scopes, request.method, request.url.path):
        raise TokenScopeDenied(required_scope(request.method, request.url.path))


def _has_bearer(request: Request) -> bool:
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict) or not scope.get("headers"):
        return False  # built by a background job, not by a client
    return request.headers.get("authorization", "").lower().startswith("bearer ")


def request_token_scopes(request: Request) -> list[str] | None:
    """Return the scopes of the API token behind this request, or ``None`` for a session login."""
    user = getattr(getattr(request, "state", None), "api_token_user", None)
    if user is None and _has_bearer(request):
        # Not every route resolves the token before it asks. Without this, such a route would treat an agent's
        # limited token like a person.
        from app.utils.user_scope import get_current_owner_id

        get_current_owner_id(request)
        user = getattr(getattr(request, "state", None), "api_token_user", None)
    if isinstance(user, dict) and "_api_token_scopes" in user:
        return list(user["_api_token_scopes"])
    return None


def is_limited_token(request: Request) -> bool:
    """Return whether the request comes from a token without ``*``."""
    scopes = request_token_scopes(request)
    return scopes is not None and ALL not in scopes
