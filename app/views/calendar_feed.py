"""Calendar subscription: the public feed (secret URL) and the account page (#1526)."""

import threading
import time
from collections import defaultdict, deque

from fastapi import Depends, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.utils.calendar_feed import build_ics, owner_for_token
from app.utils.feature_usage import record_use
from app.utils.features import require_feature
from app.utils.log_masking import install_access_log_filter
from app.views.base import APIRouter, require_login, templates

router = APIRouter()
install_access_log_filter()

# At most this many requests per client address and window.  Calendar apps poll a few times a day.
RATE_LIMIT = 60
RATE_WINDOW_SECONDS = 3600
_hits: dict[str, deque[float]] = defaultdict(deque)
_lock = threading.Lock()


def _limited(client: str, now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    with _lock:
        hits = _hits[client]
        while hits and hits[0] <= now - RATE_WINDOW_SECONDS:
            hits.popleft()
        if len(hits) >= RATE_LIMIT:
            return True
        hits.append(now)
        if len(_hits) > 10000:
            for key in [k for k, v in _hits.items() if not v][:5000]:
                _hits.pop(key, None)
    return False


@router.get("/calendar/{token}.ics", include_in_schema=False)
def calendar_feed(token: str, request: Request, db: Session = Depends(get_db)) -> Response:
    """Return the iCalendar feed.  Every failure is a bare 404 so nothing about the token leaks."""
    client = request.client.host if request.client else "unknown"
    if _limited(client):
        return Response(status_code=429, headers={"Retry-After": str(RATE_WINDOW_SECONDS)})
    owner = owner_for_token(db, token)
    if owner is None:
        return Response(status_code=404)
    record_use("calendar_feed")
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    body = build_ics(db, owner, base)
    return Response(
        content=body,
        media_type="text/calendar; charset=utf-8",
        headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/account/calendar", include_in_schema=False, dependencies=[Depends(require_feature("tax_and_deadlines"))])
@require_login
def calendar_page(request: Request) -> HTMLResponse:
    """Render the account page; state and actions come from ``/api/calendar-feed``."""
    return templates.TemplateResponse("account/calendar.html", {"request": request})
