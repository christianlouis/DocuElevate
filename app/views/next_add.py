"""Page for new post in the new interface: drop files, take a photo or learn how a scan gets here (#1754).

The upload itself is the classic one: the page loads the same upload queue and gives it its own place to draw in.
"""

from typing import Any

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.models import UserImapAccount
from app.services import inbound_addresses
from app.utils.tribe_people import tribe_people
from app.utils.user_scope import get_current_owner_id
from app.views.base import render_next_page
from app.views.scanner_setup import SCANNER_GUIDE_PATH
from app.views.start_tasks import SEPARATOR_SHEETS_PATH

MAILBOXES_PATH = "/imap-accounts"
ADDRESSES_PATH = "/account/mail-address"


def own_addresses(db: Session, owner_id: str | None) -> list[str]:
    """Return the DocuElevate addresses of this user and of the Tribes they administer (#1557)."""
    if not owner_id or not inbound_addresses.available():
        return []
    return [inbound_addresses.full_address(str(one.local_part)) for one in inbound_addresses.manageable(db, owner_id)]


def intake_addresses(db: Session, owner_id: str | None) -> list[str]:
    """Return the mail addresses that bring documents to this user: the mailboxes DocuElevate checks for them."""
    if not owner_id:
        return []
    rows = (
        db.query(UserImapAccount.username)
        .filter(UserImapAccount.owner_id == owner_id, UserImapAccount.is_active.is_(True))
        .order_by(UserImapAccount.id)
    )
    # Some mail servers sign in with a plain user name. Nobody can send a letter to that.
    return [row.username for row in rows if "@" in row.username]


def _context(db: Session, request: Request) -> dict[str, Any]:
    owner_id = get_current_owner_id(request)
    own = own_addresses(db, owner_id)
    return {
        "me": tribe_people(db, owner_id)[0],
        "addresses": own + [address for address in intake_addresses(db, owner_id) if address not in own],
        "scanner_path": SCANNER_GUIDE_PATH,
        "mail_setup_path": ADDRESSES_PATH if inbound_addresses.available() else MAILBOXES_PATH,
        "sheets_path": SEPARATOR_SHEETS_PATH,
    }


def next_add_page(request: Request, db: Session) -> Response | None:
    """Return the new page, or ``None`` when this request gets the classic one.

    The first document of the guided setup stays classic: that page follows the document until it is ready.
    """
    if "onboarding" in request.query_params:
        return None
    return render_next_page(request, "add.html", lambda: _context(db, request), db)
