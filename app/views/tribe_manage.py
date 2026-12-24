"""Management page for a shared Tribe (family or team), for its admins (#1431).

The instance admin works under ``/admin``. Whoever runs a family or a team gets
this page instead: members and roles, invitations, the AI default, the AI rule
for shared sources and the Tribe's AI key. Each Tribe admin only sees Tribes
they administer, so separation between Tribes holds here as everywhere else.
"""

import logging

from fastapi import Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.api.tribes import ROUTING_ROLES
from app.models import Tribe, TribeMembership
from app.utils.tribe_colors import TRIBE_COLORS
from app.utils.tribe_scope import personal_tribe_id
from app.utils.tribe_subscriptions import get_subscription, tribe_billing_enabled
from app.utils.tribe_usage import documents_this_month
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, require_login, settings, templates

logger = logging.getLogger(__name__)
router = APIRouter()

# Address of the management area; one place so a later rename only touches this line.
TRIBE_MANAGE_PATH = "/tribe"


def managed_tribes(db: Session, owner_id: str) -> list[dict]:
    """Return the shared Tribes *owner_id* administers (personal Tribes are left out)."""
    return [{"id": t["id"], "name": t["name"]} for t in _tribes_with_role(db, owner_id, ("admin",))]


def routed_tribes(db: Session, owner_id: str) -> list[dict]:
    """Return the shared Tribes whose post *owner_id* may distribute, as admin or routing manager (#1146)."""
    return _tribes_with_role(db, owner_id, ROUTING_ROLES)


def _tribes_with_role(db: Session, owner_id: str, roles: tuple[str, ...]) -> list[dict]:
    rows = (
        db.query(TribeMembership, Tribe)
        .join(Tribe, Tribe.id == TribeMembership.tribe_id)
        .filter(TribeMembership.user_id == owner_id, TribeMembership.role.in_(roles))
        .order_by(Tribe.name.asc())
        .all()
    )
    return [
        {"id": tribe.id, "name": tribe.name, "is_admin": membership.role == "admin"}
        for membership, tribe in rows
        if tribe.id != personal_tribe_id(owner_id, tribe.tenant_id)
    ]


def _document_limit(db: Session, tribe_id: str) -> int:
    """Return the fair-use number of the Tribe's plan, or 0 when it has no plan."""
    from app.utils.subscription import get_tier

    subscription = get_subscription(db, tribe_id) if tribe_billing_enabled() else None
    return int(get_tier(str(subscription.plan_id), db).get("monthly_upload_limit") or 0) if subscription else 0


@router.get(TRIBE_MANAGE_PATH)
@require_login
async def tribe_manage_home(request: Request, db: Session = Depends(get_db)):
    """Open the only managed Tribe directly, or list them.

    Somebody who only distributes post always gets the list, with the pages open to them.
    """
    owner_id = get_current_owner_id(request)
    tribes = routed_tribes(db, owner_id) if owner_id else []
    if len(tribes) == 1 and tribes[0]["is_admin"]:
        return RedirectResponse(url=f"{TRIBE_MANAGE_PATH}/{tribes[0]['id']}", status_code=302)
    return templates.TemplateResponse(
        "tribe/index.html",
        {"request": request, "app_version": settings.version, "tribes": tribes, "base_path": TRIBE_MANAGE_PATH},
    )


@router.get(TRIBE_MANAGE_PATH + "/{tribe_id}")
@require_login
async def tribe_manage_page(request: Request, tribe_id: str, db: Session = Depends(get_db)):
    """Management page of one Tribe; only its admins get it, everyone else goes back to the list."""
    owner_id = get_current_owner_id(request)
    tribes = managed_tribes(db, owner_id) if owner_id else []
    current = next((t for t in tribes if t["id"] == tribe_id), None)
    if current is None:
        logger.info("Refused Tribe management page for a non-admin")
        return RedirectResponse(url=TRIBE_MANAGE_PATH, status_code=302)
    return templates.TemplateResponse(
        "tribe/manage.html",
        {
            "request": request,
            "app_version": settings.version,
            "tribe": current,
            "tribes": tribes,
            "tribe_colors": list(TRIBE_COLORS),
            "base_path": TRIBE_MANAGE_PATH,
            "byok_enabled": bool(getattr(settings, "ai_byok_enabled", False)),
            "documents_this_month": documents_this_month(db, tribe_id),
            "document_limit": _document_limit(db, tribe_id),
        },
    )


def _routing_page(request: Request, tribe_id: str, db: Session, template: str):
    """Render a page for those who may distribute the Tribe's post; everyone else goes back to the list."""
    owner_id = get_current_owner_id(request)
    tribes = routed_tribes(db, owner_id) if owner_id else []
    current = next((t for t in tribes if t["id"] == tribe_id), None)
    if current is None:
        return RedirectResponse(url=TRIBE_MANAGE_PATH, status_code=302)
    return templates.TemplateResponse(
        template,
        {
            "request": request,
            "app_version": settings.version,
            "tribe": current,
            "base_path": TRIBE_MANAGE_PATH,
            "back_path": f"{TRIBE_MANAGE_PATH}/{current['id']}" if current["is_admin"] else TRIBE_MANAGE_PATH,
        },
    )


@router.get(TRIBE_MANAGE_PATH + "/{tribe_id}/carveout")
@require_login
async def tribe_carveout_page(request: Request, tribe_id: str, db: Session = Depends(get_db)):
    """Recipient profiles (admins and routing managers) and the carve-out (admins only), #1143, #1145."""
    return _routing_page(request, tribe_id, db, "tribe/carveout.html")


@router.get(TRIBE_MANAGE_PATH + "/{tribe_id}/inbox")
@require_login
async def tribe_inbox_page(request: Request, tribe_id: str, db: Session = Depends(get_db)):
    """Documents of the Tribe's shared sources that wait for an assignment."""
    return _routing_page(request, tribe_id, db, "tribe/inbox.html")


@router.get(TRIBE_MANAGE_PATH + "/{tribe_id}/history")
@require_login
async def tribe_history_page(request: Request, tribe_id: str, db: Session = Depends(get_db)):
    """What was changed or decided about the Tribe's shared post, with undo (#1146)."""
    return _routing_page(request, tribe_id, db, "tribe/history.html")
