"""Single source of truth for the main navigation and the setup hub.

The header in ``frontend/templates/base.html`` renders its desktop and its
mobile menu from :func:`build_main_nav`, and the account menu from
:func:`build_account_nav`.  The setup hub (``frontend/templates/setup_hub.html``)
renders its cards from :func:`build_setup_nav`.  A new page therefore needs one
entry here instead of hand-edited copies in several places.

Translation keys:

* main menu entry: ``nav.<key>``
* account menu entry: ``nav.<key>``
* setup group: ``setup_hub.group.<key>``
* setup page: ``setup_hub.nav.<key>`` (label) and ``setup_hub.desc.<key>`` (one line)
"""

from collections.abc import Callable
from dataclasses import dataclass

from jinja2 import Environment

from app.config import settings
from app.utils.features import (
    archive_questions_enabled,
    feature_availability,
    feature_enabled,
    feature_switch,
    home_mode,
    legal_pages_enabled,
)
from app.utils.ui_interface import MODE_OFF, interface_mode
from app.views.account_nav import ACCOUNT_HOME_PATH, billing_configured

# ``GET /setup`` is the first-run configuration wizard (app/views/wizard.py), so the hub lives below it.
SETUP_HOME_PATH = "/setup/overview"
UPLOAD_PATH = "/upload"
ADMIN_HOME_PATH = "/admin"


@dataclass(frozen=True)
class NavItem:
    """One navigation entry.

    Attributes:
        key: Stable identifier and suffix of the translation key.
        path: URL of the page.
        icon: Font Awesome classes for the icon.
        enabled: Optional switch; the entry is hidden while it returns ``False``.
        exact: ``True`` when only the page itself, not pages below it, marks the entry as current.
    """

    key: str
    path: str
    icon: str
    enabled: Callable[[], bool] | None = None
    exact: bool = False


@dataclass(frozen=True)
class SetupGroup:
    """A titled group of setup pages (translation key ``setup_hub.group.<key>``)."""

    key: str
    items: tuple[NavItem, ...]


# Main menu of the signed-in app.
MAIN_NAV: tuple[NavItem, ...] = (
    NavItem("start", "/", "fas fa-home", exact=True),
    NavItem("documents", "/files", "fas fa-folder-open"),
    NavItem("setup", SETUP_HOME_PATH, "fas fa-sliders"),
)

# Main menu of the new interface (#1750). ``icon`` is a name in ``next/_ui.html``. "Add post" has its own button in
# the header; the menu shows it on phones only.
NEXT_NAV: tuple[NavItem, ...] = (
    NavItem("post", "/", "post", exact=True),
    NavItem("find", "/files", "find"),
    NavItem("tribe", "/account/tribes", "people"),
    NavItem("add", UPLOAD_PATH, "plus"),
)

# The same for visitors who are not signed in.
NEXT_PUBLIC_NAV: tuple[NavItem, ...] = (
    NavItem("pricing", "/pricing", "receipt", enabled=lambda: not home_mode()),
    NavItem("about", "/about", "page"),
    NavItem("help", "/help", "help"),
)

NEXT_POST_PATHS = ("/files/splits", "/attention")

# Menu for visitors of a multi-user installation who are not signed in.
PUBLIC_NAV: tuple[NavItem, ...] = (
    NavItem("pricing", "/pricing", "fas fa-tag", enabled=lambda: not home_mode()),
    NavItem("about", "/about", "fas fa-info-circle"),
)

# Account menu: personal settings live in the account area (app/views/account_nav.py);
# everything else a user configures is listed on the setup hub.
ACCOUNT_NAV: tuple[NavItem, ...] = (
    # Its pages use the new interface, so there are none while that is switched off.
    NavItem("matters", "/matters", "fas fa-layer-group", enabled=lambda: interface_mode() != MODE_OFF),
    NavItem("letters", "/reply-drafts", "fas fa-pen", enabled=lambda: interface_mode() != MODE_OFF),
    NavItem("account", ACCOUNT_HOME_PATH, "fas fa-user-circle"),
    NavItem("sign_out", "/logout", "fas fa-sign-out-alt"),
)

# One-time setup pages, grouped by the question they answer.  Some cards lead into
# the account area (``/account/...``); those pages belong to the account, not to "Setup".
SETUP_NAV: tuple[SetupGroup, ...] = (
    SetupGroup(
        "sources",
        (
            # The answers belong to an account, so there is none without authentication (#1607).
            NavItem("guided", "/setup/guided", "fas fa-route", enabled=lambda: settings.auth_enabled),
            NavItem("sources", "/integrations", "fas fa-plug"),
            NavItem("imap", "/imap-accounts", "fas fa-envelope-open-text"),
            NavItem("scanner", "/setup/scanner", "fas fa-print"),
            NavItem("paperless_import", "/setup/paperless-import", "fas fa-file-import"),
            NavItem("devices", "/account/devices", "fas fa-mobile-alt"),
            NavItem("api_tokens", "/account/api-tokens", "fas fa-key"),
        ),
    ),
    SetupGroup(
        "destinations",
        (
            # Sources and destinations are managed on the same page.
            NavItem("destinations", "/integrations", "fas fa-cloud-arrow-up"),
            NavItem("shared_links", "/account/shared-links", "fas fa-share-alt", enabled=feature_switch("sharing")),
        ),
    ),
    SetupGroup(
        "processing",
        (
            NavItem("pipelines", "/pipelines", "fas fa-project-diagram", enabled=feature_switch("user_pipelines")),
            NavItem("privacy_rules", "/account/privacy", "fas fa-user-shield"),
            NavItem("duplicates", "/duplicates", "fas fa-clone"),
            NavItem("projects", "/projects", "fas fa-house-chimney"),
            NavItem("archive_sort", "/files/archive-sort", "fas fa-folder-tree"),
        ),
    ),
    SetupGroup(
        "people",
        (
            NavItem("tribes", "/account/tribes", "fas fa-people-roof"),
            NavItem("subscription", "/account/plan", "fas fa-layer-group", enabled=billing_configured),
        ),
    ),
)


