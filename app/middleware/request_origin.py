"""Keeps the current request at hand, and marks browsers that have signed in before with a random cookie.

Security events are written deep inside the code (a setting is saved, an administrator is created), where no request
is passed along. :data:`current_request` tells them who did it and from where.
"""

from __future__ import annotations

from contextvars import ContextVar

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

current_request: ContextVar[Request | None] = ContextVar("docuelevate_current_request", default=None)

DEVICE_COOKIE = "known_device"
NEW_DEVICE_KEY = "docuelevate.new_device"
"""Scope key under which a sign-in leaves the value of the cookie to hand out."""
_MAX_AGE = 400 * 86400  # browsers keep no cookie longer


class RequestOriginMiddleware:
    """Set :data:`current_request` and add the device cookie to the answer of a sign-in."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap *app*."""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle one request."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Filled by the sign-in; a dict, because inner layers may work on a copy of the scope.
        marks: dict[str, str] = {}
        scope[NEW_DEVICE_KEY] = marks

        async def send_with_cookie(message: Message) -> None:
            if message["type"] == "http.response.start" and "value" in marks:
                secure = "; Secure" if scope.get("scheme") == "https" else ""
                MutableHeaders(scope=message).append(
                    "set-cookie",
                    f"{DEVICE_COOKIE}={marks['value']}; Path=/; Max-Age={_MAX_AGE}; HttpOnly; SameSite=Lax{secure}",
                )
            await send(message)

        token = current_request.set(Request(scope))
        try:
            await self.app(scope, receive, send_with_cookie)
        finally:
            current_request.reset(token)
