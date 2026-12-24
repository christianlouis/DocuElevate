"""Single source of truth for the admin area navigation.

Every admin page is listed here once.  The sidebar of the admin layout
(``frontend/templates/admin/_layout.html``) and the cards on the ``/admin``
landing page are both rendered from this registry, so a new admin page only
needs one entry instead of hand-edited menus in several templates.
"""

from collections.abc import Callable
from dataclasses import dataclass

from app.config import settings
from app.utils.features import feature_availability, home_mode


@dataclass(frozen=True)
class AdminNavItem:
    """One page in the admin area.

    Attributes:
        key: Stable identifier; also the suffix of the translation keys
            ``admin.nav.<key>`` (label) and ``admin.desc.<key>`` (one-line description).
        path: URL of the page.
        icon: Font Awesome classes for the icon.
        enabled: Optional switch; the entry is hidden while it returns ``False``.
        external: ``True`` for pages outside the admin layout that open on their own
            (generated API documentation).
    """

    key: str
    path: str
    icon: str
    enabled: Callable[[], bool] | None = None
    external: bool = False


@dataclass(frozen=True)
class AdminNavGroup:
    """A titled group of admin pages (translation key ``admin.group.<key>``)."""

    key: str
    items: tuple[AdminNavItem, ...]


ADMIN_NAV: tuple[AdminNavGroup, ...] = (
    AdminNavGroup(
        "operations",
        (
            AdminNavItem("queue", "/admin/queue", "fas fa-stream"),
            AdminNavItem("scheduled_jobs", "/admin/scheduled-jobs", "fas fa-clock"),
            AdminNavItem("status", "/admin/status", "fas fa-heart-pulse"),
            AdminNavItem("backup", "/admin/backup", "fas fa-database"),
        ),
    ),
    AdminNavGroup(
        "accounts",
        (
            AdminNavItem("users", "/admin/users", "fas fa-users"),
            AdminNavItem(
                "tribes",
                "/admin/tribes",
                "fas fa-people-roof",
                enabled=lambda: bool(settings.multi_user_enabled),
            ),
            AdminNavItem(
                "plans",
                "/admin/plans",
                "fas fa-layer-group",
                enabled=lambda: bool(settings.multi_user_enabled) and not home_mode(),
            ),
            AdminNavItem(
                "usage",
                "/admin/usage",
                "fas fa-scale-balanced",
                enabled=lambda: bool(settings.multi_user_enabled),
            ),
        ),
    ),
    AdminNavGroup(
        "documents",
        (
            AdminNavItem("statistics", "/admin/statistics", "fas fa-chart-column"),
            AdminNavItem("files", "/admin/files", "fas fa-folder-open"),
            AdminNavItem(
                "similarity",
                "/admin/similarity",
                "fas fa-project-diagram",
                enabled=lambda: feature_availability().similarity,
            ),
        ),
    ),
    AdminNavGroup(
        "configuration",
        (
            AdminNavItem("settings", "/admin/settings", "fas fa-cog"),
            AdminNavItem("branding", "/admin/branding", "fas fa-palette"),
            AdminNavItem("credentials", "/admin/credentials", "fas fa-key"),
            AdminNavItem("connections", "/admin/connections", "fas fa-plug"),
            AdminNavItem("pipelines", "/pipelines", "fas fa-project-diagram"),
            AdminNavItem(
                "webhooks", "/admin/webhooks", "fas fa-satellite-dish", enabled=lambda: bool(settings.webhook_enabled)
            ),
        ),
    ),
    AdminNavGroup(
        "security",
        (AdminNavItem("audit_logs", "/admin/audit-logs", "fas fa-shield-alt"),),
    ),
    AdminNavGroup(
        "developers",
        (
            AdminNavItem("api_docs", "/admin/api-docs", "fas fa-code", external=True),
            AdminNavItem("developer_docs", "/developer-docs/", "fas fa-book", external=True),
        ),
    ),
    AdminNavGroup(
        "danger",
        (
            AdminNavItem(
                "system_reset",
                "/admin/system-reset",
                "fas fa-triangle-exclamation",
                enabled=lambda: bool(settings.enable_factory_reset),
            ),
        ),
    ),
)

ADMIN_HOME_PATH = "/admin"


def _is_active(item_path: str, current_path: str) -> bool:
    """Return whether *current_path* is the page at *item_path* or one below it."""
    item = item_path.rstrip("/")
    current = current_path.rstrip("/")
    return current == item or current.startswith(item + "/")


def build_admin_nav(current_path: str = "") -> list[dict]:
    """Return the visible admin navigation for the sidebar and the landing page.

    Args:
        current_path: Path of the current request, used to mark the active entry.

    Returns:
        A list of groups, each ``{"key", "items"}``; every item is
        ``{"key", "path", "icon", "external", "active"}``.  Entries whose switch
        is off and groups without any visible entry are left out.
    """
    groups: list[dict] = []
    for group in ADMIN_NAV:
        items = [
            {
                "key": item.key,
                "path": item.path,
                "icon": item.icon,
                "external": item.external,
                "active": _is_active(item.path, current_path),
            }
            for item in group.items
            if item.enabled is None or item.enabled()
        ]
        if items:
            groups.append({"key": group.key, "items": items})
    return groups