def _is_active(item: NavItem, current_path: str) -> bool:
    """Return whether *current_path* is the page of *item* or, unless ``exact``, one below it."""
    target = item.path.rstrip("/")
    current = current_path.rstrip("/")
    if current == target:
        return True
    return not item.exact and current.startswith(target + "/")


def _visible(items: tuple[NavItem, ...]) -> list[NavItem]:
    """Return the entries whose feature switch is on."""
    return [item for item in items if item.enabled is None or item.enabled()]


def _setup_paths() -> set[str]:
    """Return the paths of all visible setup pages outside the account area."""
    return {
        item.path
        for group in SETUP_NAV
        for item in _visible(group.items)
        if not _is_active(NavItem("", ACCOUNT_HOME_PATH, ""), item.path)
    }


def build_main_nav(current_path: str = "", public: bool = False) -> list[dict]:
    """Return the main menu entries for the header.

    Args:
        current_path: Path of the current request, used to mark the current entry.
        public: ``True`` for the menu shown to visitors who are not signed in.

    Returns:
        A list of ``{"key", "path", "icon", "active"}``.  "Setup" is also the
        current entry on every page that the setup hub links to.
    """
    setup_item = next(item for item in MAIN_NAV if item.key == "setup")
    in_setup = any(_is_active(NavItem("", path, ""), current_path) for path in _setup_paths())
    entries: list[dict] = []
    for item in _visible(PUBLIC_NAV if public else MAIN_NAV):
        active = _is_active(item, current_path) or (item is setup_item and in_setup)
        entries.append({"key": item.key, "path": item.path, "icon": item.icon, "active": active})
    return entries


def build_next_nav(current_path: str = "", public: bool = False) -> list[dict]:
    """Return the main menu of the new interface as ``{"key", "path", "icon", "active"}``.

    Args:
        current_path: Path of the current request, used to mark the current entry.
        public: ``True`` for the menu shown to visitors who are not signed in.
    """
    if public:
        return [
            {"key": item.key, "path": item.path, "icon": item.icon, "active": _is_active(item, current_path)}
            for item in _visible(NEXT_PUBLIC_NAV)
        ]
    # Pages that answer an open question belong to "Post", wherever their classic address lies.
    in_post = any(_is_active(NavItem("", path, ""), current_path) for path in NEXT_POST_PATHS)
    return [
        {
            "key": item.key,
            "path": item.path,
            "icon": item.icon,
            "active": item.key == "post" if in_post else _is_active(item, current_path),
        }
        for item in _visible(NEXT_NAV)
    ]


def build_account_nav() -> list[dict]:
    """Return the account menu entries as ``{"key", "path", "icon"}``."""
    return [{"key": item.key, "path": item.path, "icon": item.icon} for item in _visible(ACCOUNT_NAV)]


def build_setup_nav() -> list[dict]:
    """Return the visible setup pages for the setup hub.

    Returns:
        A list of groups, each ``{"key", "items"}``; every item is
        ``{"key", "path", "icon"}``.  Entries whose switch is off and groups
        without any visible entry are left out.
    """
    groups: list[dict] = []
    for group in SETUP_NAV:
        items = [{"key": item.key, "path": item.path, "icon": item.icon} for item in _visible(group.items)]
        if items:
            groups.append({"key": group.key, "items": items})
    return groups


def build_nav_user(session_user: object) -> dict | None:
    """Return what the header shows about the signed-in user, or ``None`` for a visitor.

    Display only: the values decide which name and which links the header
    shows.  They never grant access; every page checks the user again through
    ``get_current_user()``.

    Args:
        session_user: The ``user`` entry of the session, if any.

    Returns:
        ``{"name", "email", "is_admin"}`` or ``None``.
    """
    if not isinstance(session_user, dict):
        return None
    email = str(session_user.get("email") or "")
    name = str(session_user.get("name") or session_user.get("preferred_username") or email or "")
    return {"name": name, "email": email, "is_admin": bool(session_user.get("is_admin"))}


def register_nav_globals(env: Environment) -> None:
    """Make the navigation available to every template that extends ``base.html``.

    Args:
        env: The Jinja2 environment to add the globals to.
    """
    env.globals["archive_questions_enabled"] = archive_questions_enabled
    env.globals["feature_availability"] = feature_availability
    env.globals["feature_enabled"] = feature_enabled
    env.globals["home_mode"] = home_mode
    env.globals["legal_pages_enabled"] = legal_pages_enabled
    env.globals["main_nav"] = build_main_nav
    env.globals["next_nav"] = build_next_nav
    env.globals["account_nav"] = build_account_nav
    env.globals["setup_nav"] = build_setup_nav
    env.globals["setup_home_path"] = SETUP_HOME_PATH
    env.globals["upload_path"] = UPLOAD_PATH
