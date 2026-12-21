"""Setup hub: one page that links to every one-time setup page of a user."""

from fastapi import Depends, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from app.utils.setup_health import setup_health
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, require_login, templates
from app.views.main_nav import SETUP_HOME_PATH

router = APIRouter()


@router.get(SETUP_HOME_PATH, include_in_schema=False)
@require_login
async def setup_hub(request: Request, db: Session = Depends(get_db)):
    """Render the setup hub; the cards come from ``app/views/main_nav.py``, their health from the database."""
    health = await run_in_threadpool(setup_health, db, get_current_owner_id(request))
    return templates.TemplateResponse("setup_hub.html", {"request": request, "setup_health": health})
