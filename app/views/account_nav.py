"""Single source of truth for the account area navigation.

Every personal settings page is listed here once.  The sidebar of the account
layout (``frontend/templates/account/_layout.html``) is rendered from this
registry, and :data:`MOVED_ACCOUNT_PAGES` lists the former addresses that now
redirect into the account area.

Translation keys: ``account.nav.<key>`` (label) and ``account.group.<key>``
(group heading; the group ``main`` has none).
"""

from collections.abc import Callable
from dataclasses import dataclass

from app.config import settings
from app.utils.features import feature_switch, home_mode

ACCOUNT_HOME_PATH = "/account"


def billing_configured() -> bool:
    """Return whether this instance sells plans (multi-user mode with a Stripe key).

    The start page uses the same rule to decide whether it shows plan and usage.
    """
    return bool(not home_mode() and settings.multi_user_enabled and getattr(settings, "stripe_secret_key", None))


def remote_mcp_available() -> bool:
    """Return whether users can connect assistants over MCP (needs user accounts)."""
    return bool(settings.mcp_remote_enabled and settings.auth_enabled)


def local_accounts_available() -> bool:
    """Return whether people sign in with accounts of this instance (second factor and passkeys, #1710)."""
    return bool(settings.auth_enabled and settings.multi_user_enabled)


def mail_address_available() -> bool:
    """Return whether people can have their own mail address for documents (#1557)."""
    from app.services.inbound_addresses import available

    return available()


def referrals_available() -> bool:
    """Return whether people can recommend DocuElevate for a free month."""
    from app.services.referrals import program_open

    return program_open()


def logins_available() -> bool:
    """Return whether people can connect a sign-in with Google and the like to their account."""
    from app import auth

    return bool(settings.auth_enabled and auth.SOCIAL_PROVIDERS)


@dataclass(frozen=True)
class AccountNavItem:
    """One section of the account area.

    Attributes:
        key: Stable identifier; also the suffix of the translation key ``account.nav.<key>``.
        path: URL of the section.
        icon: Font Awesome classes for the icon.
        enabled: Optional switch; the entry is hidden while it returns ``False``.
    """

    key: str
    path: str
    icon: str
    enabled: Callable[[], bool] | None = None


@dataclass(frozen=True)
class AccountNavGroup:
    """A group of account sections (translation key ``account.group.<key>``)."""

    key: str
    items: tuple[AccountNavItem, ...]


ACCOUNT_AREA_NAV: tuple[AccountNavGroup, ...] = (
    AccountNavGroup(
        "main",
        (
            AccountNavItem("profile", "/account/profile", "fas fa-user-circle"),
            AccountNavItem("logins", "/account/logins", "fas fa-right-to-bracket", enabled=logins_available),
            AccountNavItem("security", "/account/security", "fas fa-lock", enabled=local_accounts_available),
            AccountNavItem(
                "activity", "/account/activity", "fas fa-shield-halved", enabled=lambda: bool(settings.auth_enabled)
            ),
            AccountNavItem("privacy", "/account/privacy", "fas fa-user-shield"),
            AccountNavItem("pdf_passwords", "/account/pdf-passwords", "fas fa-file-pdf"),
            AccountNavItem("separator_sheets", "/account/separator-sheets", "fas fa-qrcode"),
            AccountNavItem("letters", "/account/letters", "fas fa-envelope"),
            AccountNavItem("addresses", "/account/addresses", "fas fa-address-book"),
            AccountNavItem("places", "/account/places", "fas fa-location-dot"),
            AccountNavItem("accuracy", "/account/accuracy", "fas fa-bullseye"),
            AccountNavItem("topic_folders", "/account/topic-folders", "fas fa-folder-tree"),
            AccountNavItem("context", "/account/context", "fas fa-address-card"),
            AccountNavItem("rules", "/account/rules", "fas fa-signs-post", enabled=lambda: bool(settings.auth_enabled)),
            AccountNavItem("financial_accounts", "/account/financial-accounts", "fas fa-building-columns"),
            AccountNavItem("tribes", "/account/tribes", "fas fa-people-roof"),
            AccountNavItem(
                "readers", "/account/readers", "fas fa-book-open-reader", enabled=lambda: settings.multi_user_enabled
            ),
            AccountNavItem(
                "calendar", "/account/calendar", "fas fa-calendar-days", enabled=feature_switch("tax_and_deadlines")
            ),
            AccountNavItem("notifications", "/account/notifications", "fas fa-bell"),
            AccountNavItem("devices", "/account/devices", "fas fa-mobile-alt"),
            AccountNavItem(
                "scan_apps",
                "/account/scan-apps",
                "fas fa-mobile-screen-button",
                enabled=lambda: bool(settings.scan_app_intake_enabled),
            ),
            AccountNavItem(
                "sftp", "/account/sftp", "fas fa-server", enabled=lambda: bool(settings.sftp_intake_enabled)
            ),
            AccountNavItem(
                "mail_address", "/account/mail-address", "fas fa-envelope-open-text", enabled=mail_address_available
            ),
            AccountNavItem("assistants", "/account/assistants", "fas fa-plug", enabled=remote_mcp_available),
            AccountNavItem("api_tokens", "/account/api-tokens", "fas fa-key"),
            AccountNavItem(
                "shared_links", "/account/shared-links", "fas fa-share-alt", enabled=feature_switch("sharing")
            ),
            AccountNavItem(
                "emergency_folder",
                "/account/emergency-folder",
                "fas fa-life-ring",
                enabled=feature_switch("emergency_folder"),
            ),
            AccountNavItem("plan", "/account/plan", "fas fa-layer-group", enabled=billing_configured),
            AccountNavItem("recommend", "/account/recommend", "fas fa-gift", enabled=referrals_available),
        ),
    ),
    AccountNavGroup(
        "danger",
        (AccountNavItem("delete", "/account/delete", "fas fa-user-xmark"),),
    ),
)

# Former addresses of the account sections.  Each answers with a permanent redirect.
MOVED_ACCOUNT_PAGES: dict[str, str] = {
    "/profile": "/account/profile",
    "/privacy-rules": "/account/privacy",
    "/tribes": "/account/tribes",
    "/account/teams": "/account/tribes",
    "/devices": "/account/devices",
    "/api-tokens": "/account/api-tokens",
    "/shared-links": "/account/shared-links",
    "/subscription": "/account/plan",
}


def _is_active(item_path: str, current_path: str) -> bool:
    """Return whether *current_path* is the page at *item_path* or one below it."""
    item = item_path.rstrip("/")
    current = current_path.rstrip("/")
    return current == item or current.startswith(item + "/")


def build_account_area_nav(current_path: str = "") -> list[dict]:
    """Return the visible account sections for the sidebar.

    Args:
        current_path: Path of the current request, used to mark the active entry.

    Returns:
        A list of groups, each ``{"key", "items"}``; every item is
        ``{"key", "path", "icon", "external", "active"}``.  Entries whose switch
        is off and groups without any visible entry are left out.
    """
    groups: list[dict] = []
    for group in ACCOUNT_AREA_NAV:
        items = [
            {
                "key": item.key,
                "path": item.path,
                "icon": item.icon,
                "external": False,
                "active": _is_active(item.path, current_path),
            }
            for item in group.items
            if item.enabled is None or item.enabled()
        ]
        if items:
            groups.append({"key": group.key, "items": items})
    return groups
