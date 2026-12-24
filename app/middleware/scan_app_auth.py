"""Sign-in of scan apps and scanners at ``/dav`` and ``/paperless`` (#1737).

These programs send their password with every request: as HTTP Basic, or as ``Token …`` like the apps for
Paperless-ngx. Everything behind this middleware knows only ``Bearer …`` (deletion fence, token scopes, rate limit), so
the header is rewritten here, once. Cookies are removed: a signed-in browser that another website makes send a request
to these addresses is nobody, which is why the CSRF check can leave them out.
"""

from __future__ import annotations

import base64
import binascii

from starlette.types import ASGIApp, Receive, Scope, Send

WEBDAV_ROOT = "/dav"
PAPERLESS_ROOT = "/paperless"


def is_scan_app_path(path: str) -> bool:
    """Return whether *path* belongs to the inboxes for scan apps and scanners."""
    return any(path == root or path.startswith(root + "/") for root in (WEBDAV_ROOT, PAPERLESS_ROOT))


def _as_bearer(value: bytes) -> bytes:
    """Return the ``Authorization`` value *value* as ``Bearer``; the user name of HTTP Basic does not matter."""
    kind, _, rest = value.partition(b" ")
    rest = rest.strip()
    if kind.lower() in (b"token", b"bearer"):
        return b"Bearer " + rest
    if kind.lower() == b"basic":
        try:
            password = base64.b64decode(rest, validate=True).partition(b":")[2]
        except (binascii.Error, ValueError):
            return value
        return b"Bearer " + password.strip()
    return value


class ScanAppAuthMiddleware:
    """Pure ASGI middleware; it must sit outside the session middleware, which reads the cookie."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and is_scan_app_path(scope["path"]):
            scope = dict(scope)
            scope["headers"] = [
                (name, _as_bearer(value) if name == b"authorization" else value)
                for name, value in scope["headers"]
                if name != b"cookie"
            ]
            if scope["path"].startswith(PAPERLESS_ROOT + "/"):
                # Paperless-ngx addresses end with a slash. Some apps leave it out and do not follow a redirect.
                scope["path"] = scope["path"].rstrip("/")
        await self.app(scope, receive, send)
