"""Which web interface a request gets: the classic one or the new one (#1748, #1749).

The new interface lives beside the classic one, under the same addresses. Whatever is unknown, missing or
broken resolves to the classic interface, so nobody gets stuck in the new one.
"""

import logging
import os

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


def resolve_interface(request: Request) -> str:
    """Return ``"next"`` or ``"classic"`` for *request*.

    Order: instance mode ``off``, the ``/classic`` cookie, ``?ui=classic`` for this one request, the account's
    choice from the session, the instance default. Any unknown value and any error gives ``"classic"``.
    """
    try:
        mode = interface_mode()
        if mode == MODE_OFF:
            return CLASSIC
        if request.cookies.get(RESCUE_COOKIE) == CLASSIC or request.query_params.get("ui") == CLASSIC:
            return CLASSIC
        # Read the scope: the handler for status 500 can run without a session.
        session = request.scope.get("session") or {}
        choice = session.get(SESSION_KEY)
        if choice is None and session.get("user") is not None:
            return CLASSIC  # the account's choice could not be read
        if choice:
            return NEXT if choice == NEXT else CLASSIC
        return NEXT if mode == MODE_DEFAULT_NEW else CLASSIC
    except Exception:  # noqa: BLE001 - the way to the classic interface must never fail
        logger.warning("Could not resolve the interface of a request; using the classic one")
        return CLASSIC
