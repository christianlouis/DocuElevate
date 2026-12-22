"""Scanner setup guide: pick the way in, get the address, send a test scan."""

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import TribeMembership, UserImapAccount
from app.utils.scanner_guide import (
    EMAIL_SETTINGS,
    POLL_INTERVAL_SECONDS,
    POSTMARK_MAIL_LIMIT_MB,
    TEST_TIMEOUT_SECONDS,
    VENDORS,
    WAYS,
    load_recommendations,
)
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, require_login, templates

router = APIRouter()

SCANNER_GUIDE_PATH = "/setup/scanner"


def _mailboxes_and_tribe_admin(db: Session, owner_id: str | None) -> tuple[list[str], bool]:
    """Return the owner's mailbox addresses (the intake addresses that exist) and whether they administer a Tribe."""
    if not owner_id:
        return [], False
    mailboxes = [
        row.username
        for row in db.query(UserImapAccount.username)
        .filter(UserImapAccount.owner_id == owner_id)
        .order_by(UserImapAccount.id)
        .all()
    ]
    tribe_admin = (
        db.query(TribeMembership.id)
        .filter(TribeMembership.user_id == owner_id, TribeMembership.role == "admin")
        .first()
        is not None
    )
    return mailboxes, tribe_admin


@router.get(SCANNER_GUIDE_PATH, include_in_schema=False)
@require_login
def scanner_setup_page(request: Request, db: Session = Depends(get_db)):
    """Render the guide. The address is the mailbox DocuElevate already checks; no second mechanism exists."""
    mailboxes, tribe_admin = _mailboxes_and_tribe_admin(db, get_current_owner_id(request))
    return templates.TemplateResponse(
        "setup/scanner.html",
        {
            "request": request,
            "onboarding_mode": "onboarding" in request.query_params,
            "ways": WAYS,
            "email_settings": EMAIL_SETTINGS,
            "vendors": VENDORS,
            "mailboxes": mailboxes,
            "tribe_admin": tribe_admin,
            "max_upload_mb": max(1, settings.max_upload_size // (1024 * 1024)),
            "poll_seconds": POLL_INTERVAL_SECONDS,
            "timeout_seconds": TEST_TIMEOUT_SECONDS,
            "recommendations": load_recommendations(),
            "postmark_limit_mb": POSTMARK_MAIL_LIMIT_MB,
        },
    )
