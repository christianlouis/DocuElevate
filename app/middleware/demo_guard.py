"""Refuse every change by a demo visitor (#1534).

The guard is default-deny: a demo visitor may read, use the ``/demo`` pages and log out.  Everything else that is not
a plain read is answered with 403 before it reaches a route, so a route that is added later is protected too.
"""

from starlette.responses import JSONResponse

from app.utils.demo import is_demo_user

_READ = {"GET", "HEAD", "OPTIONS"}
_ALLOWED_PREFIXES = ("/demo/",)
# Reads that would open a connection to a provider or hand out a credential.
_DENIED_READ_PREFIXES = ("/dropbox", "/google-drive", "/onedrive", "/box-", "/api/qr-auth", "/api/webhooks")


def _denied(method: str, path: str) -> bool:
    path = path.rstrip("/") or "/"
    if path == "/logout" or any(path.startswith(p) for p in _ALLOWED_PREFIXES):
        return False
    if method not in _READ:
        return True
    return any(path.startswith(p) for p in _DENIED_READ_PREFIXES)


class DemoGuardMiddleware:
    """Pure ASGI middleware; it must sit inside the session middleware so it can see the visitor."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and is_demo_user(scope.get("session", {}).get("user")):
            if _denied(scope["method"], scope["path"]):
                response = JSONResponse({"detail": "Not available in the demo"}, status_code=403)
                return await response(scope, receive, send)
        return await self.app(scope, receive, send)
