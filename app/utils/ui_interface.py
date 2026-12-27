"""Which web interface a request gets: the classic one or the new one (#1748, #1749).

The new interface lives beside the classic one, under the same addresses. Whatever is unknown, missing or
broken resolves to the classic interface, so nobody gets stuck in the new one.
"""

import logging
import os
from urllib.parse import urlencode

from starlette.requests import Request

from app.config import settings

logger = logging.getLogger(__name__)

CLASSIC = "classic"
NEXT = "next"
INTERFACES: tuple[str, ...] = (CLASSIC, NEXT)

MODE_OFF = "off"
MODE_OPTIONAL = "optional"
MODE_DEFAULT_NEW = "default_new"
INTERFACE_MODES: tuple[str, ...] = (MODE_OFF, MODE_OPTIONAL, MODE_DEFAULT_NEW)

SESSION_KEY = "ui_interface"
"""Session entry with the account's choice; an empty string means "follow the instance"."""

RESCUE_COOKIE = "ui_interface"
"""Set by ``/classic``: this browser stays in the classic interface until the cookie ends."""

RESCUE_COOKIE_SECONDS = 30 * 24 * 60 * 60

_LINK_CHOICE = "ui_link_choice"
"""Entry in the request's state: the choice of the account that a link belongs to."""


_NEW_ONLY = "ui_new_only"
"""Entry in the request's state: this page exists in the new interface only."""


def interface_mode() -> str:
    """Return the instance-wide mode; unknown values count as ``off``.

    Settings saved in the database normally win over the environment. For this switch ``off`` in the environment
    wins, so an operator can turn the new interface off when the settings page is unreachable.
    """
    if os.environ.get("UI_INTERFACE_MODE", "").strip().lower() == MODE_OFF:
        return MODE_OFF
    mode = str(getattr(settings, "ui_interface_mode", MODE_OFF) or "").strip().lower()
    return mode if mode in INTERFACE_MODES else MODE_OFF


def account_interface(choice: str | None) -> str:
    """Return the interface of an account with *choice* saved in its profile, without a browser or session.

    For the iPhone app, which has neither the ``/classic`` cookie nor ``?ui=classic``.
    """
    mode = interface_mode()
    if mode == MODE_OFF:
        return CLASSIC
    if choice:
        return NEXT if choice == NEXT else CLASSIC
    return NEXT if mode == MODE_DEFAULT_NEW else CLASSIC


def follow_link_choice(request: Request, choice: str | None) -> None:
    """Show this one page like the account behind a link sees the app (#1863).

    Visitors have no choice of their own. For somebody who is signed in, their own choice still counts.
    """
    setattr(request.state, _LINK_CHOICE, str(choice or ""))


def show_new_page(request: Request) -> None:
    """Show this one page in the new interface, whatever the account chose, because it has no classic version.

    The instance mode ``off``, ``/classic`` and ``?ui=classic`` still win.
    """
    setattr(request.state, _NEW_ONLY, True)


def resolve_interface(request: Request) -> str:
    """Return ``"next"`` or ``"classic"`` for *request*.

    Order: instance mode ``off``, the ``/classic`` cookie, ``?ui=classic`` for this one request, a page that has no
    classic version, the account's choice from the session, for visitors the choice of the account behind the link, the instance default. Any
    unknown value and any error gives ``"classic"``.
    """
    try:
        mode = interface_mode()
        if mode == MODE_OFF:
            return CLASSIC
        if request.cookies.get(RESCUE_COOKIE) == CLASSIC or request.query_params.get("ui") == CLASSIC:
            return CLASSIC
        if (request.scope.get("state") or {}).get(_NEW_ONLY):
            return NEXT
        # Read the scope: the handler for status 500 can run without a session.
        session = request.scope.get("session") or {}
        choice = session.get(SESSION_KEY)
        if choice is None and session.get("user") is not None:
            return CLASSIC  # the account's choice could not be read
        if not choice and session.get("user") is None:
            choice = (request.scope.get("state") or {}).get(_LINK_CHOICE)
        if choice:
            return NEXT if choice == NEXT else CLASSIC
        return NEXT if mode == MODE_DEFAULT_NEW else CLASSIC
    except Exception:  # noqa: BLE001 - the way to the classic interface must never fail
        logger.warning("Could not resolve the interface of a request; using the classic one")
        return CLASSIC


def way_to_new(request: Request) -> dict[str, str] | None:
    """Return how the button "To the new interface" on a classic page works, or ``None`` when it must not appear.

    ``link`` is set when only this one address asked for the classic page (``?ui=classic``): the same page without
    that. It has no path, so it can never lead to another host. Otherwise the button sends ``POST /interface/new``.
    """
    try:
        mode = interface_mode()
        if mode == MODE_OFF or resolve_interface(request) == NEXT:
            return None
        session = request.scope.get("session") or {}
        choice = session.get(SESSION_KEY)
        signed_in = session.get("user") is not None
        if not signed_in and mode != MODE_DEFAULT_NEW:
            return None  # visitors follow the instance, there is nothing to switch
        chosen_new = choice == NEXT or (not choice and mode == MODE_DEFAULT_NEW)
        if chosen_new and request.query_params.get("ui") == CLASSIC and request.cookies.get(RESCUE_COOKIE) != CLASSIC:
            rest = [(key, value) for key, value in request.query_params.multi_items() if key != "ui"]
            return {"link": "?" + urlencode(rest)}
        return {"link": ""}
    except Exception:  # noqa: BLE001 - a missing button must never break the classic page
        logger.warning("Could not offer the way to the new interface")
        return None
