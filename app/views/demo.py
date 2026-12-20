"""Public demo pages: start a throwaway account and replay sample stacks (#1534)."""

import logging

from fastapi import Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.utils import demo
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, templates

logger = logging.getLogger(__name__)
router = APIRouter()


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _demo_owner(request: Request) -> str | None:
    owner = get_current_owner_id(request)
    return owner if demo.is_demo_owner(owner) else None


@router.get("/demo", include_in_schema=False)
def demo_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Show the start button, or the sample stacks and the demo folder once a demo is running."""
    if not settings.demo_mode:
        return HTMLResponse(status_code=404, content="")
    owner = _demo_owner(request)
    stacks = []
    files: list[dict] = []
    if owner:
        stacks = [{"key": s["key"], "title": s["title"], "steps": s["steps"]} for s in demo.load_stacks().values()]
        files = demo.folder_view(db, owner)
    return templates.TemplateResponse(
        "demo.html",
        {"request": request, "running": owner is not None, "stacks": stacks, "files": files, "limited": False},
    )


@router.post("/demo/start", include_in_schema=False)
def demo_start(request: Request, db: Session = Depends(get_db)):
    """Create the throwaway account and sign the visitor in."""
    if not settings.demo_mode:
        return HTMLResponse(status_code=404, content="")
    if demo.start_limited(_client(request)):
        return templates.TemplateResponse(
            "demo.html",
            {"request": request, "running": False, "stacks": [], "files": [], "limited": True},
            status_code=429,
        )
    from app.utils.local_auth import build_session_user
    from app.utils.session_manager import create_session

    user = demo.start_demo(db, _client(request))
    session = create_session(
        db,
        user_id=str(user.email),
        ip_address=_client(request),
        user_agent=request.headers.get("user-agent"),
    )
    csrf = request.session.get("csrf_token")
    request.session.clear()
    if csrf:
        request.session["csrf_token"] = csrf
    request.session["user"] = build_session_user(user)
    request.session["_session_token"] = session.session_token
    return RedirectResponse(url="/demo", status_code=303)


@router.post("/demo/scan/{key}", include_in_schema=False)
def demo_scan(key: str, request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    """Replay one prepared stack: the finished documents appear in the demo folder."""
    if not settings.demo_mode:
        return JSONResponse(status_code=404, content={"detail": "Not found"})
    owner = _demo_owner(request)
    if not owner:
        return JSONResponse(status_code=403, content={"detail": "Start the demo first"})
    if key not in demo.load_stacks():
        return JSONResponse(status_code=404, content={"detail": "Unknown stack"})
    # A cap on documents per visitor keeps one visitor from filling the disk.
    existing = demo.folder_view(db, owner)
    if len(existing) >= 30:
        return JSONResponse(status_code=429, content={"detail": "Demo folder is full"})
    return JSONResponse({"files": demo.replay_stack(db, owner, key)})
